"""Actions that call an address nobody lives at any more, or somebody else does (SPEC §9.4).

`device_addresses` records which device lived where. From it follows what a URL
was meant for. The app finds the fix; nothing is written before the user has
seen it in a plan, which runs on the machinery of `replace.py`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from . import transfer, translate
from .adapters.base import slot_label
from .bulk import Batch, BulkError
from .discovery import now_iso
from .graph import load_device_refs
from .models import ConfigPlan, LinkCandidate, LinkIssue, LinkRepair, LinkRepairs
from .replace import ReplaceManager, Unit
from .resolver import DeviceRef, resolve
from .transfer import host_of, redact_url, swap_host

log = logging.getLogger(__name__)


@dataclass
class _Stay:
    """One device at one address, and what has become of that device."""

    device: Any
    first_seen: str
    # The device to call now: itself, or the one that replaced it. None when
    # that is not known.
    heir: Any | None


def _url_key(raw_url: str) -> str:
    """What `link_confirmations` remembers of a URL, which may hold a password."""
    return hashlib.sha256(raw_url.encode()).hexdigest()


def _name(row: Any) -> str:
    return row["name"] or row["id"]


class LinkManager:
    def __init__(self, replace: ReplaceManager) -> None:
        self.replace, self.db = replace, replace.db

    # --- finding -----------------------------------------------------------------

    async def repairs(self) -> LinkRepairs:
        """Every URL that needs a look, with a proposal where the history gives one."""
        found = LinkRepairs()
        for issue, _ in await self._issues():
            getattr(found, issue.kind).append(issue)
        return found

    async def _issues(self) -> list[tuple[LinkIssue, dict[str, str]]]:
        """(the issue, device id → the full new URL, which may hold a password)."""
        devices = {row["id"]: row for row in await self.db.fetchall("SELECT * FROM devices")}
        stays: dict[str, list[_Stay]] = {}
        for row in await self.db.fetchall("SELECT * FROM device_addresses ORDER BY last_seen DESC, device_id"):
            device = devices[row["device_id"]]
            stays.setdefault(row["ip"], []).append(
                _Stay(device, row["first_seen"], self._heir(device, devices))
            )
        refs = await load_device_refs(self.db)
        confirmed = {
            (row["slot_id"], row["url_hash"], row["holder_id"])
            for row in await self.db.fetchall("SELECT * FROM link_confirmations")
        }
        rows = await self.db.fetchall(
            """SELECT u.id AS url_id, u.raw_url, s.id AS slot_id, s.device_id, s.source_kind, s.source_idx,
                      s.event, s.enabled, e.status, e.target_type, e.target_device_id
               FROM action_urls u JOIN action_slots s ON s.id = u.slot_id JOIN edges e ON e.action_url_id = u.id
               JOIN devices d ON d.id = s.device_id
               WHERE d.status = 'active' ORDER BY d.name, d.id, s.id, u.position"""
        )
        issues = []
        for row in rows:
            caller, url, ip = devices[row["device_id"]], row["raw_url"], host_of(row["raw_url"])
            holder = devices.get(row["target_device_id"] or "")
            kind, reason, offers = "", "", []
            if holder is not None:
                former = await self._former(caller, url, holder, stays.get(ip, []))
                if former and (row["slot_id"], _url_key(url), holder["id"]) not in confirmed:
                    kind, offers = "suspicious", former
                    reason = f"{ip} belonged to {_name(former[0].device)} before {_name(holder)} got it"
                elif row["status"] == "dangling":
                    kind, reason = "unknown", f"{_name(holder)} has no such channel"
            elif row["target_type"] == "unknown_shelly":
                offers, reason = self._owner(ip, stays.get(ip, []))
                kind = "broken" if offers else "unknown"
            if not kind:
                continue
            candidates, urls = [], {}
            if kind == "suspicious":
                candidates.append(LinkCandidate(device_id=holder["id"], name=_name(holder), ip=holder["ip"],
                                                current=True))
            for stay in offers:
                offer, new = self._offer(url, stay, refs)
                if offer.device_id not in {item.device_id for item in candidates}:
                    candidates.append(offer)
                    if new:
                        urls[offer.device_id] = new
            if kind == "broken" and not urls:
                kind, reason = "unknown", f"{reason}; {candidates[0].reason}"
            issues.append((
                LinkIssue(
                    url_id=row["url_id"], kind=kind, slot_id=row["slot_id"], device_id=caller["id"],
                    device_name=caller["name"], online=bool(caller["online"]), enabled=bool(row["enabled"]),
                    slot_label=slot_label(row["source_kind"], row["source_idx"], row["event"]),
                    raw_url=redact_url(url), reason=reason, candidates=[] if kind == "unknown" else candidates,
                ),
                urls,
            ))
        return issues

    @staticmethod
    def _heir(device: Any, devices: dict[str, Any]) -> Any | None:
        seen = set()
        while device is not None and device["status"] == "replaced" and device["id"] not in seen:
            seen.add(device["id"])
            device = devices.get(device["replaced_by"] or "")
        return device if device is not None and device["status"] == "active" and ":" not in device["ip"] else None

    @staticmethod
    def _owner(ip: str, stays: list[_Stay]) -> tuple[list[_Stay], str]:
        """The one device a dead address stands for, or none and why."""
        if not stays:
            return [], f"the app never saw a device at {ip}"
        lost = [stay for stay in stays if stay.heir is None]
        if len({stay.heir["id"] if stay.heir else stay.device["id"] for stay in stays}) > 1:
            names = ", ".join(sorted({_name(stay.device) for stay in stays}))
            return [], f"more than one device had {ip}: {names}"
        if lost:
            return [], f"{_name(lost[0].device)} had {ip}, and its address now is not known"
        # A URL made for a Gen1 may still be in its words after a Gen2/3 lived there too.
        first = min(stays, key=lambda stay: stay.device["gen"])
        device, heir = first.device, first.heir
        return [first], (
            f"{_name(device)} moved from {ip} to {heir['ip']}" if device["id"] == heir["id"]
            else f"{_name(device)} at {ip} was replaced by {_name(heir)}"
        )

    async def _former(self, caller: Any, url: str, holder: Any, stays: list[_Stay]) -> list[_Stay]:
        """Devices this URL may have been made for, before `holder` got the address."""
        since = next((stay.first_seen for stay in stays if stay.device["id"] == holder["id"]), None)
        former = [
            stay for stay in stays
            if since is not None and stay.first_seen < since
            and stay.device["id"] != holder["id"] and (stay.heir is None or stay.heir["id"] != holder["id"])
        ]
        return former if former and await self._existed(caller, url, str(since)) else []

    async def _existed(self, caller: Any, url: str, when: str) -> bool:
        """Did the device have this URL then? Without a snapshot that old, its oldest one tells."""
        row = await self.db.fetchone(
            """SELECT config FROM config_snapshots WHERE device_id = ? AND taken_at <= ?
               ORDER BY taken_at DESC, rowid DESC LIMIT 1""",
            (caller["id"], when),
        ) or await self.db.fetchone(
            "SELECT config FROM config_snapshots WHERE device_id = ? ORDER BY taken_at, rowid LIMIT 1",
            (caller["id"],),
        )
        return row is None or any(
            url in action["urls"] for action in transfer.actions_of(caller["gen"], json.loads(row["config"]))
        )

    @staticmethod
    def _offer(url: str, stay: _Stay, refs: dict[str, DeviceRef]) -> tuple[LinkCandidate, str | None]:
        """The URL as `stay`'s device needs it now, by the rules of SPEC §9.3 item 6."""
        heir = stay.heir
        if heir is None:
            return LinkCandidate(device_id=stay.device["id"], name=_name(stay.device),
                                 reason="its address now is not known"), None
        new, reason = None, None
        if stay.device["gen"] < 2 <= heir["gen"]:
            new, reason = translate.rebuild_url(url, heir["ip"], translate.components_of(refs[heir["ip"]].channels))
        else:
            new = swap_host(url, host_of(url), heir["ip"])
        if new and resolve(new, refs).status == "dangling":
            new, reason = None, f"{_name(heir)} has no such channel"
        return LinkCandidate(device_id=heir["id"], name=_name(heir), ip=heir["ip"],
                             new_url=redact_url(new) if new else None, reason=reason), new

    # --- deciding ------------------------------------------------------------------

    async def keep(self, url_id: str) -> None:
        """A suspicious URL is right as it is; asked again only if the address changes hands."""
        row = await self.db.fetchone(
            """SELECT u.raw_url, u.slot_id, e.target_device_id FROM action_urls u
               JOIN edges e ON e.action_url_id = u.id WHERE u.id = ?""",
            (url_id,),
        )
        if row is None or row["target_device_id"] is None:
            raise BulkError(404, "not_found", "this action has changed; look at the list again")
        await self.db.execute(
            """INSERT INTO link_confirmations (slot_id, url_hash, holder_id, confirmed_at) VALUES (?, ?, ?, ?)
               ON CONFLICT(slot_id, url_hash) DO UPDATE SET holder_id = excluded.holder_id,
                                                            confirmed_at = excluded.confirmed_at""",
            (row["slot_id"], _url_key(row["raw_url"]), row["target_device_id"], now_iso()),
        )

    async def plan(self, repairs: list[LinkRepair]) -> ConfigPlan:
        """Read the devices live and say what each action becomes. Writes nothing."""
        known = {issue.url_id: (issue, urls) for issue, urls in await self._issues()}
        by_device: dict[str, dict[str, dict[int, tuple[str, str]]]] = {}
        targets: set[str] = set()
        for repair in {item.url_id: item for item in repairs}.values():
            issue, urls = known.get(repair.url_id, (None, {}))
            if issue is None or repair.target_device_id not in urls:
                raise BulkError(409, "list_changed", "the list has changed; look at it again")
            row = await self.db.fetchone(
                "SELECT raw_url, position FROM action_urls WHERE id = ?", (repair.url_id,)
            )
            slots = by_device.setdefault(issue.device_id, {}).setdefault(issue.slot_id, {})
            slots[row["position"]] = (row["raw_url"], urls[repair.target_device_id])
            targets.add(repair.target_device_id)

        manager = self.replace
        units: list[Unit] = []
        client, _ = await manager._connect()
        async with client:
            quiet = []
            for target in sorted(targets):
                unit = await manager._unit(await manager._device(target))
                mac = await (await manager._io(client, unit)).mac_at(unit.ip)
                if mac and unit.mac and mac != unit.mac:
                    raise BulkError(409, "wrong_device", f"another device answers at {unit.ip} now; scan first")
                if mac is None:
                    quiet.append(f"{unit.name or unit.device_id} does not answer at {unit.ip} now.")
            for device_id, slots in by_device.items():
                unit = await manager._unit(await manager._device(device_id))
                units.append(unit)
                try:
                    actions = await manager._read_actions(await manager._io(client, unit))
                except Exception as exc:
                    unit.error = f"could not be read, so nothing is changed on it: {manager._why(exc)}"
                    continue
                unit.warnings += quiet
                for slot, changes in slots.items():
                    action = actions.get(slot)
                    after = list(action["urls"]) if action else []
                    for position, (old, new) in changes.items():
                        if position < len(after) and after[position] == old:
                            after[position] = new
                        else:
                            unit.skipped.append(transfer.skipped(
                                f"url:{slot}:{position}", f"Action: {redact_url(old)}",
                                "changed since the last scan; scan again"))
                    if action and after != action["urls"]:
                        unit.steps.append(manager._url_step(unit, slot, action, after))
        batch = Batch(str(uuid.uuid4()), units, manager.settings.demo_mode, runner=self._run)  # type: ignore[arg-type]
        manager.bulk.register(batch)
        return ConfigPlan(plan_id=batch.id, devices=[unit.public_plan() for unit in units],
                          simulated=batch.simulated)

    async def _run(self, batch: Batch, restart: bool) -> None:
        units: list[Unit] = batch.devices  # type: ignore[assignment]
        try:
            client, _ = await self.replace._connect()
            async with client:
                await self.replace._rewrite(client, units)
        finally:
            for unit in units:
                for step in unit.steps:
                    step.op = {}  # a URL may hold a password
        log.info("repaired actions on %d device(s)", sum(unit.state == "ok" for unit in units))
