"""Shelly devices that exist only in memory, answering like the real ones.

Demo mode replaces devices against this (SPEC §9.8), so the wizard runs the same
code as on a real network and sends nothing. The tests use it too: it imitates
what the firmware was *seen* to do on a Gen1 2.5 (fw 1.14) and a Gen3 2PM (fw
1.4.99), oddities included. When hardware shows something new, add it here.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

import httpx

from .adapters import gen2
from .catalogue import write_path
from .db import Database


def _output(idx: int) -> dict[str, Any]:
    return {"id": idx, "name": None, "auto_on": False, "auto_on_delay": 60.0, "auto_off": False,
            "auto_off_delay": 60.0, "in_mode": "follow", "initial_state": "match_input",
            "power_limit": 2800, "voltage_limit": 280, "current_limit": 10.0}


def _cover(idx: int) -> dict[str, Any]:
    return {"id": idx, "name": None, "in_mode": "dual", "initial_state": "stopped",
            "maxtime_open": 60.0, "maxtime_close": 60.0, "invert_directions": False,
            "swap_inputs": False, "power_limit": 2800,
            "motor": {"idle_power_thr": 2.0, "idle_confirm_period": 0.25},
            "safety_switch": {"enable": False, "direction": "both", "action": "stop",
                              "allowed_move": None}}


PROFILE_EVENTS = {
    "switch": ("switch.on", "switch.off"),
    "cover": ("cover.open", "cover.opening", "cover.closed", "cover.closing", "cover.stopped"),
}
# What each profile of a two-channel device consists of.
PROFILES = {
    "switch": {"switch:0": _output(0), "switch:1": _output(1)},
    "cover": {"cover:0": _cover(0)},
}


@dataclass
class FakeShelly:
    ip: str
    gen: int
    info: dict[str, Any]
    config: dict[str, Any]
    actions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    hooks: list[dict[str, Any]] = field(default_factory=list)
    supported: dict[str, Any] = field(default_factory=dict)
    schedules: list[dict[str, Any]] = field(default_factory=list)
    scripts: list[dict[str, Any]] = field(default_factory=list)
    kvs: dict[str, Any] = field(default_factory=dict)
    mqtt_pass: str | None = None
    # About to restart by itself; refuses everything until it was asked for its identity again.
    leaving: bool = False

    @property
    def mac(self) -> str:
        return str(self.info.get("mac") or "")


class RpcFailure(Exception):
    pass


class SimulatedLan(httpx.AsyncBaseTransport):
    """Every device by its address; one that is not here does not answer."""

    def __init__(self, devices: list[FakeShelly]) -> None:
        self.devices = {device.ip: device for device in devices}
        self.writes: list[tuple[str, str, Any]] = []

    # --- what the replacement job needs to know about the network

    async def occupied(self, ip: str) -> bool:
        return ip in self.devices

    async def candidates(self) -> list[str]:
        return list(self.devices)

    # --- HTTP

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        device = self.devices.get(request.url.host)
        if device is None:
            raise httpx.ConnectTimeout("", request=request)
        body = (await request.aread()).decode()
        path = request.url.path
        if path == "/shelly":
            device.leaving = False
            return httpx.Response(200, json=device.info, request=request)
        if device.gen >= 2:
            return self._rpc(device, json.loads(body), request)
        query = request.url.query.decode()
        form = parse_qsl(query or body, keep_blank_values=True)
        status, answer = self._gen1(device, path, form)
        kwargs = {"json": answer} if status == 200 else {"text": answer}
        return httpx.Response(status, request=request, **kwargs)

    def wrote(self, device: FakeShelly, what: str, value: Any) -> None:
        self.writes.append((device.ip, what, value))

    def move(self, device: FakeShelly, ip: str) -> None:
        if ip != device.ip:
            self.devices[ip] = self.devices.pop(device.ip)
            device.ip = ip

    # --- Gen1

    def _gen1(self, device: FakeShelly, path: str, form: list[tuple[str, str]]) -> tuple[int, Any]:
        config, fields = device.config, dict(form)
        if path == "/settings/actions":
            if form:
                self.wrote(device, path, form)
                self._gen1_action(device, form)
            return 200, {"actions": device.actions}
        if not form:
            return (200, config) if path == "/settings" else (200, {})
        self.wrote(device, path, fields)
        if path == "/settings/sta":
            names = {"ipv4_method": "ipv4_method", "ip": "ip", "netmask": "mask", "gateway": "gw", "dns": "dns"}
            sta = config.setdefault("wifi_sta", {})
            for key, value in fields.items():
                sta[names[key]] = value or None
            if fields.get("ip"):
                self.move(device, fields["ip"])
            return 200, sta
        parts = path.strip("/").split("/")[1:]
        target: Any = config
        if parts and parts[0] in ("relay", "roller", "light", "white", "color", "input", "emeter", "favorites"):
            name = {"favorites": "favorites", "white": "lights", "color": "lights"}.get(parts[0], f"{parts[0]}s")
            target = config[name][int(parts[1])]
        elif parts == ["cloud"]:
            if fields.get("enabled") == "true" and config["mqtt"].get("enable"):
                return 400, "cloud and MQTT exclude each other"
            target = config["cloud"]
        for key, raw in fields.items():
            if parts and parts[0] == "roller" and key == "btn_type":
                key = "button_type"  # written under one name, reported under another
            self._gen1_store(config, target, key, raw)
        if "maxtime" in fields:
            for name in ("maxtime_open", "maxtime_close"):
                target[name] = float(fields.get(name, fields["maxtime"]))
        if fields.keys() & {"timezone", "lat", "lng"}:
            config["tzautodetect"] = False
        if fields.get("mqtt_enable") == "true":
            config["cloud"]["enabled"] = False
        return 200, target

    @staticmethod
    def _gen1_store(config: dict[str, Any], target: Any, key: str, raw: str) -> None:
        if key == "name" and not raw:
            return  # answers 200 and keeps the old one
        if target is config:
            special = {"coiot_enable": "coiot.enabled", "sntp_server": "sntp.server"}
            groups = ("coiot", "mqtt", "ap_roaming", "longpush_duration_ms", "multipush_time_between_pushes_ms")
            for group in groups:
                if key.startswith(f"{group}_") and key not in (*special, "coiot_execute_enable"):
                    special[key] = f"{group}.{key[len(group) + 1:]}"
            if key in special:
                head, _, last = special[key].partition(".")
                target, key = config.setdefault(head, {}), last
                raw = "" if (key, raw) == ("peer", "mcast") else raw
        if "." not in key and key.startswith("night_mode_"):
            target, key = target.setdefault("night_mode", {}), key[len("night_mode_"):]
        old = target.get(key)
        if key in ("tz_dst", "tz_dst_auto", "positioning"):
            value: Any = raw == "1"  # these three take no "true"
        elif key == "schedule_rules":
            value = raw.split(",") if raw else []
        elif isinstance(old, bool):
            value = raw in ("true", "1")
        elif isinstance(old, int):
            value = int(float(raw))
        elif isinstance(old, float):
            value = float(raw)
        else:
            value = {"true": True, "false": False}.get(raw, raw)
        target[key] = value

    @staticmethod
    def _gen1_action(device: FakeShelly, form: list[tuple[str, str]]) -> None:
        fields = dict(form)
        urls = [value for key, value in form if key == "urls[]" and value]
        for entry in device.actions[fields["name"]]:
            if entry["index"] == int(fields["index"]):
                entry["urls"] = urls
                # An empty slot never stays enabled (#46).
                entry["enabled"] = fields["enabled"] == "true" and bool(urls)

    # --- Gen2/3

    def _rpc(self, device: FakeShelly, body: dict[str, Any], request: httpx.Request) -> httpx.Response:
        method, params = body["method"], body.get("params") or {}
        try:
            if device.leaving:
                raise RpcFailure(-109, "shutting down in 1843 ms")
            answer = {"result": self.rpc(device, method, params)}
        except RpcFailure as exc:
            code, message = exc.args
            answer = {"error": {"code": code, "message": message}}
        return httpx.Response(200, json={"id": body["id"], **answer}, request=request)

    def rpc(self, device: FakeShelly, method: str, params: dict[str, Any]) -> Any:
        reads = {
            "Shelly.GetDeviceInfo": lambda: device.info,
            "Shelly.GetConfig": lambda: device.config,
            "Shelly.ListProfiles": lambda: {"profiles": self._profiles(device)},
            "Webhook.List": lambda: {"hooks": device.hooks},
            "Webhook.ListSupported": lambda: self._supported(device),
            "Schedule.List": lambda: {"jobs": device.schedules},
            "Script.List": lambda: {"scripts": [{k: v for k, v in s.items() if k != "code"} for s in device.scripts]},
            "KVS.GetMany": lambda: {"items": {key: {"value": value} for key, value in device.kvs.items()}},
            "Mqtt.GetConfig": lambda: device.config.get("mqtt") or {},
        }
        if method in reads:
            return copy.deepcopy(reads[method]())
        if method == "Script.GetCode":
            return {"data": self._script(device, params["id"])["code"], "left": 0}
        self.wrote(device, method, params)
        name = method.replace(".", "_").lower()
        if hasattr(self, f"_do_{name}"):
            return getattr(self, f"_do_{name}")(device, params)
        if method.endswith(".SetConfig"):
            return self._set_config(device, method.split(".")[0].lower(), params)
        raise RpcFailure(404, f"No handler for {method}")

    @staticmethod
    def _profiles(device: FakeShelly) -> dict[str, Any]:
        if not device.info.get("profile"):
            return {}
        inputs = {"type": "input", "count": 2}
        return {"switch": {"components": [inputs, {"type": "switch", "count": 2}]},
                "cover": {"components": [inputs, {"type": "cover", "count": 1}]}}

    def _set_config(self, device: FakeShelly, component: str, params: dict[str, Any]) -> Any:
        name = f"{component}:{params['id']}" if "id" in params else component
        if name not in device.config:
            raise RpcFailure(-105, f"Argument 'id', value {params.get('id')} not found!")
        after = copy.deepcopy(device.config)

        def store(node: dict[str, Any], where: str) -> None:
            for key, value in node.items():
                if isinstance(value, dict):
                    store(value, f"{where}.{key}")
                elif key != "pass":
                    write_path(after, f"{where}.{key}", value)

        store(params["config"], name)
        if component == "switch":
            kind = (after.get(f"input:{params['id']}") or {}).get("type", "switch")
            mode, first = after[name].get("in_mode"), after[name].get("initial_state")
            if (mode == "momentary" and kind != "button") or (mode in ("follow", "flip") and kind == "button") or (
                first == "match_input" and mode != "follow"
            ):
                raise RpcFailure(-103, "Invalid argument 'type/in_mode/initial_state': invalid combination!")
        if component == "mqtt":
            kept = params["config"].get("pass", device.mqtt_pass)
            if kept and not after["mqtt"].get("user"):
                raise RpcFailure(-103, "Invalid argument 'user': should not be empty!")
            device.mqtt_pass = kept
        turned = name.startswith("cover:") and (
            after[name].get("invert_directions") != device.config[name].get("invert_directions")
        )
        device.config.clear()
        device.config.update(after)
        device.leaving = turned
        if component == "wifi" and "sta" in params["config"]:
            sta = after["wifi"]["sta"]
            self.move(device, sta["ip"] if sta.get("ipv4mode") == "static" else device.info.get("dhcp_ip", device.ip))
        return {"restart_required": component in ("mqtt", "ble", "cloud", "sys")}

    def _do_shelly_reboot(self, device: FakeShelly, params: dict[str, Any]) -> None:
        return None

    def _do_shelly_setprofile(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        was = device.info["profile"]
        for key in [key for key in device.config if key.split(":")[0] in PROFILES]:
            del device.config[key]
        device.config.update(copy.deepcopy(PROFILES[params["name"]]))
        device.config["sys"]["device"]["profile"] = device.info["profile"] = params["name"]
        for key in [key for key in device.config if key.startswith("input:")]:
            device.config[key]["type"] = "switch"
        device.hooks.clear()
        device.schedules.clear()
        if types := device.supported.get("types"):  # the events belong to the profile
            for event in [event for event in types if event.startswith(("switch.", "cover."))]:
                del types[event]
            types.update({event: {} for event in PROFILE_EVENTS[params["name"]]})
        return {"profile_was": was}

    @staticmethod
    def _add(items: list[dict[str, Any]], values: dict[str, Any]) -> int:
        new = next(n for n in range(1, 99) if n not in {item["id"] for item in items})
        items.append({"id": new, **values})
        return new

    @staticmethod
    def _supported(device: FakeShelly) -> Any:
        if device.supported is None:  # firmware 2.1.1 with a long list (#82)
            raise RpcFailure(-113, "Internal error: Response bigger than 2000!!")
        return device.supported

    def _do_webhook_create(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        known = gen2.supported_events(device.supported)
        if known and params["event"] not in known:
            raise RpcFailure(-103, "Invalid argument 'event'")
        defaults = {"name": None, "ssl_ca": "ca.pem", "condition": None, "repeat_period": 0}
        return {"id": self._add(device.hooks, {**defaults, **params})}

    def _do_webhook_update(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        next(hook for hook in device.hooks if hook["id"] == params["id"]).update(params)
        return {}

    def _do_webhook_delete(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        device.hooks[:] = [hook for hook in device.hooks if hook["id"] != params["id"]]
        return {}

    def _do_schedule_create(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        return {"id": self._add(device.schedules, params)}

    def _do_schedule_delete(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        device.schedules[:] = [job for job in device.schedules if job["id"] != params["id"]]
        return {}

    @staticmethod
    def _script(device: FakeShelly, script_id: int) -> dict[str, Any]:
        found = next((script for script in device.scripts if script["id"] == script_id), None)
        if found is None:
            raise RpcFailure(-105, f"Argument 'id', value {script_id} not found!")
        return found

    def _do_script_create(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        return {"id": self._add(device.scripts, {"name": params["name"], "enable": False, "running": False, "code": ""})}

    def _do_script_putcode(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        script = self._script(device, params["id"])
        if script["running"]:
            raise RpcFailure(-103, "Invalid argument 'id': The script is running!")
        script["code"] = (script["code"] if params.get("append") else "") + params["code"]
        return {"len": len(script["code"].encode())}

    def _do_script_setconfig(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        self._script(device, params["id"]).update(params["config"])
        return {"restart_required": True}

    def _do_script_start(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        self._script(device, params["id"])["running"] = True
        return {}

    def _do_script_stop(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        self._script(device, params["id"])["running"] = False
        return {}

    def _do_script_delete(self, device: FakeShelly, params: dict[str, Any]) -> None:
        self._script(device, params["id"])
        device.scripts[:] = [script for script in device.scripts if script["id"] != params["id"]]

    def _do_kvs_set(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        device.kvs[params["key"]] = params["value"]
        return {}

    def _do_kvs_delete(self, device: FakeShelly, params: dict[str, Any]) -> Any:
        device.kvs.pop(params["key"], None)
        return {}


async def load_lan(db: Database, lan_class: type[SimulatedLan] = SimulatedLan) -> SimulatedLan:
    """The demo network as the database has it: what is online, with its last config."""
    devices = []
    for row in await db.fetchall("SELECT * FROM devices WHERE online = 1 AND status = 'active'"):
        latest = await db.fetchone(
            """SELECT config FROM config_snapshots WHERE device_id = ?
               ORDER BY taken_at DESC, rowid DESC LIMIT 1""",
            (row["id"],),
        )
        stored = json.loads(latest["config"]) if latest is not None else {}
        device = FakeShelly(
            ip=row["ip"],
            gen=row["gen"],
            info=json.loads(row["raw_info"] or "{}"),
            config=stored.get("settings" if row["gen"] < 2 else "config") or {},
            actions=copy.deepcopy(stored.get("actions") or {}) if row["gen"] < 2 else {},
            supported=stored.get("supported") or {},
            schedules=stored.get("schedules") or [],
            scripts=stored.get("scripts") or [],
            kvs=stored.get("kvs") or {},
        )
        # The action slots are what the editor changes, so they are the truth.
        slots = await db.fetchall("SELECT * FROM action_slots WHERE device_id = ?", (row["id"],))
        for slot in slots:
            urls = [
                url["raw_url"]
                for url in await db.fetchall(
                    "SELECT raw_url FROM action_urls WHERE slot_id = ? ORDER BY position", (slot["id"],)
                )
            ]
            if row["gen"] < 2:
                entry = {"index": slot["source_idx"], "urls": urls, "enabled": bool(slot["enabled"])}
                entries = device.actions.setdefault(slot["native_key"], [])
                entries[:] = sorted(
                    [other for other in entries if other["index"] != entry["index"]] + [entry],
                    key=lambda item: item["index"],
                )
            elif gen2.hook_id_of(slot["id"]) is not None:
                device.hooks.append(
                    {"id": gen2.hook_id_of(slot["id"]), "cid": slot["source_idx"], "event": slot["native_key"],
                     "enable": bool(slot["enabled"]), "name": slot["name"], "urls": urls,
                     "ssl_ca": "ca.pem", "condition": None, "repeat_period": 0}
                )
        devices.append(device)
    return lan_class(devices)
