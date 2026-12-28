"""Replacing a device by another of the same family, and undoing it (SPEC §9.3).

Built on the plan → apply → verify machinery of `bulk.py`: a plan reads every
device live and writes nothing; `POST /api/config/apply` runs it as the one job
that may run. What is copied is decided in `transfer.py`; this module orders the
writes, checks each one by reading the device again, and stops before the address
and before any other device when the new device is not what it should be.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable

import httpx

from . import transfer, translate
from .adapters import base, gen1, gen2
from .adapters.base import DeviceError, DeviceInventory, canonical_json, channel_label, strip_volatile
from .bulk import (
    APPLY_CONCURRENCY,
    DETECT_POLL_S,
    PLAN_READS,
    RESTART_GRACE_S,
    RESTART_POLL_S,
    RESTART_WAIT_S,
    Batch,
    BulkError,
    BulkManager,
    _failure,
)
from .catalogue import SECRET_PATH
from .config import Settings
from .db import Database
from .demo_lan import SimulatedLan, load_lan
from .discovery import (
    auth_for,
    discover,
    load_credentials,
    now_iso,
    range_scan,
    store_inventory,
)
from .graph import rebuild_edges
from .models import (
    ConfigDevicePlan,
    ConfigJobDevice,
    ConfigPlan,
    ConfigSkipped,
    ReplacementInfo,
    ReplacementRecord,
    ReplaceRequest,
    RestoreRequest,
    SnapshotInfo,
)
from .slots import device_lock, record_attempt
from .transfer import Step, Wanted, action_label, actions_of, host_of, redact_url, swap_host

log = logging.getLogger(__name__)

# A cover that turns its motor round restarts by itself about 2 s after the write.
TURN_GRACE_S = 4.0
ADDRESS_WAIT_S = 60.0
ADDRESS_POLL_S = 1.0
LOCATION_WAIT_S = 20.0
GONE = "the device stopped answering"


# --- one device ----------------------------------------------------------------


@dataclass
class Unit:
    """One device of a replacement plan, and later of the job that applies it."""

    device_id: str
    name: str | None
    ip: str
    gen: int
    model: str
    mac: str
    steps: list[Step] = field(default_factory=list)
    skipped: list[ConfigSkipped] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    needs_restart: bool = False
    state: str = "pending"
    restart_required: bool = False
    restarted: bool = False
    # The config the plan was made from, to notice a change since.
    seen: str = field(default="", repr=False)
    # Gets its own settings back, so there is no "new device" to speak of.
    itself: bool = False

    def _left(self) -> list[ConfigSkipped]:
        if not self.itself:
            return self.skipped
        return [item.model_copy(update={"reason": item.reason.replace("the new device", "this device")})
                for item in self.skipped]

    def public_plan(self) -> ConfigDevicePlan:
        return ConfigDevicePlan(
            device_id=self.device_id, name=self.name, ip=self.ip, gen=self.gen,
            changes=[step.public() for step in self.steps], skipped=self._left(),
            warnings=self.warnings, error=self.error, needs_restart=self.needs_restart,
        )

    def public_job(self) -> ConfigJobDevice:
        return ConfigJobDevice(
            device_id=self.device_id, name=self.name, ip=self.ip, state=self.state,
            changes=[step.public() for step in self.steps], skipped=self._left(), error=self.error,
            restart_required=self.restart_required, restarted=self.restarted,
        )

    def settle(self) -> None:
        """The device's state from the results of its steps."""
        good = [step.result in ("verified", "sent") for step in self.steps]
        if all(good) and not self.error:
            self.state = "ok"
        else:
            self.state = "partial" if any(good) else "failed"
            self.error = self.error or next((step.detail for step in self.steps if step.detail), None)


def _fingerprint(snapshot: dict[str, Any]) -> str:
    """A device's config without live readings. A script may change a stored value at any time."""
    return canonical_json(strip_volatile({k: v for k, v in snapshot.items() if k != "kvs"}))


@dataclass
class Replacement(Batch):
    """A replacement, a rollback or a restore: a plan, and then the job that applied it."""

    kind: str = "replace"
    record_id: str | None = None
    old_id: str = ""
    old_name: str | None = None
    address: str = "keep"
    old_ip: str | None = None
    new_ip: str = ""
    network: dict[str, str | None] | None = None
    wanted: Wanted | None = None
    todo: list[str] = field(default_factory=list)
    overwrites: bool = False
    record_state: str | None = None
    # A rollback to an address the router gave, which it may not give again.
    dynamic: bool = False

    @property
    def new(self) -> Unit:
        return self.devices[0]  # type: ignore[return-value]

    @property
    def callers(self) -> list[Unit]:
        return self.devices[1:]  # type: ignore[return-value]

    def info(self) -> ReplacementInfo:
        return ReplacementInfo(
            id=self.record_id, kind=self.kind, old_id=self.old_id, old_name=self.old_name,
            new_id=self.new.device_id, address=self.address, target_ip=(self.network or {}).get("ip"),
            overwrites=self.overwrites, todo=self.todo, state=self.record_state,
        )


# --- the network ---------------------------------------------------------------


class RealLan:
    """What a job asks of the network itself; `SimulatedLan` answers the same."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db, self.settings = db, settings

    async def occupied(self, ip: str) -> bool:
        return await range_scan.occupied(ip, self.settings.http_timeout_s)

    async def candidates(self) -> list[str]:
        rows = await self.db.fetchall("SELECT ip FROM devices WHERE ip NOT LIKE '%:%'")
        return await discover(self.settings, [row["ip"] for row in rows])


class DeviceIO:
    """Reads and writes one device by its address."""

    def __init__(self, client: httpx.AsyncClient, unit: Unit, auth: httpx.Auth | None):
        self.client, self.unit, self.auth = client, unit, auth

    async def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await gen2.rpc(self.client, self.unit.ip, method, params, self.auth)

    async def mac_at(self, ip: str) -> str | None:
        found = await base.probe(self.client, ip)
        return str((found.info or {}).get("mac") or "").upper() or None if found else None

    async def read(self) -> DeviceInventory:
        """A full inventory, after making sure it is still the same device."""
        unit = self.unit
        found = await base.probe(self.client, unit.ip)
        if found is None:
            raise httpx.ConnectTimeout("")
        mac = str((found.info or {}).get("mac") or "").upper()
        if unit.mac and mac and mac != unit.mac:
            raise BulkError(409, "wrong_device", f"another device now answers at {unit.ip}")
        inv = await (gen2 if found.gen >= 2 else gen1).inventory(self.client, found, self.auth)
        if inv.id != unit.device_id:  # the demo's devices are named by hand
            for slot in inv.slots:
                slot.id = unit.device_id + slot.id[len(inv.id):]
            inv.id = unit.device_id
        return inv

    async def profiles(self) -> dict[str, set[str]]:
        """The components each profile of a Gen2/3 device has."""
        try:
            known = (await self._rpc("Shelly.ListProfiles")).get("profiles") or {}
        except DeviceError:
            return {}
        return {
            name: {
                f"{part['type']}:{idx}" for part in profile["components"] for idx in range(part["count"])
            }
            for name, profile in known.items()
        }

    async def set_mode(self, mode: str) -> None:
        if self.unit.gen >= 2:
            await self._rpc("Shelly.SetProfile", {"name": mode})
        else:
            await gen1.write_page(self.client, self.unit.ip, "/settings", {"mode": mode}, self.auth)

    async def set_address(self, network: dict[str, str | None]) -> None:
        """Only the address: both generations keep the Wi-Fi password (SPEC §9.9)."""
        static = bool(network.get("ip"))
        if self.unit.gen >= 2:
            sta = {"ipv4mode": "static" if static else "dhcp",
                   **{key: network.get(key) for key in ("ip", "netmask", "gw", "nameserver")}}
            await self._rpc("Wifi.SetConfig", {"config": {"sta": sta}})
            return
        names = {"ip": "ip", "netmask": "netmask", "gw": "gateway", "nameserver": "dns"}
        form = {names[key]: str(value) for key, value in network.items() if value}
        form["ipv4_method"] = "static" if static else "dhcp"
        await gen1.write_page(self.client, self.unit.ip, "/settings/sta", form, self.auth)

    async def restart(self) -> None:
        if self.unit.gen >= 2:
            await self._rpc("Shelly.Reboot")
        else:
            response = await self.client.get(f"http://{self.unit.ip}/reboot", auth=self.auth)
            response.raise_for_status()

    def setting_requests(self, steps: list[Step], mode: str | None) -> list[tuple[str, list[Step]]]:
        """Steps grouped by the request that writes them, in an order devices accept."""
        groups: dict[str, list[Step]] = {}
        for step in steps:
            path = step.op["path"]
            where = path.split(".")[0] + ("#turn" if path.endswith(".invert_directions") else "") if self.unit.gen >= 2 else (
                gen1.field_target(path, self.unit.model, mode)[0]
                + ("#mqtt" if path.startswith("mqtt.") else "")
                + ("#detect" if path == "tzautodetect" else "")
            )
            groups.setdefault(where, []).append(step)
        # An input's type before the output that uses it; the Gen1 cloud last,
        # since it is refused while MQTT is still on.
        order = {"input": 1, "switch": 2, "cover": 2, "light": 2, "rgb": 2, "rgbw": 2, "mqtt": 3}
        late = ("/settings#mqtt", "/settings/cloud", "/settings#detect")

        def rank(where: str) -> int:
            if where.endswith("#turn"):
                return 9  # it restarts the device
            return order.get(where.split(":")[0], late.index(where) + 4 if where in late else 0)

        return sorted(groups.items(), key=lambda item: rank(item[0]))

    async def write_settings(self, where: str, steps: list[Step], mode: str | None) -> bool:
        """One request; True when the device wants a restart."""
        fields = {step.op["path"]: step.op["value"] for step in steps}
        if self.unit.gen >= 2:
            return await gen2.write_config(self.client, self.unit.ip, where.split("#")[0], fields, self.auth)
        form: dict[str, str] = {}
        for path, value in fields.items():
            page, name = gen1.field_target(path, self.unit.model, mode)
            form[name] = gen1.field_value(path, value)
        await gen1.write_page(self.client, self.unit.ip, page, form, self.auth)
        return "#mqtt" in where

    async def write(self, step: Step) -> bool:
        """One stored value, script, action or schedule."""
        op, ip = step.op, self.unit.ip
        if step.stage == "kvs":
            if "value" in op:
                await self._rpc("KVS.Set", {"key": op["key"], "value": op["value"]})
            else:
                await self._rpc("KVS.Delete", {"key": op["key"]})
        elif step.stage == "scripts":
            if op.get("delete"):
                await self._rpc("Script.Delete", {"id": op["id"]})
            else:
                await gen2.write_script(self.client, ip, op["id"], op["name"], op["code"], op["enable"],
                                        op["run"], self.auth)
        elif step.stage == "schedules":
            if "job" in op:
                await self._rpc("Schedule.Create", op["job"])
            else:
                await self._rpc("Schedule.Delete", {"id": op["id"]})
        elif self.unit.gen < 2:
            action = op["action"]
            await gen1.write_slot(self.client, ip, action["event"], action["cid"], action["enable"],
                                  action["urls"], self.auth)
        elif op.get("delete"):
            await gen2.delete_hook(self.client, ip, op["id"], self.auth)
        else:
            hook = {key: value for key, value in op["action"].items() if key != "id"}
            if op["exists"]:
                await self._rpc("Webhook.Update", {"id": op["id"], **hook})
            else:
                await self._rpc("Webhook.Create", {k: v for k, v in hook.items() if v is not None})
        return False


def _audit_payload(step: Step) -> dict[str, Any]:
    """What `audit_log` may say about a write: no code, stored value or password."""
    op = step.op
    if step.stage == "actions":
        action = op["action"]
        return {"event": action["event"], "index": action.get("cid"), "enabled": action["enable"],
                "urls": [redact_url(url) for url in action["urls"]], "delete": bool(op.get("delete"))}
    if step.stage == "schedules":
        return {"schedule": step.after or step.before, "delete": "job" not in op}
    if step.stage == "scripts":
        return {"script": op["name"], "bytes": len(op.get("code", "").encode()), "delete": bool(op.get("delete"))}
    return {"stored_value": op["key"], "delete": "value" not in op}


# --- the manager ---------------------------------------------------------------


class ReplaceManager:
    def __init__(self, bulk: BulkManager) -> None:
        self.bulk, self.db, self.settings = bulk, bulk.db, bulk.settings
        # The tests put their own simulated network here.
        self.lan: Any = None

    async def _connect(self) -> tuple[httpx.AsyncClient, Any]:
        """(HTTP client, network): the real ones, or the demo's devices in memory."""
        lan = self.lan or (await load_lan(self.db) if self.settings.demo_mode else None)
        if isinstance(lan, SimulatedLan):
            return httpx.AsyncClient(transport=lan), lan
        return self.bulk._client(), RealLan(self.db, self.settings)

    async def _unit(self, row: Any) -> Unit:
        info = json.loads(row["raw_info"] or "{}")
        return Unit(row["id"], row["name"], row["ip"], row["gen"], row["model"], str(info.get("mac") or "").upper())

    async def _io(self, client: httpx.AsyncClient, unit: Unit) -> DeviceIO:
        credentials = (await load_credentials(self.db)).get(unit.device_id)
        return DeviceIO(client, unit, auth_for(unit.gen, *credentials) if credentials else None)

    async def _device(self, device_id: str) -> Any:
        row = await self.db.fetchone("SELECT * FROM devices WHERE id = ?", (device_id,))
        if row is None:
            raise BulkError(404, "not_found", f"no device {device_id}")
        return row

    def _why(self, exc: Exception) -> str:
        return _failure(exc, self.settings.http_timeout_s)

    # --- snapshots and history ---------------------------------------------------

    async def snapshots(self, device_id: str) -> list[SnapshotInfo]:
        """A device's snapshots, newest first, with what differs from the next newer one."""
        row = await self._device(device_id)
        found = await self.db.fetchall(
            """SELECT id, taken_at, config, pinned FROM config_snapshots WHERE device_id = ?
               ORDER BY taken_at DESC, rowid DESC""",
            (device_id,),
        )
        result: list[SnapshotInfo] = []
        newer: dict[str, Any] | None = None
        for item in found:
            snapshot = json.loads(item["config"])
            wanted = transfer.wanted_from(row["gen"], snapshot, same_device=True)
            summary = [] if newer is None else sorted(
                {
                    f"{step.channel} · {step.label}" if step.channel else step.label
                    for step in transfer.build_steps(wanted, newer)[0]
                }
            )
            network = transfer.address_of(row["gen"], snapshot)
            result.append(
                SnapshotInfo(id=item["id"], taken_at=item["taken_at"], pinned=bool(item["pinned"]),
                             mode=wanted.mode, static_ip=(network or {}).get("ip"), summary=summary)
            )
            newer = snapshot
        return result

    async def history(self) -> list[ReplacementRecord]:
        rows = await self.db.fetchall(
            """SELECT r.*, o.name AS old_name, n.name AS new_name, n.id AS there,
                      (SELECT COUNT(*) FROM config_snapshots s WHERE s.id = r.snapshot_id) AS kept
               FROM replacements r LEFT JOIN devices o ON o.id = r.old_id
               LEFT JOIN devices n ON n.id = r.new_id ORDER BY r.started_at DESC, r.rowid DESC"""
        )
        return [
            ReplacementRecord(
                id=row["id"], old_id=row["old_id"], old_name=row["old_name"], new_id=row["new_id"],
                new_name=row["new_name"], started_at=row["started_at"], state=row["state"],
                address=row["address"],
                can_roll_back=row["state"] in ("done", "partial", "failed") and bool(row["there"] and row["kept"]),
            )
            for row in rows
        ]

    async def close_interrupted(self) -> None:
        """A job cut short by a restart did not finish; it can be rolled back or run again."""
        await self.db.execute("UPDATE replacements SET state = 'failed' WHERE state = 'running'")

    # --- plan --------------------------------------------------------------------

    async def plan(self, request: ReplaceRequest) -> ConfigPlan:
        old, new = await self._device(request.old_id), await self._device(request.new_id)
        if old["id"] == new["id"]:
            raise BulkError(422, "same_device", "choose two different devices")
        if old["gen"] >= 2 > new["gen"]:
            raise BulkError(422, "other_generation", "a Gen2 or Gen3 device cannot be replaced by a Gen1")
        crossing = old["gen"] < 2 <= new["gen"]
        if not new["online"]:
            raise BulkError(409, "device_offline", "the new device is offline; scan again once it is on the Wi-Fi")
        chosen = await self.db.fetchone(
            """SELECT id, config FROM config_snapshots WHERE device_id = ? AND (? IS NULL OR id = ?)
               ORDER BY taken_at DESC, rowid DESC LIMIT 1""",
            (old["id"], request.snapshot_id, request.snapshot_id),
        )
        if chosen is None:
            raise BulkError(404, "no_snapshot", "there is no saved configuration of the old device")
        snapshot = json.loads(chosen["config"])
        network = transfer.address_of(old["gen"], snapshot)
        earlier = await self.db.fetchone(
            """SELECT address FROM replacements WHERE old_id = ? AND new_id = ? AND state IN ('done', 'partial')
               ORDER BY started_at DESC, rowid DESC LIMIT 1""",
            (old["id"], new["id"]),
        )
        if earlier is not None and earlier["address"] != request.address:
            raise BulkError(
                409, "roll_back_first",
                "this replacement was already made with the other choice of address; roll it back first",
            )
        old_ip = old["ip"] if ":" not in old["ip"] else (network or {}).get("ip")
        unit, old_unit = await self._unit(new), await self._unit(old)

        client, lan = await self._connect()
        async with client:
            if request.address == "takeover":
                await self._check_takeover(lan, network, new["ip"])
            io = await self._io(client, unit)
            try:
                live = await io.read()
            except Exception as exc:
                raise BulkError(502, "unreachable", f"the new device could not be read: {self._why(exc)}") from exc
            components: set[str] = set()
            if crossing:
                config = transfer.config_of(unit.gen, live.config)
                components = await self._components(io, config, translate.wanted_mode(transfer.config_of(1, snapshot), config))
                wanted = translate.translate(
                    snapshot, config, components, mac=old_unit.mac, mqtt_pass=request.mqtt_pass, accepted=request.accept,
                    host=str((network or {}).get("ip")) if request.address == "takeover" else unit.ip,
                    own_hosts=(old_ip, (network or {}).get("ip")),
                )
            else:
                swap = (old_ip, unit.ip) if request.address == "keep" and old_ip else None
                wanted = transfer.wanted_from(
                    old["gen"], snapshot, mac=old_unit.mac, swap=swap, mqtt_pass=request.mqtt_pass,
                    accepted=request.accept,
                )
            wanted.gen = unit.gen
            batch = Replacement(
                str(uuid.uuid4()), [unit], self.settings.demo_mode, old_id=old["id"], old_name=old["name"],
                address=request.address, old_ip=old_ip, new_ip=unit.ip, wanted=wanted, runner=self._run,
                network=network if request.address == "takeover" else None, todo=wanted.todo,
            )
            await self._plan_unit(io, unit, wanted, live)
            batch.overwrites = bool(new["name"]) or any(a["enable"] for a in actions_of(unit.gen, live.config))
            batch.todo.extend(transfer.access_point_todo(old["gen"], snapshot, unit.gen, live.config))
            if json.loads(old["raw_info"] or "{}").get("auth_en") or old["auth_required"]:
                batch.todo.append("Set a password on the new device; the old one's is not copied.")
            if request.address == "takeover":
                if network != transfer.address_of(unit.gen, live.config):
                    unit.steps.append(self._address_step(unit, network or {}))
                await self._warn_takeover(unit)
                if crossing:
                    await self._warn_silent(unit, old["id"], str((network or {}).get("ip")), components)
            elif old_ip:
                rewrite = await self._plan_callers(client, batch, old_ip, unit.ip, components if crossing else None)
                batch.devices.extend(rewrite)
                await self._warn_mentions(batch, old_ip, snapshot)
            else:
                unit.warnings.append(
                    "The old device's address is not known any more, so no action that calls it can be changed."
                )
            if old["online"]:
                unit.warnings.append(
                    "The old device is still online. Unplug it before the next scan, or both do the same work."
                )
            if crossing:
                unit.warnings.append(
                    "Home Assistant, and MQTT if you use it, see a Gen2/3 device as a different one: set it up there again."
                )
            await self._name_users(unit, old["id"])
        return self._register(batch)

    def _register(self, batch: Replacement) -> ConfigPlan:
        self.bulk.register(batch)
        return ConfigPlan(
            plan_id=batch.id, devices=[device.public_plan() for device in batch.devices],
            simulated=batch.simulated, replacement=batch.info(),
        )

    @staticmethod
    async def _components(io: DeviceIO, config: dict[str, Any], mode: str | None) -> set[str]:
        """What a Gen2/3 device has once it is in `mode`."""
        now = {name for name in config if ":" in name}
        if mode and mode != ((config.get("sys") or {}).get("device") or {}).get("profile"):
            return (await io.profiles()).get(mode, now)
        return now

    async def _plan_unit(self, io: DeviceIO, unit: Unit, wanted: Wanted, live: DeviceInventory) -> None:
        """Fill in what has to change on the new device."""
        unit.seen = _fingerprint(live.config)
        mode = transfer.config_of(unit.gen, live.config)
        now = mode.get("mode") if unit.gen < 2 else (mode.get("sys") or {}).get("device", {}).get("profile")
        expected: set[str] | None = None
        if wanted.mode and now and wanted.mode != now:
            expected = set()
            if unit.gen >= 2:
                profiles = await io.profiles()
                if wanted.mode not in profiles:
                    wanted.not_copied.append(
                        transfer.skipped("mode", "Mode", f"the new device has no {wanted.mode} mode")
                    )
                    wanted.mode = expected = None
                else:
                    expected = profiles[wanted.mode]
                    unit.warnings.append(
                        "Changing the mode restarts the new device and deletes its own actions and schedules."
                    )
            elif not any({wanted.mode, now} <= pair for pair in ({"relay", "roller"}, {"color", "white"})):
                wanted.not_copied.append(
                    transfer.skipped("mode", "Mode", f"the new device has no {wanted.mode} mode")
                )
                wanted.mode = expected = None
        unit.steps, left = transfer.build_steps(wanted, live.config, expected)
        unit.skipped += left
        # The devices name the settings that need one only when they are written.
        unit.needs_restart = any(
            step.key.startswith(("set:mqtt.", "set:ble.", "set:cloud.enable", "set:sys.device.", "set:sys.debug."))
            for step in unit.steps
        )

    @staticmethod
    def _address_step(unit: Unit, network: dict[str, str | None]) -> Step:
        return Step("address", "address", "Address", before=unit.ip,
                    after=network.get("ip") or "given by the router", op=dict(network))

    async def _check_takeover(self, lan: Any, network: dict[str, str | None] | None, new_ip: str) -> None:
        if network is None:
            raise BulkError(
                409, "no_static_address",
                "the old device got its address from the router; keep the new address, or reserve the old one there",
            )
        ip, gateway = str(network["ip"]), network.get("gw")
        try:
            subnet = ipaddress.ip_network(f"{ip}/{network.get('netmask')}", strict=False)
            inside = ipaddress.ip_address(new_ip) in subnet
            reachable = gateway is None or ipaddress.ip_address(gateway) in subnet
        except ValueError as exc:
            raise BulkError(409, "bad_address", "the old device's saved address is not usable") from exc
        if not inside:
            raise BulkError(409, "other_subnet", f"{ip} is not in the same network as the new device ({new_ip})")
        if not reachable:
            raise BulkError(409, "bad_gateway", f"the saved gateway {gateway} is not in the network of {ip}")
        if ip != new_ip and await lan.occupied(ip):
            raise BulkError(409, "address_in_use", f"something still answers at {ip}; its address cannot be taken over")

    async def _references(self, device_id: str) -> list[Any]:
        return await self.db.fetchall(
            """SELECT d.name AS device_name, d.id AS device_id, s.source_kind, s.source_idx, s.event,
                      c.kind, c.idx
               FROM edges e JOIN action_urls u ON u.id = e.action_url_id
               JOIN action_slots s ON s.id = u.slot_id JOIN devices d ON d.id = s.device_id
               LEFT JOIN channels c ON c.id = e.target_channel_id
               WHERE e.target_device_id = ? AND d.id <> ? AND d.status = 'active' ORDER BY d.name, s.id""",
            (device_id, device_id),
        )

    async def _name_users(self, unit: Unit, old_id: str) -> None:
        """Next to a channel the new device lacks: every action that uses it."""
        gone = {item.label for item in unit.skipped if item.key.startswith("part:")}
        if not gone:
            return
        users: dict[str, list[str]] = {}
        for ref in await self._references(old_id):
            if ref["kind"]:
                where = f"{ref['device_name'] or ref['device_id']} · {base.slot_label(ref['source_kind'], ref['source_idx'], ref['event'])}"
                kind = {"roller": "cover", "white": "light"}.get(ref["kind"], ref["kind"]) if unit.gen >= 2 else ref["kind"]
                users.setdefault(channel_label(kind, ref["idx"]), []).append(where)
        for item in unit.skipped:
            if item.key.startswith("part:") and item.label in users:
                item.reason += "; used by " + ", ".join(users[item.label])

    async def _warn_takeover(self, unit: Unit) -> None:
        unit.warnings.append(
            "If your router reserves the old address for the old device, change that reservation too."
        )
        callers = {ref["device_name"] or ref["device_id"] for ref in await self._references(unit.device_id)}
        if callers:
            unit.warnings.append(
                f"These devices call the new device at {unit.ip}, which it gives up: {', '.join(sorted(callers))}."
            )

    async def _warn_silent(self, unit: Unit, old_id: str, ip: str, components: set[str]) -> None:
        """Gen2/3 answers most Gen1 URLs. Name the actions whose URL it does not (SPEC §9.3 item 6)."""
        rows = await self.db.fetchall(
            """SELECT d.name, d.id, s.source_kind, s.source_idx, s.event, u.raw_url
               FROM action_urls u JOIN action_slots s ON s.id = u.slot_id JOIN devices d ON d.id = s.device_id
               WHERE d.id NOT IN (?, ?) AND d.status = 'active' ORDER BY d.name, s.id, u.position""",
            (old_id, unit.device_id),
        )
        for row in rows:
            if host_of(row["raw_url"]) == ip and not translate.still_answers(row["raw_url"], ip, components):
                where = base.slot_label(row["source_kind"], row["source_idx"], row["event"])
                unit.warnings.append(
                    f"{row['name'] or row['id']} · {where} calls {redact_url(row['raw_url'])}, "
                    "which the new device does not answer. Build that action again."
                )

    async def _warn_mentions(self, batch: Replacement, old_ip: str, snapshot: dict[str, Any]) -> None:
        """Schedules, scripts and stored values are listed, never edited (SPEC §9.3 item 6)."""
        found = [(batch.new, "The copied", transfer.mentions(snapshot, old_ip))]
        rows = await self.db.fetchall(
            "SELECT id, name FROM devices WHERE gen >= 2 AND status = 'active' AND id NOT IN (?, ?)",
            (batch.old_id, batch.new.device_id),
        )
        for row in rows:
            latest = await self.db.fetchone(
                """SELECT config FROM config_snapshots WHERE device_id = ?
                   ORDER BY taken_at DESC, rowid DESC LIMIT 1""",
                (row["id"],),
            )
            if latest is not None:
                found.append((batch.new, f"On {row['name'] or row['id']}, the",
                              transfer.mentions(json.loads(latest["config"]), old_ip)))
        for unit, where, places in found:
            unit.warnings += [f"{where} {place} contains {old_ip}. It is not changed for you." for place in places]
        batch.new.warnings.append(
            f"Home Assistant and other systems keep their own references to {old_ip}; the app cannot see those."
        )

    async def _plan_callers(
        self, client: httpx.AsyncClient, batch: Replacement, old_ip: str, new_ip: str,
        components: set[str] | None = None,
    ) -> list[Unit]:
        """Every action on another device that calls `old_ip`, read live.

        With `components` the new device is of another generation: the URLs are
        built again for it, and one that cannot be is listed.
        """
        rows = await self.db.fetchall(
            "SELECT * FROM devices WHERE status = 'active' AND id NOT IN (?, ?) ORDER BY name, id",
            (batch.old_id, batch.new.device_id),
        )
        known = {
            row["device_id"]
            for row in await self.db.fetchall(
                "SELECT s.device_id, u.raw_url FROM action_urls u JOIN action_slots s ON s.id = u.slot_id"
            )
            if host_of(row["raw_url"]) == old_ip
        }
        semaphore = asyncio.Semaphore(PLAN_READS)

        async def one(row: Any) -> Unit | None:
            unit = await self._unit(row)
            if not row["online"]:
                unit.error = "offline: the actions that call the old device are not changed"
                return unit if unit.device_id in known else None
            async with semaphore:
                try:
                    actions = await self._read_actions(await self._io(client, unit))
                except Exception as exc:
                    unit.error = f"could not be read, so its actions are not changed: {self._why(exc)}"
                    return unit
            for slot, action in actions.items():
                after = []
                for nth, url in enumerate(action["urls"]):
                    new, reason = swap_host(url, old_ip, new_ip), None
                    if components is not None and host_of(url) == old_ip:
                        new, reason = translate.rebuild_url(url, new_ip, components)
                    if new is None:
                        label = f"Action {action_label(unit.gen, action)}: {redact_url(url)}"
                        unit.skipped.append(transfer.skipped(f"url:{slot}:{nth}", label, f"{reason}; build it again"))
                    after.append(url if new is None else new)
                if after != action["urls"]:
                    unit.steps.append(self._url_step(unit, slot, action, after))
            return unit if unit.steps or unit.skipped else None

        return [unit for unit in await asyncio.gather(*(one(row) for row in rows)) if unit]

    @staticmethod
    def _url_step(unit: Unit, slot: str, action: dict[str, Any], after: list[str]) -> Step:
        changed = {**action, "urls": after}
        return Step(f"urls:{slot}", "urls", f"Action {action_label(unit.gen, action)}",
                    before=transfer.action_text(action), after=transfer.action_text(changed),
                    op={"slot": slot, "action": changed, "before": action})

    async def _read_actions(self, io: DeviceIO) -> dict[str, dict[str, Any]]:
        """The actions a device has now, by the slot id the inventory gives them."""
        unit = io.unit
        mac = await io.mac_at(unit.ip)
        if mac is None:
            raise httpx.ConnectTimeout("")
        if unit.mac and mac != unit.mac:
            raise BulkError(409, "wrong_device", f"another device now answers at {unit.ip}")
        if unit.gen < 2:
            response = await io.client.get(f"http://{unit.ip}/settings/actions", auth=io.auth)
            response.raise_for_status()
            # `enabled` as it is: an untouched field must not change.
            return {
                f"{unit.device_id}:act:{action['event']}:{action['cid']}": action
                for action in actions_of(1, response.json())
            }
        hooks = await gen2.rpc(io.client, unit.ip, "Webhook.List", auth=io.auth)
        return {
            f"{unit.device_id}:hook:{action['id']}": action for action in actions_of(2, {"webhooks": hooks})
        }

    # --- rollback ----------------------------------------------------------------

    async def rollback(self, record_id: str) -> ConfigPlan:
        """Plan the new device's pinned snapshot back, and the old URLs on the others."""
        record = await self.db.fetchone("SELECT * FROM replacements WHERE id = ?", (record_id,))
        if record is None:
            raise BulkError(404, "not_found", f"no replacement {record_id}")
        if record["state"] in ("running", "rolled_back"):
            raise BulkError(409, "not_possible", "this replacement is still running" if record["state"] == "running"
                            else "this replacement was already rolled back")
        pinned = await self.db.fetchone("SELECT config FROM config_snapshots WHERE id = ?", (record["snapshot_id"],))
        row = await self.db.fetchone("SELECT * FROM devices WHERE id = ?", (record["new_id"],))
        if pinned is None or row is None:
            raise BulkError(409, "not_possible", "the new device was removed from the app, with its saved configuration")
        snapshot = json.loads(pinned["config"])
        unit = await self._unit(row)
        wanted = transfer.wanted_from(unit.gen, snapshot, same_device=True)
        old = await self.db.fetchone("SELECT name FROM devices WHERE id = ?", (record["old_id"],))
        batch = Replacement(
            str(uuid.uuid4()), [unit], self.settings.demo_mode, kind="rollback", record_id=record_id,
            old_id=record["old_id"], old_name=old["name"] if old else None, address=record["address"],
            old_ip=record["old_ip"], new_ip=record["new_ip"], wanted=wanted, runner=self._run,
        )
        client, _ = await self._connect()
        async with client:
            io = await self._io(client, unit)
            try:
                live = await io.read()
                await self._plan_unit(io, unit, wanted, live)
                former = transfer.address_of(unit.gen, snapshot)
                if former != transfer.address_of(unit.gen, live.config):
                    batch.dynamic = former is None
                    batch.network = former or dict.fromkeys(("ip", "netmask", "gw", "nameserver"))
                    unit.steps.append(self._address_step(unit, batch.network))
                    if former is None:
                        unit.warnings.append(f"The router gives it an address again: {record['new_ip']} or another.")
            except Exception as exc:
                unit.error = f"the device is not rolled back: {self._why(exc)}"
            batch.devices.extend(await self._plan_undo(client, json.loads(record["rewrites"]), record))
        return self._register(batch)

    # --- restore (SPEC §9.5) -------------------------------------------------------

    async def restore(self, request: RestoreRequest) -> ConfigPlan:
        """Plan one of a device's own snapshots back onto it. Its address stays as it is."""
        row = await self._device(request.device_id)
        if row["status"] != "active" or not row["online"]:
            raise BulkError(409, "device_offline", "the device is offline; scan again once it is on the Wi-Fi")
        chosen = await self.db.fetchone(
            "SELECT config FROM config_snapshots WHERE id = ? AND device_id = ?", (request.snapshot_id, row["id"])
        )
        if chosen is None:
            raise BulkError(404, "no_snapshot", "that saved configuration is gone; choose another one")
        snapshot = json.loads(chosen["config"])
        unit = await self._unit(row)
        unit.itself = True
        wanted = transfer.wanted_from(unit.gen, snapshot, same_device=True, mqtt_pass=request.mqtt_pass,
                                      accepted=request.accept)
        batch = Replacement(
            str(uuid.uuid4()), [unit], self.settings.demo_mode, kind="restore", old_id=row["id"],
            old_name=row["name"], new_ip=unit.ip, wanted=wanted, runner=self._run,
        )
        client, _ = await self._connect()
        async with client:
            io = await self._io(client, unit)
            try:
                live = await io.read()
            except Exception as exc:
                raise BulkError(502, "unreachable", f"the device could not be read: {self._why(exc)}") from exc
            await self._plan_unit(io, unit, wanted, live)
        unit.warnings = [text.replace("the new device", "the device") for text in unit.warnings]
        batch.todo = transfer.restore_todo(unit.gen, snapshot, live.config, wanted)
        if io.auth is not None and not live.auth_required:
            batch.todo.append("Set its password again; it has none now.")
        return self._register(batch)

    async def _plan_undo(self, client: httpx.AsyncClient, rewrites: list[dict[str, Any]], record: Any) -> list[Unit]:
        """Put the old address back into the URLs this replacement changed, and only those."""
        by_device: dict[str, list[dict[str, Any]]] = {}
        for item in rewrites:
            by_device.setdefault(item["device_id"], []).append(item)
        units = []
        for device_id, items in by_device.items():
            row = await self.db.fetchone("SELECT * FROM devices WHERE id = ?", (device_id,))
            if row is None:
                continue
            unit = await self._unit(row)
            units.append(unit)
            try:
                actions = await self._read_actions(await self._io(client, unit))
            except Exception as exc:
                unit.error = f"its actions are not changed back: {self._why(exc)}"
                continue
            for item in items:
                action = actions.get(item["slot_id"])
                shown = [redact_url(url) for url in action["urls"]] if action else []
                if shown == item["old"]:
                    continue
                if shown != item["new"]:
                    unit.skipped.append(transfer.skipped(item["slot_id"], item["slot_id"].split(":", 1)[1],
                                                         "changed since the replacement; left as it is"))
                    continue
                after = [
                    # As it was, byte for byte; one with a password was stored without it.
                    url if old == new else swap_host(url, record["new_ip"], record["old_ip"]) if "***@" in old else old
                    for url, old, new in zip(action["urls"], item["old"], item["new"])
                ]
                unit.steps.append(self._url_step(unit, item["slot_id"], action, after))
        return units

    # --- apply -------------------------------------------------------------------

    async def _run(self, batch: Replacement, restart: bool) -> None:
        forward = batch.kind == "replace"
        new = batch.new
        try:
            client, lan = await self._connect()
            async with client:
                io = await self._io(client, new)
                fine = await self._configure(io, lan, batch)
                if forward and not fine:
                    self._leave_out(batch.callers, "not changed, because the new device is not ready")
                else:
                    await self._rewrite(client, batch.callers)
                if fine and new.restart_required and restart:
                    await self._restart(io, batch)
                await self._finish(batch, fine)
        except Exception as exc:
            log.error("replacement job failed: %s", type(exc).__name__)
            new.error = new.error or self._redact(batch, self._why(exc))
            for step in new.steps:
                if step.result == "pending":
                    step.result, step.detail = "unknown", f"{GONE} before it could be checked"
            new.settle()
            self._leave_out(batch.callers, "not changed, because the new device is not ready")
            batch.record_state = "failed"
            if batch.record_id:
                await self.db.execute("UPDATE replacements SET state = 'failed' WHERE id = ?", (batch.record_id,))
        finally:
            batch.wanted = None  # it holds the secrets
            for unit in batch.devices:
                for step in unit.steps:
                    step.op = {}

    @staticmethod
    def _redact(batch: Replacement, text: str) -> str:
        return batch.wanted.redact(text) if batch.wanted else text

    @staticmethod
    def _leave_out(units: Iterable[Unit], reason: str) -> None:
        for unit in units:
            for step in unit.steps:
                if step.result == "pending":
                    step.result, step.detail = "not_written", reason
            unit.settle()

    async def _configure(self, io: DeviceIO, lan: Any, batch: Replacement) -> bool:
        """Settings, scripts, actions, schedules, then the address. True when all is in place."""
        unit, wanted = io.unit, batch.wanted
        assert wanted is not None
        if unit.error:
            unit.state = "failed"
            return False
        unit.state = "running"
        async with device_lock(unit.device_id):
            try:
                live = await io.read()
            except Exception as exc:
                unit.error = self._why(exc)
                self._leave_out([unit], GONE)
                return False
            if _fingerprint(live.config) != unit.seen:
                unit.error = "changed since the preview; preview it again"
                self._leave_out([unit], unit.error)
                return False
            if batch.kind == "replace":
                await self._open_record(batch, live)
            elif batch.kind == "restore":
                await self._store(live)  # so that the state before it can be restored as well
            if any(step.stage == "mode" for step in unit.steps):
                live = await self._change_mode(io, wanted)
                if live is None:
                    self._leave_out([unit], "the mode did not change")
                    return False

            failures: dict[str, str] = {}
            # A second round catches what depended on something written after it.
            for _ in range(2):
                live = await self._write_round(io, wanted, live, failures)
                left, unit.skipped = self._adopt(unit, wanted, live)
                if not left:
                    break
            # A password cannot be read back, so only an accepted write counts.
            left |= {step.key for step in unit.steps
                     if step.op.get("path") == SECRET_PATH and step.result == "pending"}
            for step in unit.steps:
                if step.stage in ("address", "mode"):
                    continue
                if step.key in left:
                    step.result = "failed"
                    step.detail = failures.get(step.key) or "the device did not store the value"
                elif step.result == "pending":
                    step.result = "verified"
            await self._store(live)
            if left:
                self._leave_out([unit], "not reached, because something before it failed")
                return False
            moved = await self._move(io, lan, batch)
        unit.settle()
        return moved

    def _adopt(self, unit: Unit, wanted: Wanted, live: DeviceInventory) -> tuple[set[str], list[ConfigSkipped]]:
        """Compare again; list steps that only a new mode brought to light."""
        steps, skipped = transfer.build_steps(wanted, live.config)
        steps = [step for step in steps if step.op.get("path") != SECRET_PATH]
        known = {step.key for step in unit.steps}
        at = next((i for i, step in enumerate(unit.steps) if step.stage == "address"), len(unit.steps))
        unit.steps[at:at] = [step for step in steps if step.key not in known]
        # Previewed before a mode change, but the device turned out not to have it.
        gone = {item.key for item in skipped}
        parts = tuple(f"set:{key[len('part:'):]}." for key in gone if key.startswith("part:"))
        unit.steps = [
            step for step in unit.steps
            if step.key not in gone and not (parts and step.key.startswith(parts))
        ]
        said = {item.key: item for item in unit.skipped}
        return {step.key for step in steps}, [said.get(item.key, item) for item in skipped]

    async def _change_mode(self, io: DeviceIO, wanted: Wanted) -> DeviceInventory | None:
        unit = io.unit
        step = next(step for step in unit.steps if step.stage == "mode")
        live, why = None, "the device did not come back in its new mode"
        try:
            await io.set_mode(str(wanted.mode))
        except httpx.TransportError:
            pass  # it may restart before it answers
        except Exception as exc:
            why = self._why(exc)
        deadline = asyncio.get_running_loop().time() + RESTART_WAIT_S
        while asyncio.get_running_loop().time() < deadline:
            try:
                live = await io.read()
                if live.profile == wanted.mode:
                    break
            except (httpx.HTTPError, DeviceError):
                pass
            live = None
            await asyncio.sleep(RESTART_POLL_S)
        step.result, step.detail = ("verified", None) if live else ("failed", why)
        await self._audit(unit, "config_update", {"component": "mode", "mode": wanted.mode},
                          "verified" if live else f"failed:{why}")
        return live

    async def _write_round(
        self, io: DeviceIO, wanted: Wanted, live: DeviceInventory, failures: dict[str, str]
    ) -> DeviceInventory:
        """Write every difference once, stage by stage, and read the device again."""
        unit = io.unit
        steps, _ = transfer.build_steps(wanted, live.config)
        sent = {step.key for step in unit.steps if step.result == "sent"}
        steps = [step for step in steps if step.key not in sent]
        failures.clear()

        settings = [step for step in steps if step.stage == "settings"]
        for where, group in io.setting_requests(settings, wanted.mode):
            await self._write_group(io, wanted, where, group, failures)
        if any(step.op["path"] == "tzautodetect" for step in settings):
            await self._await_location(io, wanted, failures)

        for stage in ("kvs", "scripts", "actions", "schedules"):
            todo = [step for step in steps if step.stage == stage]
            if stage == "schedules" and any(step.stage == "scripts" for step in steps):
                # The scripts have their ids only now, and schedules call them by id.
                live = await io.read()
                todo = [s for s in transfer.build_steps(wanted, live.config)[0] if s.stage == stage]
            for step in todo:
                error = None
                try:
                    await io.write(step)
                    unit.restart_required |= stage == "scripts" and bool(step.op.get("enable"))
                except httpx.TransportError as exc:
                    raise httpx.ConnectTimeout(self._why(exc)) from exc
                except Exception as exc:
                    error = failures[step.key] = wanted.redact(self._why(exc))
                action = "webhook_delete" if step.op.get("delete") and stage == "actions" else (
                    "slot_update" if stage == "actions" else "config_update")
                await self._audit(unit, action, _audit_payload(step), f"failed:{error}" if error else "sent")
        return await io.read()

    async def _write_group(
        self, io: DeviceIO, wanted: Wanted, where: str, group: list[Step], failures: dict[str, str]
    ) -> None:
        """One settings request. Refused as a whole, it is sent again piece by piece."""
        unit = io.unit
        # Firmware checks these against each other, so they always go together.
        together = [s for s in group if s.op["path"].endswith((".in_mode", ".initial_state"))]
        pieces = [together] if together else []
        pieces += [[step] for step in group if step not in together]
        queue = [group]
        while queue:
            part = queue.pop(0)
            error = None
            try:
                unit.restart_required |= await io.write_settings(where, part, wanted.mode)
            except httpx.TransportError:
                raise
            except Exception as exc:
                error = wanted.redact(self._why(exc))
                if part is group and len(pieces) > 1 and "mqtt" not in where:
                    queue = pieces
                else:
                    failures.update({step.key: error for step in part})
            fields = {
                step.op["path"]: transfer.HIDDEN if step.op["path"] == SECRET_PATH else step.op["value"]
                for step in part
            }
            await self._audit(unit, "config_update", {"component": where.replace("#", " "), "fields": fields},
                              f"failed:{error}" if error else "sent")
            if not error and where.endswith("#turn"):
                await self._sit_out_restart(io)
            if not error:
                for step in unit.steps:
                    if step.op.get("path") == SECRET_PATH and SECRET_PATH in fields:
                        step.result, step.detail = "sent", "a device never reports its password back"

    async def _sit_out_restart(self, io: DeviceIO) -> None:
        """The device answers for a moment longer, refuses every write, and is then gone for some seconds."""
        if not self.settings.demo_mode:
            await asyncio.sleep(TURN_GRACE_S)
        if await self._wait_at(io, io.unit.ip, RESTART_WAIT_S) is None:
            raise httpx.ConnectTimeout("")

    async def _await_location(self, io: DeviceIO, wanted: Wanted, failures: dict[str, str]) -> None:
        """Give a Gen1 its location detection back, or its old location when that finds nothing."""
        deadline = asyncio.get_running_loop().time() + LOCATION_WAIT_S
        while asyncio.get_running_loop().time() < deadline:
            if transfer.config_of(1, (await io.read()).config).get("timezone"):
                return
            await asyncio.sleep(DETECT_POLL_S)
        form = {path: gen1.field_value(path, wanted.fields[path]) for path in transfer.LOCATION if path in wanted.fields}
        if form:
            await gen1.write_page(io.client, io.unit.ip, "/settings", form, io.auth)
        # Not worth failing a rollback for: say so, and do not try again.
        wanted.fields.pop("tzautodetect", None)
        for path in transfer.LOCATION:
            wanted.fields.pop(path, None)
        wanted.not_copied.append(
            transfer.skipped("set:tzautodetect", "Detect time zone and location",
                             "the device did not find its location; its old one was set by hand")
        )

    async def _move(self, io: DeviceIO, lan: Any, batch: Replacement) -> bool:
        """The last write to the new device. Success is its MAC answering at the address."""
        unit = io.unit
        step = next((step for step in unit.steps if step.stage == "address"), None)
        if step is None:
            return True
        network, former = batch.network or {}, unit.ip
        target = network.get("ip") or batch.new_ip
        if network.get("ip") and target != former and await lan.occupied(target):
            step.result = "not_written"
            step.detail = unit.error = f"something answers at {target} now; the address was not changed"
            return False
        why = None
        try:
            await io.set_address(network)
        except httpx.TransportError:
            pass  # the old connection may drop before the answer
        except Exception as exc:
            why = self._why(exc)
        found = None if why else await self._wait_at(io, target, ADDRESS_WAIT_S if not batch.dynamic else 15.0)
        if found is None:
            found = await self._search(io, lan, former)
        landed = found is not None and not why and (found == target or (batch.dynamic and found is not None))
        if found:
            unit.ip = found
        if landed:
            step.result, step.after = "verified", found
        else:
            step.result = "failed"
            step.detail = unit.error = why or (
                f"it answers at {found}, not at {target}; open http://{found} to change its address"
                if found else
                f"it answers neither at {target} nor anywhere else in the network. Restart it; if it stays away, "
                "its own Wi-Fi network or a factory reset is the way back in"
            )
        await self._audit(unit, "address_update", {"from": former, "to": network.get("ip") or "dhcp"},
                          "verified" if landed else f"failed:{step.detail}")
        if found:
            await self._store(await io.read())
        return landed

    async def _wait_at(self, io: DeviceIO, ip: str, limit_s: float) -> str | None:
        deadline = asyncio.get_running_loop().time() + limit_s
        while True:
            if await io.mac_at(ip) == io.unit.mac:
                return ip
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(ADDRESS_POLL_S)

    async def _search(self, io: DeviceIO, lan: Any, former: str) -> str | None:
        """Look for a device that is not where it should be: a full discovery."""
        for ip in [former, *await lan.candidates()]:
            if await io.mac_at(ip) == io.unit.mac:
                return ip
        return None

    async def _rewrite(self, client: httpx.AsyncClient, units: list[Unit]) -> None:
        semaphore = asyncio.Semaphore(APPLY_CONCURRENCY)

        async def one(unit: Unit) -> None:
            async with semaphore, device_lock(unit.device_id):
                if unit.error or not unit.steps:
                    unit.state = "failed" if unit.error else "skipped"
                    return
                unit.state = "running"
                io = await self._io(client, unit)
                try:
                    before = await self._read_actions(io)
                    for step in unit.steps:
                        await self._rewrite_slot(io, step, before)
                    after = await self._read_actions(io)
                    for step in unit.steps:
                        if step.result == "pending":
                            stored = (after.get(step.op["slot"]) or {}).get("urls") == step.op["action"]["urls"]
                            step.result = "verified" if stored else "failed"
                            step.detail = None if stored else "the device did not store the value"
                    await self._store(await io.read())
                except Exception as exc:
                    unit.error = self._why(exc)
                    for step in unit.steps:
                        if step.result == "pending":
                            step.result = "unknown"
                unit.settle()

        await asyncio.gather(*(one(unit) for unit in units))

    async def _rewrite_slot(self, io: DeviceIO, step: Step, live: dict[str, dict[str, Any]]) -> None:
        unit, action = io.unit, step.op["action"]
        now = live.get(step.op["slot"])
        if now is None or (now["urls"], now["enable"]) != (step.op["before"]["urls"], action["enable"]):
            step.result, step.detail = "not_written", "changed since the preview; preview it again"
            return
        error = None
        try:
            if unit.gen < 2:
                await gen1.write_slot(io.client, unit.ip, action["event"], action["cid"], action["enable"],
                                      action["urls"], io.auth)
            else:
                await gen2.write_hook(io.client, unit.ip, action["id"], action["enable"], action["urls"], io.auth)
        except httpx.TransportError:
            raise
        except Exception as exc:
            error = step.detail = self._why(exc)
            step.result = "failed"
        payload = {"slot_id": step.op["slot"], "enabled": action["enable"],
                   "urls": [redact_url(url) for url in action["urls"]]}
        await self._audit(unit, "slot_update", payload, f"failed:{error}" if error else "sent")

    async def _restart(self, io: DeviceIO, batch: Replacement) -> None:
        unit = io.unit
        try:
            await io.restart()
        except httpx.TransportError:
            pass
        except Exception as exc:
            unit.error = f"everything is stored, but the restart failed: {self._why(exc)}"
            return
        unit.restart_required, unit.restarted = False, True
        await self._audit(unit, "config_restart", {}, "sent")
        if not self.settings.demo_mode:
            await asyncio.sleep(RESTART_GRACE_S)
        if await self._wait_at(io, unit.ip, RESTART_WAIT_S) is None:
            unit.error = f"everything is stored, but it has not answered for {RESTART_WAIT_S:g} s after its restart"
            return
        # Read everything back once more: a restart is what makes some settings real.
        live = await io.read()
        await self._store(live)
        assert batch.wanted is not None
        for step in self._adopt(unit, batch.wanted, live)[0]:
            unit.error = "after its restart the device no longer has everything that was written"
            log.warning("%s lost %s after its restart", unit.device_id, step)

    # --- records -------------------------------------------------------------------

    async def _open_record(self, batch: Replacement, live: DeviceInventory) -> None:
        """Everything a rollback needs, stored before the first write (never a password).

        A second attempt at the same replacement continues the first one's record:
        the state to go back to is the one from before anything was written.
        """
        rewrites = [
            {"device_id": unit.device_id, "slot_id": step.op["slot"],
             "old": [redact_url(url) for url in step.op["before"]["urls"]],
             "new": [redact_url(url) for url in step.op["action"]["urls"]]}
            for unit in batch.callers for step in unit.steps
        ]
        unit = batch.new
        earlier = await self.db.fetchone(
            """SELECT id, rewrites, new_ip FROM replacements WHERE old_id = ? AND new_id = ?
               AND state IN ('failed', 'partial') AND snapshot_id IN (SELECT id FROM config_snapshots)
               ORDER BY started_at DESC, rowid DESC LIMIT 1""",
            (batch.old_id, unit.device_id),
        )
        if earlier is not None:
            known = {item["slot_id"] for item in rewrites}
            kept = [item for item in json.loads(earlier["rewrites"]) if item["slot_id"] not in known]
            batch.record_id = earlier["id"]
            await self.db.execute(
                "UPDATE replacements SET state = 'running', address = ?, rewrites = ? WHERE id = ?",
                (batch.address, json.dumps(kept + rewrites), earlier["id"]),
            )
        else:
            batch.record_id, snapshot_id = str(uuid.uuid4()), str(uuid.uuid4())
            async with self.db.transaction() as conn:
                await conn.execute(
                    "INSERT INTO config_snapshots (id, device_id, taken_at, config, pinned) VALUES (?, ?, ?, ?, 1)",
                    (snapshot_id, unit.device_id, now_iso(), canonical_json(live.config)),
                )
                await conn.execute(
                    """INSERT INTO replacements (id, old_id, new_id, started_at, state, snapshot_id, address,
                                                 old_ip, new_ip, rewrites)
                       VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)""",
                    (batch.record_id, batch.old_id, unit.device_id, now_iso(), snapshot_id, batch.address,
                     batch.old_ip, unit.ip, json.dumps(rewrites)),
                )
        batch.record_state = "running"

    async def _store(self, live: DeviceInventory) -> None:
        await store_inventory(self.db, live)
        await rebuild_edges(self.db)

    async def _finish(self, batch: Replacement, fine: bool) -> None:
        others = all(unit.state in ("ok", "skipped") for unit in batch.callers)
        if batch.kind == "restore":
            batch.record_state = "done" if fine else "failed"
            log.info("restore of %s: %s", batch.new.device_id, batch.record_state)
            return
        if batch.record_id is None:
            batch.record_state = "failed"  # refused before anything was written
            return
        if batch.kind == "replace":
            state = "failed" if not fine else "done" if others else "partial"
        else:
            state = "rolled_back" if fine and others else "partial"
        async with self.db.transaction() as conn:
            await conn.execute("UPDATE replacements SET state = ? WHERE id = ?", (state, batch.record_id))
            moved = 0
            if batch.kind == "replace" and fine:
                # Not on a second attempt: by then it is replaced and has moved.
                cursor = await conn.execute(
                    """UPDATE devices SET status = 'replaced', replaced_by = ?, online = 0
                       WHERE id = ? AND replaced_by IS NOT ?""",
                    (batch.new.device_id, batch.old_id, batch.new.device_id),
                )
                moved = cursor.rowcount
            elif batch.kind == "rollback" and state == "rolled_back":
                cursor = await conn.execute(
                    "UPDATE devices SET status = 'active', replaced_by = NULL WHERE id = ? AND replaced_by = ?",
                    (batch.old_id, batch.new.device_id),
                )
                moved = cursor.rowcount
                if batch.old_ip:  # so that the actions that call it show what they call
                    await conn.execute(
                        """UPDATE devices SET ip = ? WHERE id = ? AND ip LIKE 'unassigned:%'
                           AND NOT EXISTS (SELECT 1 FROM devices WHERE ip = ?)""",
                        (batch.old_ip, batch.old_id, batch.old_ip),
                    )
            if moved:
                await self._swap_positions(conn, batch)
        batch.record_state = state
        await rebuild_edges(self.db)
        log.info("%s of %s by %s: %s", batch.kind, batch.old_id, batch.new.device_id, state)

    @staticmethod
    async def _swap_positions(conn: Any, batch: Replacement) -> None:
        """The new device takes the old one's place on the canvas; a rollback swaps back."""
        ids = (batch.old_id, batch.new.device_id)
        cursor = await conn.execute("SELECT node_id, x, y FROM node_layout WHERE node_id IN (?, ?)", ids)
        places = {row["node_id"]: (row["x"], row["y"]) for row in await cursor.fetchall()}
        await conn.execute("DELETE FROM node_layout WHERE node_id IN (?, ?)", ids)
        for source, target in (ids, ids[::-1]):
            if source in places:
                await conn.execute("INSERT INTO node_layout (node_id, x, y) VALUES (?, ?, ?)", (target, *places[source]))

    async def _audit(self, unit: Unit, action: str, payload: dict[str, Any], result: str) -> None:
        if self.settings.demo_mode and not result.startswith("failed"):
            result = "simulated"
        await record_attempt(self.db, unit.device_id, action, payload, result)
