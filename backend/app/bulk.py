"""Bulk base configuration: plan, apply, revert (SPEC §8.2).

A **plan** reads every device live and writes nothing. **Applying** it re-reads
each device, refuses one that changed since the preview, writes, re-reads and
compares field by field. **Reverting** a job is a new plan that puts the old
fields back, previewed and applied like any other.

Plans and jobs live in memory only. A plan can hold an MQTT password, which must
never reach the database, a log or an API response.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from .adapters import gen1, gen2
from .adapters.base import channel_label
from .catalogue import (
    LOCATION_KEYS,
    MISSING,
    MQTT_KEYS,
    SECRET_PATH,
    SETTINGS,
    InvalidValue,
    check_value,
    decode,
    encode,
    read_path,
    relay_indexes,
    same,
    unsupported,
    write_path,
)
from .config import Settings
from .db import Database
from .discovery import ScanManager, auth_for, load_credentials, rescan_device, store_snapshot
from .models import (
    ConfigChange,
    ConfigDevicePlan,
    ConfigJob,
    ConfigJobDevice,
    ConfigPlan,
    ConfigSkipped,
    ConfigTarget,
    ReplacementInfo,
)
from .slots import device_lock, record_attempt

log = logging.getLogger(__name__)

PLAN_READS = 8
APPLY_CONCURRENCY = 4
PLAN_TTL_S = 30 * 60
JOBS_KEPT = 20
RESTART_WAIT_S = 45.0
RESTART_POLL_S = 2.0
# After a restart command a device still answers for a moment.
RESTART_GRACE_S = 4.0
# A Gen1 blanks its time zone and location while it looks them up again. The
# lookup takes about 2 s, or never answers when it was asked too often.
DETECT_WAIT_S = 20.0
DETECT_POLL_S = 1.0
LOCATION_PATHS = ("timezone", "lat", "lng")
HIDDEN = "(hidden)"


class BulkError(Exception):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


@dataclass
class Desired:
    """One value wanted on one device; `native` overrides the encoding (revert)."""

    key: str
    idx: int = 0
    channel_id: str | None = None
    value: Any = field(default=None, repr=False)
    native: dict[str, Any] | None = field(default=None, repr=False)
    skip: str | None = None


@dataclass
class Change:
    key: str
    idx: int
    channel_id: str | None
    channel_label: str | None
    before: Any
    after: Any = field(repr=False)
    native: dict[str, Any] = field(repr=False)
    undo: dict[str, Any] = field(repr=False)
    # pending | verified | sent | failed | not_written | unknown
    result: str = "pending"
    detail: str | None = None

    @property
    def secret(self) -> bool:
        return SETTINGS[self.key].type == "secret"

    def public(self) -> ConfigChange:
        return ConfigChange(
            key=self.key,
            label=SETTINGS[self.key].label,
            channel_id=self.channel_id,
            channel_label=self.channel_label,
            before=None if self.secret else self.before,
            after=None if self.secret else self.after,
            secret=self.secret,
            result=self.result,
            detail=self.detail,
        )


@dataclass
class DevicePlan:
    device_id: str
    name: str | None
    ip: str
    gen: int
    model: str
    mac: str | None = None
    # Gen1 location to fall back on when switching detection on finds nothing.
    fallback: dict[str, Any] = field(default_factory=dict)
    changes: list[Change] = field(default_factory=list)
    skipped: list[ConfigSkipped] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    # Filled in while the plan is applied.
    state: str = "pending"
    restart_required: bool = False
    restarted: bool = False

    @property
    def needs_restart(self) -> bool:
        """MQTT is the one catalogue group that only takes effect after a restart."""
        return any(change.key in MQTT_KEYS for change in self.changes)

    def redact(self, text: str) -> str:
        """A device may quote what it was sent; never pass a password on."""
        for change in self.changes:
            secret = change.native.get(SECRET_PATH)
            if secret:
                text = text.replace(str(secret), HIDDEN)
        return text

    def forget_secrets(self) -> None:
        for change in self.changes:
            if change.secret:
                change.native.pop(SECRET_PATH, None)
                change.after = None

    def public_plan(self) -> ConfigDevicePlan:
        return ConfigDevicePlan(
            device_id=self.device_id,
            name=self.name,
            ip=self.ip,
            gen=self.gen,
            changes=[change.public() for change in self.changes],
            skipped=self.skipped,
            warnings=self.warnings,
            error=self.error,
            needs_restart=self.needs_restart,
        )

    def public_job(self) -> ConfigJobDevice:
        return ConfigJobDevice(
            device_id=self.device_id,
            name=self.name,
            ip=self.ip,
            state=self.state,
            changes=[change.public() for change in self.changes],
            error=self.error,
            restart_required=self.restart_required,
            restarted=self.restarted,
        )


@dataclass
class Batch:
    """A plan, and later the job that applied it."""

    id: str
    devices: list[DevicePlan]
    simulated: bool
    status: str = "planned"  # planned | running | done
    # A replacement (SPEC §9.3) brings its own way of being applied.
    runner: Callable[[Any, bool], Awaitable[None]] | None = None

    def info(self) -> ReplacementInfo | None:
        return None


# --- talking to a device -------------------------------------------------------


def component_of(path: str) -> str:
    """Which write request a native field belongs to: `relays.1`, `mqtt`, `sys`…"""
    parts = path.split(".")
    if parts[0] == "relays":
        return f"relays.{parts[1]}"
    if parts[0] in ("mqtt", "cloud", "sys") or ":" in parts[0]:
        return parts[0]
    return "settings"


class DeviceAccess:
    """One real device: read its config, write one component, restart it."""

    def __init__(self, client: httpx.AsyncClient, ip: str, gen: int, auth: httpx.Auth | None):
        self.client, self.ip, self.gen, self.auth = client, ip, gen, auth

    async def read(self) -> dict[str, Any]:
        if self.gen >= 2:
            return await gen2.rpc(self.client, self.ip, "Shelly.GetConfig", auth=self.auth)
        response = await self.client.get(f"http://{self.ip}/settings", auth=self.auth)
        response.raise_for_status()
        return response.json()

    async def write(self, component: str, fields: dict[str, Any]) -> bool:
        """Write one component's fields; True when the device wants a restart."""
        if self.gen >= 2:
            return await gen2.write_config(self.client, self.ip, component, fields, self.auth)
        await gen1.write_settings(self.client, self.ip, component, fields, self.auth)
        return component == "mqtt"

    async def restart(self) -> None:
        if self.gen >= 2:
            await gen2.rpc(self.client, self.ip, "Shelly.Reboot", auth=self.auth)
        else:
            response = await self.client.get(f"http://{self.ip}/reboot", auth=self.auth)
            response.raise_for_status()


class DemoAccess:
    """A fixture device: the same calls against its stored config, no network."""

    def __init__(self, db: Database, device_id: str, gen: int):
        self.db, self.device_id, self.gen = db, device_id, gen

    async def _stored(self) -> dict[str, Any]:
        row = await self.db.fetchone(
            """SELECT config FROM config_snapshots WHERE device_id = ?
               ORDER BY taken_at DESC, rowid DESC LIMIT 1""",
            (self.device_id,),
        )
        return json.loads(row["config"]) if row is not None else {}

    async def read(self) -> dict[str, Any]:
        row = await self.db.fetchone("SELECT online FROM devices WHERE id = ?", (self.device_id,))
        if row is None or not row["online"]:
            raise httpx.ConnectTimeout("")
        return (await self._stored()).get("config" if self.gen >= 2 else "settings") or {}

    async def write(self, component: str, fields: dict[str, Any]) -> bool:
        stored = await self._stored()
        config = stored.setdefault("config" if self.gen >= 2 else "settings", {})
        for path, value in fields.items():
            if path != SECRET_PATH:
                write_path(config, path, value)
        await store_snapshot(self.db, self.device_id, stored)
        return component == "mqtt"

    async def restart(self) -> None:
        return None


def _mac_of(gen: int, config: dict[str, Any]) -> str | None:
    mac = read_path(config, "device.mac" if gen < 2 else "sys.device.mac")
    return str(mac).upper() if mac is not MISSING and mac else None


def _failure(exc: Exception, timeout_s: float) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        if exc.response.status_code == 401:
            return "authentication required"
        body = exc.response.text.strip()[:120]
        return f"HTTP {exc.response.status_code}" + (f": {body}" if body else "")
    if isinstance(exc, httpx.TimeoutException):
        return f"no answer within {timeout_s:g} s"
    if isinstance(exc, httpx.TransportError):
        return "the device is not reachable"
    return str(exc) or type(exc).__name__


# --- planning ------------------------------------------------------------------


def plan_changes(plan: DevicePlan, config: dict[str, Any], desired: list[Desired], labels: dict[str, str]) -> None:
    """Fill in changes, skipped items and warnings from a config just read."""
    gen = plan.gen

    def skip(item: Desired, reason: str) -> None:
        plan.skipped.append(
            ConfigSkipped(
                key=item.key,
                label=SETTINGS[item.key].label,
                channel_id=item.channel_id,
                channel_label=labels.get(item.channel_id or ""),
                reason=reason,
            )
        )

    def add(item: Desired) -> None:
        reason = item.skip or unsupported(gen, plan.model, config, item.key, item.value, item.idx)
        if reason:
            return skip(item, reason)
        native = item.native if item.native is not None else encode(gen, item.key, item.value, item.idx)
        undo = {path: read_path(config, path) for path in native}
        secret = item.key == "mqtt_pass"
        if not secret:
            if MISSING in undo.values():
                return skip(item, "this device does not report the setting")
            if all(same(undo[path], value) for path, value in native.items()):
                return None  # already in place: not a change
        plan.changes.append(
            Change(
                key=item.key,
                idx=item.idx,
                channel_id=item.channel_id,
                channel_label=labels.get(item.channel_id or ""),
                before=None if secret else decode(gen, item.key, config, item.idx),
                after=item.value,
                native=dict(native),
                undo={} if secret else undo,
            )
        )

    for item in desired:
        add(item)

    if any(change.key == "location_auto" and change.after for change in plan.changes):
        old = {path: read_path(config, path) for path in LOCATION_PATHS}
        for item in desired:
            if item.key in LOCATION_KEYS and item.native:
                old.update(item.native)
        # An unknown location reads as null and 500 degrees.
        if (
            MISSING not in old.values()
            and old["timezone"]
            and all(abs(old[axis]) <= 180 for axis in ("lat", "lng"))
        ):
            plan.fallback = old

    changed = {change.key for change in plan.changes}

    # Writing any location value switches a Gen1's auto-detection off by itself.
    # Say so in the preview, and record it so that a revert switches it back on.
    detecting = gen < 2 and read_path(config, "tzautodetect") is True
    if detecting and changed.intersection(LOCATION_KEYS):
        before = len(plan.changes)
        add(Desired("location_auto", value=False))
        plan.changes.insert(0, *plan.changes[before:])
        del plan.changes[before + 1 :]
        plan.warnings.append(
            "This device finds its time zone and location by itself. Setting them by hand turns "
            "that off."
        )

    # Both generations need a server to enable MQTT; Gen2/3 refuses without one.
    enable = next((c for c in plan.changes if c.key == "mqtt_enable" and c.after is True), None)
    server = next((c.after for c in plan.changes if c.key == "mqtt_server"), MISSING)
    if server is MISSING:
        server = decode(gen, "mqtt_server", config)
    if enable is not None and (server is MISSING or not server):
        plan.changes.remove(enable)
        skip(Desired("mqtt_enable"), "MQTT needs a server before it can be enabled")
        enable = None

    # A password without a user means nothing, and Gen2/3 refuses it.
    password = next((c for c in plan.changes if c.key == "mqtt_pass"), None)
    user = next((c.after for c in plan.changes if c.key == "mqtt_user"), MISSING)
    if user is MISSING:
        user = decode(gen, "mqtt_user", config)
    if password is not None and (user is MISSING or not user):
        plan.changes.remove(password)
        skip(Desired("mqtt_pass"), "a password needs an MQTT user")
        password = None

    # A Gen1 drops its cloud connection the moment MQTT is enabled, and does not
    # take it up again by itself. Recorded as a change so that a revert does.
    if enable is not None and gen < 2 and read_path(config, "cloud.enabled") is True:
        add(Desired("cloud", value=False))
        plan.warnings.append("Enabling MQTT disconnects this device from the Shelly cloud.")

    if plan.needs_restart:
        plan.warnings.append("MQTT settings take effect after a restart.")
    if password is not None:
        plan.warnings.append("The MQTT password is sent, but a device never reports it back to check.")
    elif user and "mqtt_user" in changed and not any(d.native is not None for d in desired):
        plan.warnings.append("The MQTT user changes, but no new password was given.")


class BulkManager:
    """One configuration job at a time, and never while a scan runs (SPEC §8.2)."""

    def __init__(self, db: Database, settings: Settings, scans: ScanManager) -> None:
        self.db = db
        self.settings = settings
        self.scans = scans
        self.plans: dict[str, Batch] = {}
        self.jobs: dict[str, Batch] = {}
        self._task: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(self.settings.http_timeout_s), follow_redirects=True
        )

    async def _access(self, client: httpx.AsyncClient, plan: DevicePlan) -> DeviceAccess | DemoAccess:
        if self.settings.demo_mode:
            return DemoAccess(self.db, plan.device_id, plan.gen)
        credentials = (await load_credentials(self.db)).get(plan.device_id)
        auth = auth_for(plan.gen, *credentials) if credentials else None
        return DeviceAccess(client, plan.ip, plan.gen, auth)

    async def _read(self, access: DeviceAccess | DemoAccess, plan: DevicePlan) -> dict[str, Any]:
        """Read a device's config, making sure it is still the same device."""
        config = await access.read()
        mac = _mac_of(plan.gen, config)
        if plan.mac and mac and mac != plan.mac:
            raise BulkError(409, "wrong_device", f"another device now answers at {plan.ip}")
        return config

    # --- plan ------------------------------------------------------------------

    async def plan(self, targets: list[ConfigTarget]) -> ConfigPlan:
        wanted: dict[str, list[Desired]] = {}
        names: dict[str, str] = {}
        for target in targets:
            items = wanted.setdefault(target.device_id, [])
            channel = None
            if target.channel_id is not None:
                channel = await self.db.fetchone(
                    "SELECT id, kind, idx FROM channels WHERE id = ? AND device_id = ?",
                    (target.channel_id, target.device_id),
                )
                if channel is None:
                    raise BulkError(404, "not_found", f"no channel {target.channel_id} on that device")
            for key, raw in target.values.items():
                try:
                    value = check_value(key, raw)
                except InvalidValue as exc:
                    raise BulkError(422, "invalid_value", str(exc)) from exc
                if key == "name" and value:
                    if names.setdefault(value, target.device_id) != target.device_id:
                        raise BulkError(422, "duplicate_name", f"two devices cannot both be named {value!r}")
                items.extend(await self._expand(target.device_id, channel, key, value))
        return await self._make_plan(wanted)

    async def _expand(self, device_id: str, channel: Any, key: str, value: Any) -> list[Desired]:
        """A relay setting without a channel means every relay of the device."""
        if SETTINGS[key].scope == "device":
            if channel is not None:
                raise BulkError(422, "invalid_target", f"{SETTINGS[key].label} is set per device, not per channel")
            return [Desired(key, value=value)]
        if channel is not None:
            skip = None if channel["kind"] == "relay" else "this setting applies to relays only"
            return [Desired(key, channel["idx"], channel["id"], value, skip=skip)]
        relays = await self.db.fetchall(
            "SELECT id, idx FROM channels WHERE device_id = ? AND kind = 'relay' ORDER BY idx",
            (device_id,),
        )
        if not relays:
            return [Desired(key, value=value, skip="this device has no relay")]
        if SETTINGS[key].individual and len(relays) > 1:
            return [Desired(key, value=value, skip="choose which channel gets this name")]
        return [Desired(key, relay["idx"], relay["id"], value) for relay in relays]

    async def _make_plan(self, wanted: dict[str, list[Desired]]) -> ConfigPlan:
        semaphore = asyncio.Semaphore(PLAN_READS)
        async with self._client() as client:

            async def one(device_id: str, desired: list[Desired]) -> DevicePlan:
                async with semaphore:
                    return await self._plan_device(client, device_id, desired)

            devices = await asyncio.gather(*(one(*item) for item in wanted.items()))
        batch = Batch(str(uuid.uuid4()), list(devices), self.settings.demo_mode)
        self.register(batch)
        return ConfigPlan(
            plan_id=batch.id,
            devices=[device.public_plan() for device in batch.devices],
            simulated=batch.simulated,
        )

    def register(self, batch: Batch) -> None:
        """Keep a plan until it is applied, for half an hour at most."""
        self.plans[batch.id] = batch
        asyncio.get_running_loop().call_later(PLAN_TTL_S, self.plans.pop, batch.id, None)

    async def _plan_device(
        self, client: httpx.AsyncClient, device_id: str, desired: list[Desired]
    ) -> DevicePlan:
        row = await self.db.fetchone("SELECT * FROM devices WHERE id = ?", (device_id,))
        if row is None:
            raise BulkError(404, "not_found", f"no device {device_id}")
        try:
            mac = json.loads(row["raw_info"] or "{}").get("mac")
        except (json.JSONDecodeError, AttributeError):
            mac = None
        plan = DevicePlan(
            device_id=device_id,
            name=row["name"],
            ip=row["ip"],
            gen=row["gen"],
            model=row["model"],
            mac=str(mac).upper() if mac else None,
        )
        rows = await self.db.fetchall(
            "SELECT id, kind, idx, name FROM channels WHERE device_id = ?", (device_id,)
        )
        labels = {ch["id"]: ch["name"] or channel_label(ch["kind"], ch["idx"]) for ch in rows}
        try:
            config = await self._read(await self._access(client, plan), plan)
        except Exception as exc:  # one unreadable device never blocks the plan
            plan.error = _failure(exc, self.settings.http_timeout_s)
            return plan
        plan_changes(plan, config, desired, labels)
        return plan

    # --- apply -----------------------------------------------------------------

    async def apply(self, plan_id: str, restart: bool) -> str:
        if self.scans.running:
            raise BulkError(409, "scan_running", "a scan is running; try again when it finishes")
        if self.running:
            raise BulkError(409, "job_running", "another configuration job is running")
        # Taken out of the plans: a plan is applied once.
        batch = self.plans.pop(plan_id, None)
        if batch is None:
            raise BulkError(404, "plan_gone", "this preview has expired; preview the changes again")
        batch.status = "running"
        self.jobs[batch.id] = batch
        for stale in list(self.jobs)[:-JOBS_KEPT]:
            del self.jobs[stale]
        self._task = asyncio.create_task(self._run(batch, restart))
        return batch.id

    async def _run(self, batch: Batch, restart: bool) -> None:
        semaphore = asyncio.Semaphore(APPLY_CONCURRENCY)
        try:
            if batch.runner is not None:
                return await batch.runner(batch, restart)
            async with self._client() as client:

                async def one(plan: DevicePlan) -> None:
                    async with semaphore:
                        try:
                            await self._apply_device(client, plan, restart)
                        except Exception as exc:  # one device never stops the others
                            plan.error = plan.redact(_failure(exc, self.settings.http_timeout_s))
                            log.error("configuring %s failed: %s", plan.device_id, plan.error)
                            for change in plan.changes:
                                if change.result == "pending":
                                    change.result = "unknown"
                            plan.state = "failed"
                        finally:
                            plan.forget_secrets()

                await asyncio.gather(*(one(plan) for plan in batch.devices))
        finally:
            batch.status = "done"

    async def _apply_device(
        self, client: httpx.AsyncClient, plan: DevicePlan, restart: bool
    ) -> None:
        if plan.error or not plan.changes:
            plan.state = "failed" if plan.error else "skipped"
            for change in plan.changes:
                change.result = "not_written"
            return
        plan.state = "running"
        access = await self._access(client, plan)
        async with device_lock(plan.device_id):
            refused = await self._refusal(access, plan)
            if refused:
                for change in plan.changes:
                    change.result = "not_written"
                plan.state, plan.error = "failed", refused
            else:
                await self._write_and_verify(access, plan)
                if plan.restart_required and restart:
                    await self._restart(access, plan)
        if not refused or not self.settings.demo_mode:
            await self._refresh(plan)

    async def _refusal(self, access: DeviceAccess | DemoAccess, plan: DevicePlan) -> str | None:
        """Why this device must not be written, checked right before writing."""
        try:
            config = await self._read(access, plan)
        except Exception as exc:
            return _failure(exc, self.settings.http_timeout_s)
        for change in plan.changes:
            for path, before in change.undo.items():
                if not same(read_path(config, path), before):
                    return f"changed since the preview ({SETTINGS[change.key].label}); preview it again"
            if SETTINGS[change.key].scope == "relay" and change.idx not in relay_indexes(plan.gen, config):
                return "changed since the preview (its mode); preview it again"
        return None

    async def _write_and_verify(self, access: DeviceAccess | DemoAccess, plan: DevicePlan) -> None:
        requests: dict[str, dict[str, Any]] = {}
        for change in plan.changes:
            for path, value in change.native.items():
                requests.setdefault(component_of(path), {})[path] = value

        if "cloud" in requests:  # refused, or undone, while MQTT is still enabled
            requests["cloud"] = requests.pop("cloud")

        failures: dict[str, str] = {}
        attempted: list[str] = []
        lost = False
        for component, fields in requests.items():
            if lost:
                break
            attempted.append(component)
            try:
                if await access.write(component, fields):
                    plan.restart_required = True
            except Exception as exc:
                failures[component] = plan.redact(_failure(exc, self.settings.http_timeout_s))
                lost = isinstance(exc, httpx.TransportError)

        located = True
        if not failures and any(c.key == "location_auto" and c.after for c in plan.changes):
            located = await self._await_location(access, plan)

        try:
            stored: dict[str, Any] | None = await self._read(access, plan)
        except Exception as exc:
            stored = None
            plan.error = f"could not be read back: {_failure(exc, self.settings.http_timeout_s)}"

        for change in plan.changes:
            components = {component_of(path) for path in change.native}
            failure = next((failures[c] for c in components if c in failures), None)
            if not components.intersection(attempted):
                change.result, change.detail = "not_written", "the device stopped answering"
            elif stored is None:
                change.result, change.detail = "unknown", failure or "written, but not checked"
            elif change.secret:
                change.result, change.detail = ("failed", failure) if failure else (
                    "sent",
                    "a device never reports its password back",
                )
            elif all(same(read_path(stored, path), value) for path, value in change.native.items()):
                change.result = "verified"
            else:
                change.result = "failed"
                change.detail = failure or "the device did not store the value"
            if change.key == "location_auto" and not located:
                change.result = "failed"
                change.detail = "the device did not find its location" + (
                    "; its previous one was set by hand" if plan.fallback else ""
                )

        for component in attempted:
            results = {
                change.result
                for change in plan.changes
                if component in {component_of(path) for path in change.native}
            }
            await self._audit(plan, component, requests[component], results, failures.get(component))

        good = [change.result in ("verified", "sent") for change in plan.changes]
        plan.state = "ok" if all(good) else "partial" if any(good) else "failed"
        if plan.state != "ok" and not plan.error:
            plan.error = next((change.detail for change in plan.changes if change.detail and change.result != "sent"), None)
        if not any(
            change.key in MQTT_KEYS and change.result in ("verified", "sent")
            for change in plan.changes
        ):
            plan.restart_required = False

    async def _await_location(self, access: DeviceAccess | DemoAccess, plan: DevicePlan) -> bool:
        """Wait for a Gen1 to find its location; without one it has no clock.

        When the lookup does not answer, the old location is written back by
        hand, which switches the detection off again: a device that knows the
        time matters more than how it learned it.
        """
        deadline = asyncio.get_running_loop().time() + DETECT_WAIT_S
        while True:
            try:
                if (await self._read(access, plan)).get("timezone"):
                    return True
            except httpx.HTTPError:
                pass
            if asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(DETECT_POLL_S)
        if plan.fallback:
            fields = {**plan.fallback, "tzautodetect": False}
            try:
                await access.write("settings", fields)
            except Exception as exc:
                failure = _failure(exc, self.settings.http_timeout_s)
                await self._audit(plan, "settings", fields, {"failed"}, failure)
                plan.fallback = {}
            else:
                await self._audit(plan, "settings", fields, {"sent"}, None)
        return False

    async def _audit(
        self, plan: DevicePlan, component: str, fields: dict[str, Any], results: set[str], failure: str | None
    ) -> None:
        payload = {
            "component": component,
            "fields": {path: HIDDEN if path == SECRET_PATH else value for path, value in fields.items()},
        }
        if self.settings.demo_mode:
            result = "simulated"
        elif results <= {"verified", "sent"}:
            result = "verified" if "verified" in results else "sent"
        else:
            result = f"failed:{failure or ('unverified' if 'unknown' in results else 'verify_mismatch')}"
        await record_attempt(self.db, plan.device_id, "config_update", payload, result)

    async def _restart(self, access: DeviceAccess | DemoAccess, plan: DevicePlan) -> None:
        """Restart after the writes were verified, and wait for the device to return."""
        if plan.state != "ok":
            plan.error = f"{plan.error}; not restarted" if plan.error else "not restarted"
            return
        try:
            await access.restart()
        except Exception as exc:
            reason = _failure(exc, self.settings.http_timeout_s)
            await record_attempt(self.db, plan.device_id, "config_restart", {}, f"failed:{reason}")
            plan.error = f"the settings are stored, but the restart failed: {reason}"
            return
        plan.restart_required, plan.restarted = False, True
        await record_attempt(
            self.db,
            plan.device_id,
            "config_restart",
            {},
            "simulated" if self.settings.demo_mode else "sent",
        )
        if self.settings.demo_mode:
            return
        await asyncio.sleep(RESTART_GRACE_S)
        deadline = asyncio.get_running_loop().time() + RESTART_WAIT_S
        while asyncio.get_running_loop().time() < deadline:
            try:
                await self._read(access, plan)
                return
            except Exception:
                await asyncio.sleep(RESTART_POLL_S)
        plan.error = f"the settings are stored, but it has not answered for {RESTART_WAIT_S:g} s after its restart"

    async def _refresh(self, plan: DevicePlan) -> None:
        """Mirror the device locally: names, channels, a fresh snapshot, the edges."""
        if self.settings.demo_mode:
            for change in plan.changes:
                if change.key == "name":
                    await self.db.execute(
                        "UPDATE devices SET name = ? WHERE id = ?", (change.after, plan.device_id)
                    )
                elif change.key == "channel_name":
                    await self.db.execute(
                        "UPDATE channels SET name = ? WHERE id = ?", (change.after, change.channel_id)
                    )
            return
        error = await rescan_device(self.db, self.settings, plan.device_id)
        if error and plan.state != "failed":
            log.warning("re-reading %s after configuring it failed: %s", plan.device_id, error)

    # --- report and revert -------------------------------------------------------

    def job(self, job_id: str) -> Batch:
        batch = self.jobs.get(job_id)
        if batch is None:
            raise BulkError(404, "not_found", f"no job {job_id}")
        return batch

    def report(self, job_id: str) -> ConfigJob:
        batch = self.job(job_id)
        return ConfigJob(
            job_id=batch.id,
            status="running" if batch.status == "running" else "done",
            devices=[device.public_job() for device in batch.devices],
            simulated=batch.simulated,
            replacement=batch.info(),
        )

    async def revert(self, job_id: str) -> ConfigPlan:
        """Plan the old values back for everything the job wrote, or may have."""
        batch = self.job(job_id)
        if batch.status == "running":
            raise BulkError(409, "job_running", "this job is still running")
        if batch.runner is not None:
            raise BulkError(409, "use_rollback", "a replacement is undone by its own rollback"
                            if batch.info() else "this job cannot be reverted")
        wanted: dict[str, list[Desired]] = {}
        for device in batch.devices:
            items = []
            redetects = any(c.key == "location_auto" and c.before is True for c in device.changes)
            for change in device.changes:
                if change.result == "not_written":
                    continue
                skip = None
                if change.secret:
                    skip = "the previous password is not known"
                elif redetects and change.key in LOCATION_KEYS:
                    skip = "the device finds its own value again"
                items.append(
                    Desired(change.key, change.idx, change.channel_id, change.before, change.undo, skip)
                )
            if items:
                wanted[device.device_id] = items
        if not wanted:
            raise BulkError(409, "nothing_to_revert", "this job changed nothing")
        return await self._make_plan(wanted)

    async def cancel(self) -> None:
        """Stop the running job, if any (shutdown path)."""
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: B014 - shutdown is best effort
            pass
