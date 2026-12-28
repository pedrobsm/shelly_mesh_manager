"""What a replacement copies, and how it differs from what a device has (SPEC §9.3).

`ROWS` is the allow-list: every setting that is copied, with the paths each
generation reports it under. `NEVER` is what is left behind on purpose. Whatever
a snapshot holds that is in neither is reported, so that a field of a newer
firmware is never lost without a word.

Nothing here talks to a device. `wanted_from()` turns a snapshot into the state
the new device should have; `build_steps()` compares that with what a device
reports now. A write is verified by building the steps again: one that is still
there did not arrive.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable

from .adapters import gen2
from .adapters.base import channel_label, slot_label
from .adapters.gen1 import event_for_key
from .catalogue import MISSING, SECRET_PATH, read_path, same
from .models import ConfigChange, ConfigSkipped


@dataclass(frozen=True)
class Row:
    label: str
    gen1: tuple[str, ...] = ()
    gen2: tuple[str, ...] = ()


def _row(label: str, gen1: str = "", gen2: str = "") -> Row:
    return Row(label, tuple(gen1.split()), tuple(gen2.split()))


def _each(names: str, fields: str) -> str:
    """`_each("switch cover", "a b")` → every field of every component."""
    return " ".join(f"{name}:*.{item}" for name in names.split() for item in fields.split())


_OUTPUTS = "switch cover light rgb rgbw"
_LIGHTS = "light rgb rgbw"

# In a pattern `*` is one number and `**` everything below.
ROWS: tuple[Row, ...] = (
    _row("Mode", "mode", "sys.device.profile"),
    _row("Device name", "name", "sys.device.name"),
    _row(
        "Name",
        "relays.*.name rollers.*.name lights.*.name inputs.*.name emeters.*.name favorites.*.name",
        _each(f"{_OUTPUTS} input", "name"),
    ),
    _row("Time zone", "timezone", "sys.location.tz"),
    _row("Latitude", "lat", "sys.location.lat"),
    _row("Longitude", "lng", "sys.location.lon"),
    _row("Detect time zone and location", "tzautodetect"),
    _row("Daylight saving time", "tz_dst_auto tz_dst tz_utc_offset"),
    # Inputs
    _row(
        "Button type",
        "relays.*.btn_type relays.*.btn1_type relays.*.btn2_type rollers.*.button_type "
        "lights.*.btn_type lights.*.btn1_type lights.*.btn2_type inputs.*.btn_type",
        _each("input", "type") + " " + _each(_OUTPUTS, "in_mode"),
    ),
    _row(
        "Button reversed",
        "relays.*.btn_reverse relays.*.btn1_reverse relays.*.btn2_reverse rollers.*.btn_reverse "
        "lights.*.btn_reverse lights.*.btn1_reverse lights.*.btn2_reverse inputs.*.btn_reverse",
        _each("input", "invert"),
    ),
    _row(
        "Push timing",
        "longpush_time longpush_duration_ms.min longpush_duration_ms.max "
        "multipush_time_between_pushes_ms.max",
    ),
    _row(
        "Input options",
        "",
        _each(
            "input",
            "enable factory_reset report_thr range_map xpercent.** xcounts.** xfreq.** "
            "count_rep_thr freq_window freq_rep_thr",
        ),
    ),
    _row("Inputs locked", "", _each(_OUTPUTS, "in_locked")),
    _row("Reset with the switch", "factory_reset_from_switch pon_wifi_reset"),
    # Relays and what all outputs share
    _row(
        "Power-on state",
        "relays.*.default_state rollers.*.default_state lights.*.default_state",
        _each(_OUTPUTS, "initial_state"),
    ),
    _row("Auto-on", "relays.*.auto_on lights.*.auto_on", _each(_OUTPUTS, "auto_on auto_on_delay")),
    _row(
        "Auto-off", "relays.*.auto_off lights.*.auto_off", _each(_OUTPUTS, "auto_off auto_off_delay")
    ),
    _row("Appliance type", "relays.*.appliance_type emeters.*.appliance_type"),
    _row("Appliance type", "", "sys.ui_data.consumption_types"),
    _row("Current clamp", "emeters.*.ctraf_type"),
    _row(
        "Limits",
        "max_power relays.*.max_power emeters.*.max_power",
        _each(
            _OUTPUTS,
            "power_limit current_limit voltage_limit undervoltage_limit autorecover_voltage_errors",
        ),
    ),
    _row("Measurement reversed", "", _each("switch", "reverse")),
    _row(
        "Weekly schedule",
        " ".join(f"{kind}.*.{name}" for kind in ("relays", "rollers", "lights")
                 for name in ("schedule_rules", "schedule")),
    ),
    # Rollers and covers
    _row(
        "Travel time",
        "rollers.*.maxtime rollers.*.maxtime_open rollers.*.maxtime_close",
        _each("cover", "maxtime_open maxtime_close"),
    ),
    _row("Input mode", "rollers.*.input_mode"),
    _row(
        "Directions",
        "rollers.*.swap rollers.*.swap_inputs lights.*.swap_inputs",
        _each("cover", "invert_directions swap_inputs"),
    ),
    _row(
        "Motor",
        "rollers.*.ends_delay rollers.*.off_power",
        _each("cover", "motor.** maintenance_mode slat.**"),
    ),
    _row(
        "Obstacle detection",
        "rollers.*.obstacle_mode rollers.*.obstacle_action rollers.*.obstacle_power "
        "rollers.*.obstacle_delay",
        _each("cover", "obstruction_detection.**"),
    ),
    _row(
        "Safety switch",
        "rollers.*.safety_mode rollers.*.safety_action rollers.*.safety_allowed_on_trigger",
        _each("cover", "safety_switch.**"),
    ),
    _row("Favourite positions", "favorites_enabled favorites.*.pos"),
    # Lights
    _row("Transition", "lights.*.transition", _each(_LIGHTS, "transition_duration")),
    _row("Night mode", "lights.*.night_mode.**", _each(_LIGHTS, "night_mode.**")),
    _row("Supply voltage", "dcpower"),
    _row(
        "Light options",
        "",
        _each(
            _LIGHTS,
            "min_brightness_on_toggle button_fade_rate button_presets.** range_map default.** "
            "op_mode",
        ),
    ),
    # Device
    _row("LED", "led_status_disable"),
    _row("Eco mode", "eco_mode_enabled", "sys.device.eco_mode"),
    _row("Discoverable", "discoverable", "sys.device.discoverable"),
    _row("Time server", "sntp.server", "sys.sntp.server"),
    _row("CoIoT", "coiot.enabled coiot.update_period coiot.peer coiot_execute_enable"),
    _row("Remote access", "allow_cross_origin", "sys.rpc_udp.**"),
    _row("Debugging", "debug_enable", "sys.debug.**"),
    _row("Wi-Fi roaming", "ap_roaming.enabled ap_roaming.threshold", "wifi.roam.**"),
    _row("Bluetooth", "", "ble.**"),
    _row("KNX", "", "knx.**"),
    _row("WebSocket", "", "ws.**"),
    _row(
        "MQTT",
        "mqtt.enable mqtt.server mqtt.user mqtt.id mqtt.reconnect_timeout_max "
        "mqtt.reconnect_timeout_min mqtt.clean_session mqtt.keep_alive mqtt.max_qos mqtt.retain "
        "mqtt.update_period",
        "mqtt.enable mqtt.server mqtt.user mqtt.client_id mqtt.topic_prefix mqtt.ssl_ca "
        "mqtt.rpc_ntf mqtt.status_ntf mqtt.use_client_cert mqtt.enable_rpc mqtt.enable_control",
    ),
    _row("Shelly cloud", "cloud.enabled", "cloud.enable"),
)

# Left behind on purpose: identity, hardware, firmware, live readings, passwords,
# the Wi-Fi network and the roller calibration.
NEVER: dict[int, tuple[str, ...]] = {
    1: tuple(
        """
        device.** hwinfo.** build_info.** fw fw_mode login.** pin_code wifi_ap.** wifi_sta.**
        wifi_sta1.** time unixtime cloud.connected sntp.enabled actions.** meters.** night_mode.**
        calibrated relays.*.ison relays.*.has_timer relays.*.overpower relays.*.is_valid
        relays.*.timer_started relays.*.timer_duration relays.*.timer_remaining relays.*.source
        rollers.*.state rollers.*.power rollers.*.is_valid rollers.*.safety_switch
        rollers.*.positioning rollers.*.current_pos rollers.*.last_direction rollers.*.stop_reason
        rollers.*.calibrating emeters.*.power emeters.*.total emeters.*.total_returned
        emeters.*.voltage emeters.*.is_valid emeters.*.pf lights.*.ison lights.*.has_timer
        lights.*.power lights.*.overpower lights.*.brightness lights.*.white lights.*.red
        lights.*.green lights.*.blue lights.*.gain lights.*.temp lights.*.effect lights.*.mode
        lights.*.out_on_url lights.*.out_off_url
        """.split()
    ),
    2: tuple(
        """
        sys.device.mac sys.device.fw_id sys.cfg_rev sys.ui_data.pin_locks.** wifi.ap.** wifi.sta.**
        wifi.sta1.** wifi.mode cloud.server
        """.split()
    )
    + tuple(f"{name}:*.id" for name in f"{_OUTPUTS} input script".split())
    + ("script:*.**",),
}

MODE_PATH = {1: "mode", 2: "sys.device.profile"}
OWN_ID_PATHS = {"mqtt.id", "mqtt.client_id", "mqtt.topic_prefix"}
LOCATION = {"timezone", "lat", "lng"}
# Gen1 ignores an empty name and answers 200 (checked on a 2.5).
GEN1_KEEPS_NAME = re.compile(r"name|(relays|rollers|lights|inputs|emeters)\.\d+\.name")
# Free-form storage of the device's own web page: a field is there once written.
FREE_FORM = "sys.ui_data."

STAGES = ("mode", "settings", "kvs", "scripts", "actions", "schedules", "address", "urls")
HIDDEN = "(hidden)"


def family(gen: int) -> int:
    """Gen2 and Gen3 speak the same dialect; Gen1 does not."""
    return 1 if gen < 2 else 2


@lru_cache(maxsize=None)
def _compiled(pattern: str) -> re.Pattern[str]:
    text = re.escape(pattern).replace(r"\*\*", ".+").replace(r"\*", r"\d+")
    return re.compile(text)


def _matches(patterns: Iterable[str], path: str) -> bool:
    return any(_compiled(pattern).fullmatch(path) for pattern in patterns)


@lru_cache(maxsize=None)
def row_for(gen: int, path: str) -> Row | None:
    fam = family(gen)
    return next((row for row in ROWS if _matches(row.gen1 if fam == 1 else row.gen2, path)), None)


def is_never(gen: int, path: str) -> bool:
    return _matches(NEVER[family(gen)], path)


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """Every single value of a config by its path. A list of plain values is one value."""
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list) and value and all(isinstance(item, dict) for item in value):
        items = enumerate(value)
    else:
        return {prefix: value}
    flat: dict[str, Any] = {}
    for key, item in items:
        flat.update(flatten(item, f"{prefix}.{key}" if prefix else str(key)))
    return flat


_GEN1_COMPONENTS = {"relays": "relay", "rollers": "roller", "lights": "light", "inputs": "input"}


def component_of(path: str) -> str:
    """The channel or part a path belongs to: `relays.1`, `switch:0`, `mqtt`."""
    parts = path.split(".")
    if len(parts) > 2 and parts[1].isdigit():
        return f"{parts[0]}.{parts[1]}"
    return parts[0]


def _step_label(gen: int, row: Row | None, path: str) -> str:
    """The row's label, with the device's own field name where the row has several."""
    patterns = (row.gen1 if gen < 2 else row.gen2) if row else ()
    if row and len({pattern.rsplit(".", 1)[-1] for pattern in patterns}) == 1 and "**" not in patterns[0]:
        return row.label
    return f"{row.label if row else path} ({path.rsplit('.', 1)[-1]})"


def component_label(component: str) -> str | None:
    name, _, idx = component.replace(":", ".").partition(".")
    if not idx.isdigit():
        return None
    kind = _GEN1_COMPONENTS.get(name) or gen2.COMPONENT_KINDS.get(name, name)
    if kind == "input":
        return f"Input {idx}"
    if kind == "favorites":
        return f"Position {int(idx) + 1}"
    return channel_label("energy meter" if kind == "emeters" else kind, int(idx))


# --- URLs ----------------------------------------------------------------------


def _host_span(url: str) -> tuple[int, int]:
    """Where the host of an absolute URL starts and ends; (0, 0) without one."""
    marker = url.find("://")
    if marker < 0:
        return 0, 0
    start = marker + 3
    end = min((at for at in (url.find(char, start) for char in "/?#") if at >= 0), default=len(url))
    start = max(start, url.rfind("@", start, end) + 1)
    colon = url.find(":", start, end)
    return start, colon if colon >= 0 else end


def host_of(url: str) -> str:
    start, end = _host_span(url)
    return url[start:end].lower()


def swap_host(url: str, old: str, new: str) -> str:
    """The same URL at another address; every other byte stays (SPEC §9.3 item 6)."""
    start, end = _host_span(url)
    return url[:start] + new + url[end:] if end and url[start:end].lower() == old.lower() else url


def redact_url(url: str) -> str:
    """Without a `user:password@`, which must reach no log, table or answer (§9.10)."""
    marker = url.find("://")
    start, _ = _host_span(url)
    return url[: marker + 3] + "***@" + url[start:] if start > marker + 3 else url


# --- steps ---------------------------------------------------------------------


@dataclass
class Step:
    """One difference between a device and what it should be, and how to write it."""

    key: str
    stage: str
    label: str
    channel: str | None = None
    before: Any = None
    after: Any = None
    secret: bool = False
    # What the writer needs; may hold a password, so it is never shown.
    op: dict[str, Any] = field(default_factory=dict, repr=False)
    # pending | verified | sent | failed | not_written | unknown
    result: str = "pending"
    detail: str | None = None

    def public(self) -> ConfigChange:
        return ConfigChange(
            key=self.key,
            label=self.label,
            channel_label=self.channel,
            before=None if self.secret else self.before,
            after=None if self.secret else self.after,
            secret=self.secret,
            result=self.result,
            detail=self.detail,
        )


def skipped(key: str, label: str, reason: str, channel: str | None = None) -> ConfigSkipped:
    return ConfigSkipped(key=key, label=label, channel_label=channel, reason=reason)


@dataclass
class Wanted:
    """The state a device should have. Parts that are None are left as they are."""

    gen: int
    mode: str | None = None
    fields: dict[str, Any] = field(default_factory=dict, repr=False)
    actions: list[dict[str, Any]] = field(default_factory=list, repr=False)
    schedules: list[dict[str, Any]] | None = field(default=None, repr=False)
    scripts: list[dict[str, Any]] | None = field(default=None, repr=False)
    kvs: dict[str, Any] | None = field(default=None, repr=False)
    mqtt_pass: str | None = field(default=None, repr=False)
    # True when a device gets its own old settings back.
    same_device: bool = False
    # Differences the user chose to live with, by step key.
    accepted: frozenset[str] = frozenset()
    not_copied: list[ConfigSkipped] = field(default_factory=list)
    todo: list[str] = field(default_factory=list)

    def redact(self, text: str) -> str:
        """A device may quote what it was sent; never pass a secret on."""
        secrets = [self.mqtt_pass, *(self.kvs or {}).values()]
        for secret in secrets:
            if isinstance(secret, str) and len(secret) > 3:
                text = text.replace(secret, HIDDEN)
        return text


def config_of(gen: int, snapshot: dict[str, Any]) -> dict[str, Any]:
    return snapshot.get("settings" if gen < 2 else "config") or {}


_HOOK_FIELDS = ("cid", "event", "enable", "name", "ssl_ca", "urls", "condition", "repeat_period")


def actions_of(gen: int, snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Every action in one shape: `event` is a Gen1 key or a Gen2/3 event name."""
    found: list[dict[str, Any]] = []
    if gen < 2:
        for key, entries in sorted((snapshot.get("actions") or {}).items()):
            for position, entry in enumerate(entries if isinstance(entries, list) else []):
                urls = [str(url) for url in entry.get("urls") or [] if str(url).strip()]
                idx = entry.get("index", position)
                enabled = bool(entry.get("enabled")) and bool(urls)
                found.append({"event": key, "cid": idx, "enable": enabled, "urls": urls})
        return found
    for hook in (snapshot.get("webhooks") or {}).get("hooks") or []:
        item = {name: hook[name] for name in _HOOK_FIELDS if name in hook}
        found.append({**item, "id": hook.get("id"), "urls": list(hook.get("urls") or [])})
    return found


def action_label(gen: int, action: dict[str, Any]) -> str:
    cid = action.get("cid") or 0
    if gen < 2:
        kind, event = event_for_key(action["event"])
        label = slot_label(kind, cid, event)
    else:
        label = slot_label(*gen2.event_for(action["event"], cid))
    return f"{label} ({action['name']})" if action.get("name") else label


def action_text(action: dict[str, Any] | None) -> str | None:
    """An action as one line for the preview."""
    if action is None or not action["urls"]:
        return None
    text = ", ".join(redact_url(url) for url in action["urls"])
    return text if action["enable"] else f"{text} (disabled)"


def _own_id(value: Any, mac: str) -> bool:
    """An id made from the device's MAC: Gen1 uses only its last six digits."""
    return bool(mac) and isinstance(value, str) and mac[-6:].lower() in value.lower()


def wanted_from(
    gen: int,
    snapshot: dict[str, Any],
    *,
    mac: str = "",
    swap: tuple[str, str] | None = None,
    mqtt_pass: str | None = None,
    same_device: bool = False,
    accepted: Iterable[str] = (),
) -> Wanted:
    """What a snapshot asks of the device that takes it over.

    `mac` is the MAC of the device it was taken from; `swap` moves the actions
    that call the device itself to its new address.
    """
    config = config_of(gen, snapshot)
    wanted = Wanted(
        gen=gen,
        mqtt_pass=mqtt_pass or None,
        same_device=same_device,
        accepted=frozenset(accepted),
    )
    flat = flatten(config)
    for path, value in flat.items():
        row = row_for(gen, path)
        if row is None:
            if value not in (None, "") and not is_never(gen, path):
                component = component_of(path)
                name = path[len(component) + 1 :] or path
                wanted.not_copied.append(
                    skipped(f"set:{path}", name, "this app does not know the setting",
                            component_label(component))
                )
        elif path == MODE_PATH[family(gen)]:
            wanted.mode = value or None
        elif path in OWN_ID_PATHS and not same_device and _own_id(value, mac):
            continue
        else:
            wanted.fields[path] = value

    if gen < 2 and flat.get("tz_dst_auto"):
        # Worked out by the device from its time zone, so not a setting.
        wanted.fields.pop("tz_dst", None)
        wanted.fields.pop("tz_utc_offset", None)

    if gen < 2 and not wanted.fields.get("timezone"):
        # It was still looking its location up: there is nothing to copy.
        for path in LOCATION:
            wanted.fields.pop(path, None)

    wanted.actions = actions_of(gen, snapshot)
    if swap:
        for action in wanted.actions:
            action["urls"] = [swap_host(url, *swap) for url in action["urls"]]
    if gen >= 2:
        wanted.schedules = snapshot.get("schedules")
        wanted.scripts = snapshot.get("scripts")
        wanted.kvs = snapshot.get("kvs")
        for part, label in (("schedules", "Schedules"), ("scripts", "Scripts"), ("kvs", "Stored values")):
            if part in (snapshot.get("unread") or []):
                wanted.not_copied.append(skipped(part, label, "the old device never gave them"))

    if not same_device:
        wanted.todo = _todo(gen, config, wanted)
    return wanted


def _todo(gen: int, config: dict[str, Any], wanted: Wanted) -> list[str]:
    """What only the user can do on the new device."""
    todo = []
    if _pins(gen, config):
        todo.append("Set the PIN code again; it is not copied.")
    if wanted.fields.get("mqtt.user") and not wanted.mqtt_pass:
        todo.append("Enter the MQTT password on the new device; the old one never reports it.")
    if wanted.mode in ("roller", "cover"):
        todo.append("Calibrate the roller; the travel limits belong to the motor connection.")
    if gen >= 2 and read_path(config, "sys.device.addon_type") not in (MISSING, None):
        todo.append("Set up the add-on again; it is not copied.")
    return todo


def _access_point(gen: int, snapshot: dict[str, Any]) -> Any:
    return read_path(config_of(gen, snapshot), "wifi_ap.enabled" if gen < 2 else "wifi.ap.enable")


def access_point_todo(old_gen: int, old: dict[str, Any], new_gen: int, new: dict[str, Any]) -> list[str]:
    """The device's own Wi-Fi network is not copied, but a new device has it on, without a password."""
    if _access_point(old_gen, old) is False and _access_point(new_gen, new) is True:
        return ["Switch off the new device's own Wi-Fi network (access point); the old device had it off."]
    return []


def _pins(gen: int, config: dict[str, Any]) -> list[Any]:
    if gen < 2:
        return [config["pin_code"]] if config.get("pin_code") else []
    return [
        value for path, value in flatten(config).items()
        if path.startswith("sys.ui_data.pin_locks.") and path.endswith(".value") and value
    ]


def restore_todo(gen: int, snapshot: dict[str, Any], live: dict[str, Any], wanted: Wanted) -> list[str]:
    """What a restored device had and only the user can give back, such as after a factory reset."""
    old, now, todo = config_of(gen, snapshot), config_of(gen, live), []
    if set(_pins(gen, old)) - set(_pins(gen, now)):
        todo.append("Set the PIN code again; it is not restored.")
    user = wanted.fields.get("mqtt.user")
    if user and not wanted.mqtt_pass and not same(read_path(now, "mqtt.user"), user):
        todo.append("Enter the MQTT password on the device; it never reports it.")
    mode = MODE_PATH[family(gen)]
    uncalibrated = read_path(old, "rollers.0.positioning") is True and read_path(now, "rollers.0.positioning") is False
    if wanted.mode in ("roller", "cover") and (uncalibrated or read_path(now, mode) != wanted.mode):
        todo.append("Calibrate the roller again.")
    addon = read_path(old, "sys.device.addon_type")
    if gen >= 2 and addon not in (MISSING, None) and read_path(now, "sys.device.addon_type") != addon:
        todo.append("Set up the add-on again; it is not restored.")
    if access_point_todo(gen, snapshot, gen, live):
        todo.append("Switch off the device's own Wi-Fi network (access point); it was off.")
    address = address_of(gen, snapshot)
    if address and address != address_of(gen, live):
        todo.append(f"Give it its fixed address {address['ip']} again, if you want it back.")
    return todo


def _dormant(component: str, wanted: Wanted) -> bool:
    """A 2.5 reports its relays in roller mode and its rollers in relay mode."""
    return wanted.gen < 2 and (
        (component.startswith("rollers.") and wanted.mode != "roller")
        or (component.startswith("relays.") and wanted.mode == "roller")
        or component.startswith("favorites.")
    )


_COUNTED = re.compile(r"(switch|cover|light|rgbw|rgb|input):\d+")


def build_steps(
    wanted: Wanted, live: dict[str, Any], expected: set[str] | None = None
) -> tuple[list[Step], list[ConfigSkipped]]:
    """(what has to be written, what cannot be) to turn `live` into `wanted`.

    `expected` names the components the device will have once its mode is
    changed, for a preview made before that; an empty set means "not known".
    """
    steps: list[Step] = []
    left: list[ConfigSkipped] = list(wanted.not_copied)
    gen, config = wanted.gen, config_of(wanted.gen, live)
    flat = flatten(config)
    present = {component_of(path) for path in flat}
    changing = expected is not None
    missing: set[str] = set()

    def lacks(component: str) -> bool:
        if changing and not expected:
            return False
        if changing and _COUNTED.fullmatch(component):
            return component not in expected
        return component not in present

    def lack(component: str) -> None:
        if component not in missing and not _dormant(component, wanted):
            label = component_label(component) or component
            left.append(skipped(f"part:{component}", label, "the new device does not have it"))
        missing.add(component)

    # --- mode
    mode_path = MODE_PATH[family(gen)]
    now = read_path(config, mode_path)
    if wanted.mode and wanted.mode != now:
        if now is MISSING or now is None:
            if wanted.mode not in ("relay", "switch"):
                left.append(skipped("mode", "Mode", f"the new device has no {wanted.mode} mode"))
        else:
            steps.append(Step("mode", "mode", "Mode", before=now, after=wanted.mode))

    # --- settings
    detecting = gen < 2 and flat.get("tzautodetect") is True
    detected = gen < 2 and wanted.fields.get("tzautodetect") is True
    for path, value in wanted.fields.items():
        component = component_of(path)
        row = row_for(gen, path)
        label, channel = row.label if row else path, component_label(component)
        if component != path and "." in path and lacks(component):
            lack(component)
            continue
        before = flat.get(path, MISSING)
        if path == "tzautodetect":
            # On a new device the values are set by hand: the lookup may not answer.
            if value and not detecting and wanted.same_device:
                steps.append(Step(f"set:{path}", "settings", label, before=False, after=True,
                                  op={"path": path, "value": True}))
            continue  # writing a location switches the detection off by itself
        if path in LOCATION and detected and (detecting or wanted.same_device):
            continue
        if before is MISSING and not path.startswith(FREE_FORM):
            if not (changing and component not in present):
                if value not in (None, ""):
                    left.append(skipped(f"set:{path}", label, "the new device does not have this setting", channel))
                continue
        if before is not MISSING and same(before, value):
            continue
        if before is MISSING and value is None:
            continue
        if gen < 2 and value in (None, "") and GEN1_KEEPS_NAME.fullmatch(path):
            left.append(skipped(f"set:{path}", label, "a Gen1 device cannot be given an empty name", channel))
            continue
        if ".safety_" in path and gen < 2 and wanted.fields.get(f"{component}.input_mode") != "onebutton":
            left.append(skipped(f"set:{path}", label, "only used with a single button", channel))
            continue
        steps.append(
            Step(f"set:{path}", "settings", _step_label(gen, row, path), channel,
                 None if before is MISSING else before, value, op={"path": path, "value": value})
        )
    if wanted.mqtt_pass and not wanted.fields.get("mqtt.user"):
        # Firmware refuses a password without a user.
        left.append(skipped(f"set:{SECRET_PATH}", "MQTT password", "the old device has no MQTT user"))
    elif wanted.mqtt_pass:
        steps.append(Step(f"set:{SECRET_PATH}", "settings", "MQTT password", secret=True,
                          op={"path": SECRET_PATH, "value": wanted.mqtt_pass}))

    # --- the rest, in the order of SPEC §9.3 item 7
    if wanted.kvs is not None:
        steps += _kvs_steps(wanted.kvs, live, left)
    if wanted.scripts is not None:
        steps += _script_steps(wanted.scripts, live, left)
    current = [] if changing and gen >= 2 else actions_of(gen, live)
    steps += _action_steps(wanted, live, current, left, lacks, lack)
    if wanted.schedules is not None:
        steps += _schedule_steps(wanted, live, changing, left, lacks, lack)

    for step in [step for step in steps if step.key in wanted.accepted and step.stage != "mode"]:
        steps.remove(step)
        left.append(skipped(step.key, step.label, "left out by you", step.channel))
    return steps, left


def _kvs_steps(values: dict[str, Any], live: dict[str, Any], left: list[ConfigSkipped]) -> list[Step]:
    if "kvs" not in live:
        if values:
            left.append(skipped("kvs", "Stored values", "the new device could not give or does not have them"))
        return []
    current = live["kvs"] or {}
    steps = []
    for key in sorted({*values, *current}):
        if key in values and key in current and values[key] == current[key]:
            continue
        # A stored value may be a password: only its name is shown.
        steps.append(
            Step(f"kvs:{key}", "kvs", f"Stored value {key!r}",
                 before="stored" if key in current else None,
                 after="copied" if key in values else None,
                 op={"key": key, **({"value": values[key]} if key in values else {})})
        )
    return steps


def _script_text(script: dict[str, Any] | None) -> str | None:
    """A script without its code, which may hold a password."""
    if script is None:
        return None
    size = len(str(script.get("code") or "").encode())
    return f"{size} bytes, {'starts with the device' if script.get('enable') else 'started by hand'}"


def _runs(script: dict[str, Any]) -> bool:
    return bool(script.get("enable") or script.get("running"))


def _script_steps(
    scripts: list[dict[str, Any]], live: dict[str, Any], left: list[ConfigSkipped]
) -> list[Step]:
    if "scripts" not in live:
        if scripts:
            left.append(skipped("scripts", "Scripts", "the new device could not give or does not have them"))
        return []
    current = {script.get("name"): script for script in live["scripts"] or []}
    steps = []
    for script in scripts:
        name = script.get("name")
        there = current.pop(name, None)
        if there and all(there.get(key) == script.get(key) for key in ("code", "enable")):
            continue
        steps.append(
            Step(f"script:{name}", "scripts", f"Script {name!r}",
                 before=_script_text(there), after=_script_text(script),
                 op={"id": there["id"] if there else None, "name": name, "code": script.get("code") or "",
                     "enable": bool(script.get("enable")), "run": _runs(script)})
        )
    for name, there in current.items():
        steps.append(Step(f"script:{name}", "scripts", f"Script {name!r}",
                          before=_script_text(there), op={"id": there["id"], "name": name, "delete": True}))
    return steps


def _same_action(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Equal in every field both firmwares know."""
    return all(
        left[key] == right[key] or not (left[key] or right[key])
        for key in _HOOK_FIELDS
        if key in left and key in right
    )


def _action_steps(
    wanted: Wanted, live: dict[str, Any], current: list[dict[str, Any]], left: list[ConfigSkipped],
    lacks: Any, lack: Any,
) -> list[Step]:
    gen, steps = wanted.gen, []
    events = gen2.supported_events(live.get("supported") or {}) if gen >= 2 else set()
    counts: dict[tuple[str, int], int] = {}
    waiting = list(current)
    for action in wanted.actions:
        slot = (action["event"], action.get("cid") or 0)
        nth = counts[slot] = counts.get(slot, -1) + 1
        key = f"action:{slot[0]}:{slot[1]}:{nth}"
        label = action_label(gen, action)
        candidates = [item for item in waiting if (item["event"], item.get("cid") or 0) == slot]
        there = next((item for item in candidates if _same_action(item, action)), None) or next(
            (item for item in candidates if item.get("name") == action.get("name")), None
        ) or (candidates[0] if candidates else None)
        if there is not None:
            waiting.remove(there)
        reason = None
        if gen < 2:
            if there is None:
                reason = "the new device has no such action"
        else:
            component = f"{slot[0].split('.', 1)[0]}:{slot[1]}"
            if _COUNTED.fullmatch(component) and lacks(component):
                lack(component)
                reason = f"the new device has no {component_label(component)}"
            elif events and slot[0] not in events and _COUNTED.fullmatch(component) and there is None:
                # A mode change brings its own events, which this list cannot know yet.
                known = {event.split(".", 1)[0] for event in events}
                if slot[0].split(".", 1)[0] in known:
                    reason = "the new device does not support this event"
        if reason:
            if action["urls"]:
                left.append(skipped(key, f"Action {label}: {action_text(action)}", reason))
            continue
        if there is not None and _same_action(there, action):
            continue
        steps.append(
            Step(key, "actions", f"Action {label}", before=action_text(there), after=action_text(action),
                 op={"action": action, "id": there.get("id") if there else None, "exists": there is not None})
        )
    for nth, there in enumerate(waiting if gen >= 2 else []):
        steps.append(
            Step(f"action-:{there['event']}:{there.get('cid')}:{nth}", "actions",
                 f"Action {action_label(gen, there)}", before=action_text(there) or "no URL",
                 op={"action": there, "id": there.get("id"), "exists": True, "delete": True})
        )
    return steps


def schedule_job(job: dict[str, Any]) -> dict[str, Any]:
    """A schedule without its id and without who made it."""
    calls = [
        {key: value for key, value in call.items() if key != "origin"} for call in job.get("calls") or []
    ]
    return {"enable": bool(job.get("enable")), "timespec": job.get("timespec"), "calls": calls}


def _schedule_text(job: dict[str, Any]) -> str:
    """The time and the methods; parameters may hold a URL with a password."""
    methods = ", ".join(str(call.get("method")) for call in job["calls"])
    return f"{methods} at {job['timespec']}" + ("" if job["enable"] else " (disabled)")


def _schedule_steps(
    wanted: Wanted, live: dict[str, Any], changing: bool, left: list[ConfigSkipped], lacks: Any, lack: Any
) -> list[Step]:
    if "schedules" not in live:
        if wanted.schedules:
            left.append(skipped("schedules", "Schedules", "the new device could not give or does not have them"))
        return []
    current = [] if changing else [(job.get("id"), schedule_job(job)) for job in live["schedules"] or []]
    # A script may get another id on the new device; calls follow it by name.
    old_names = {script.get("id"): script.get("name") for script in wanted.scripts or []}
    new_ids = {script.get("name"): script.get("id") for script in live.get("scripts") or []}
    steps = []
    for nth, source in enumerate(wanted.schedules or []):
        job, text = schedule_job(source), _schedule_text(schedule_job(source))
        reason = None
        for call in job["calls"]:
            component, params = str(call.get("method")).split(".")[0].lower(), call.get("params")
            idx = params.get("id") if isinstance(params, dict) else None
            if component == "script" and idx in old_names:
                call["params"] = {**params, "id": new_ids.get(old_names[idx], idx)}
            elif _COUNTED.fullmatch(f"{component}:{idx}") and lacks(f"{component}:{idx}"):
                lack(f"{component}:{idx}")
                reason = f"the new device has no {component_label(f'{component}:{idx}')}"
        if reason:
            left.append(skipped(f"schedule:{nth}", f"Schedule {text}", reason))
            continue
        there = next((item for item in current if item[1] == job), None)
        if there is not None:
            current.remove(there)
            continue
        steps.append(Step(f"schedule:{nth}", "schedules", "Schedule", after=text, op={"job": job}))
    for idx, job in current:
        steps.append(Step(f"schedule-:{idx}", "schedules", "Schedule", before=_schedule_text(job), op={"id": idx}))
    return steps


# --- the address ---------------------------------------------------------------


def address_of(gen: int, snapshot: dict[str, Any]) -> dict[str, str | None] | None:
    """The static address a snapshot holds, or None when the router gave it."""
    config = config_of(gen, snapshot)
    if gen < 2:
        sta = config.get("wifi_sta") or {}
        if sta.get("ipv4_method") != "static" or not sta.get("ip"):
            return None
        return {"ip": sta["ip"], "netmask": sta.get("mask"), "gw": sta.get("gw"), "nameserver": sta.get("dns")}
    sta = (config.get("wifi") or {}).get("sta") or {}
    if sta.get("ipv4mode") != "static" or not sta.get("ip"):
        return None
    return {key: sta.get(key) for key in ("ip", "netmask", "gw", "nameserver")}


def mentions(snapshot: dict[str, Any], address: str) -> list[str]:
    """Schedules, scripts and stored values that contain an address."""
    pattern = re.compile(rf"(?<![\d.]){re.escape(address)}(?!\d|\.\d)")
    found = [
        f"schedule at {job.get('timespec')}"
        for job in snapshot.get("schedules") or []
        if pattern.search(str(job.get("calls")))
    ]
    found += [
        f"script {script.get('name')!r}"
        for script in snapshot.get("scripts") or []
        if pattern.search(str(script.get("code")))
    ]
    found += [f"stored value {key!r}" for key, value in (snapshot.get("kvs") or {}).items()
              if pattern.search(str(value))]
    return found
