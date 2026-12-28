"""A Gen1 configuration in the words of a Gen2/3 device (SPEC §9.3 item 4).

`translate()` turns a Gen1 snapshot into the `Wanted` state of a Gen2/3 device;
from there on a replacement is the same as between devices of one family. What
has no counterpart is listed, never dropped without a word and never guessed.

Pure logic: nothing here talks to a device. The constraints were checked on a
Gen1 2.5 (fw 1.14) and a Gen3 2PM (fw 1.4.99), see `docs/PHASE4-HARDWARE.md`.
"""

from __future__ import annotations

import re
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlsplit

from . import transfer
from .catalogue import encode
from .generator import UnsupportedCommand, build_url
from .models import ConfigSkipped
from .resolver import match_command
from .transfer import (
    Wanted,
    action_label,
    action_text,
    component_label,
    component_of,
    host_of,
    redact_url,
    row_for,
    skipped,
    swap_host,
)

# --- actions -------------------------------------------------------------------

SWITCH, BUTTON = "switch", "button"

# Gen1 key → (Gen2/3 event, the input type that produces it). One Gen2/3 input is
# either a switch or a button; a Gen1 input can be both.
INPUT_EVENTS: dict[str, tuple[str, str]] = {
    "btn_on_url": ("input.toggle_on", SWITCH),
    "btn_off_url": ("input.toggle_off", SWITCH),
    "shortpush_url": ("input.button_push", BUTTON),
    "longpush_url": ("input.button_longpush", BUTTON),
    "double_shortpush_url": ("input.button_doublepush", BUTTON),
    "triple_shortpush_url": ("input.button_triplepush", BUTTON),
}
# Gen1 key → the event of the output's own component.
OUTPUT_EVENTS = {"out_on_url": "on", "out_off_url": "off"}
ROLLER_EVENTS = {
    "roller_open_url": "cover.open",
    "roller_close_url": "cover.closed",
    "roller_stop_url": "cover.stopped",
}

# Gen1 `btn_type` → (`in_mode` of the output, type of the input). A detached input
# has no say in its type: its actions decide.
BUTTON_TYPES: dict[str, tuple[str, str | None]] = {
    "momentary": ("momentary", BUTTON),
    "toggle": ("follow", SWITCH),
    "edge": ("flip", SWITCH),
    "detached": ("detached", None),
}

MAX_HOOKS = MAX_SCHEDULES = 20  # what one Gen2/3 device holds
MAX_URL = 300

# --- settings ------------------------------------------------------------------

# One plain field on both sides.
PLAIN = {
    "name": "sys.device.name",
    "timezone": "sys.location.tz",
    "lat": "sys.location.lat",
    "lng": "sys.location.lon",
    "eco_mode_enabled": "sys.device.eco_mode",
    "discoverable": "sys.device.discoverable",
    "sntp.server": "sys.sntp.server",
    "cloud.enabled": "cloud.enable",
    "mqtt.enable": "mqtt.enable",
    "mqtt.server": "mqtt.server",
    "mqtt.user": "mqtt.user",
}
ROLLER_PLAIN = {
    "name": "name",
    "maxtime_open": "maxtime_open",
    "maxtime_close": "maxtime_close",
    "swap": "invert_directions",
    "swap_inputs": "swap_inputs",
}
RELAY_STATES = {"off": "off", "on": "on", "last": "restore_last", "switch": "match_input"}
ROLLER_STATES = {"stop": "stopped", "open": "open", "close": "closed"}
ROLLER_INPUTS = {"openclose": "dual", "onebutton": "single"}

# Nothing is lost with these: read elsewhere, worked out by the device, or Gen1 only.
QUIET = re.compile(
    r"tz_.*|coiot\.(enabled|update_period)|coiot_execute_enable|rollers\.\d+\.maxtime|"
    r"(relays|rollers|lights)\.\d+\.schedule(_rules)?"
)
# Fields that mean nothing while another one is off.
GATES = {"ap_roaming.": "ap_roaming.enabled", "mqtt.": "mqtt.enable", "favorites.": "favorites_enabled"}
DEFAULTS = {"longpush_time": 800, "appliance_type": "General", "factory_reset_from_switch": True}

NO_COUNTERPART = "Gen2/3 has no such setting"
_CHANNEL = re.compile(r"(relays|rollers|lights|inputs)\.(\d+)\.(\w+)")


def _matters(path: str, value: Any, flat: dict[str, Any]) -> bool:
    """Is it worth telling the user that this field is left behind?"""
    last = path.rsplit(".", 1)[-1]
    if value in (None, "", [], 0) or QUIET.fullmatch(path) or DEFAULTS.get(last) == value:
        return False
    if any(path.startswith(prefix) and not flat.get(gate) for prefix, gate in GATES.items()):
        return False
    component = component_of(path)
    if ".night_mode." in path:
        return bool(flat.get(f"{path.rsplit('.', 1)[0]}.enabled"))
    if last.startswith("obstacle_"):
        return flat.get(f"{component}.obstacle_mode") != "disabled"
    if last.startswith("safety_"):
        return flat.get(f"{component}.input_mode") == "onebutton"
    return True


# --- the kind of device ----------------------------------------------------------


def shape_of(settings: dict[str, Any]) -> tuple[str, str]:
    """(the Gen1 group its outputs are in now, the Gen2/3 component that matches it)."""
    mode = settings.get("mode")
    if mode == "roller" and settings.get("rollers"):
        return "rollers", "cover"
    if settings.get("lights"):
        return "lights", "rgbw" if mode == "color" else "light"
    if settings.get("relays"):
        return "relays", "switch"
    return "", ""


def wanted_mode(settings: dict[str, Any], config: dict[str, Any]) -> str | None:
    """The profile a Gen2/3 device needs to do this one's work; None when it has none to choose."""
    component = shape_of(settings)[1]
    profile = ((config.get("sys") or {}).get("device") or {}).get("profile")
    if not component or (not profile and (component == "switch" or f"{component}:0" in config)):
        return None
    return component


# --- URLs ------------------------------------------------------------------------

# Channel kind → Gen2/3 component, for the kinds `match_command()` can name.
_COMPONENTS = {"relay": "switch", "cover": "cover", "roller": "cover", "light": "light", "white": "light",
               "rgbw": "rgbw", "rgb": "rgb"}
_KINDS = {"switch": "relay", "cover": "cover", "light": "light", "rgbw": "rgbw", "rgb": "rgb"}
# What `match_command()` reads per path. Anything else in the query changes the
# meaning (`offset`, `red`), so it must not get lost.
_KNOWN_KEYS = {
    "relay": {"turn", "timer"},
    "roller": {"go", "duration", "roller_pos"},
    "light": {"turn", "timer", "brightness", "gain", "dim", "step"},
}
_KNOWN_KEYS["white"] = _KNOWN_KEYS["color"] = _KNOWN_KEYS["light"]
# Gen1 paths that Gen2/3 devices still answer.
LEGACY = ("relay", "roller", "light")


def components_of(channels: Iterable[tuple[str, int]]) -> set[str]:
    """`switch:0` and the like, from the (kind, index) of the channels the app knows."""
    return {f"{_COMPONENTS[kind]}:{idx}" for kind, idx in channels if kind in _COMPONENTS}


def _parts(url: str) -> tuple[str, dict[str, str]]:
    split = urlsplit(url.strip())
    return split.path, {key.lower(): value for key, value in parse_qsl(split.query, keep_blank_values=True)}


def rebuild_url(url: str, host: str, components: set[str]) -> tuple[str | None, str | None]:
    """(the same command for the Gen2/3 device at `host`, None), or (None, why not)."""
    try:
        port, (path, query) = urlsplit(url).port, _parts(url)
    except ValueError:
        return None, "the app cannot read it"
    if redact_url(url) != url:
        return None, "it holds a user and password, which work differently on Gen2/3"
    match = match_command(path, query)
    if match is None or port not in (None, 80):
        return None, "the app cannot tell what it does"
    head = path.strip("/").split("/")[0].lower()
    extra = sorted(set(query) - _KNOWN_KEYS.get(head, set(query)))
    if extra:
        return None, f"Gen2/3 has nothing for {', '.join(extra)}"
    wanted = [f"{_COMPONENTS[kind]}:{match.channel_idx}" for kind in match.channel_kinds]
    component = next((name for name in wanted if name in components), None)
    if component is None:
        return None, f"the new device has no {component_label(wanted[0])}"
    params = dict(match.params)
    if "gain" in params:
        params["brightness"] = params.pop("gain")
    params.pop("step", None)  # percent on Gen1; Gen2/3 dims at its own speed
    if not params.get("timer"):
        params.pop("timer", None)
    try:
        built = build_url(host, 2, _KINDS[component.split(":")[0]], match.channel_idx, match.command, params)
        return built.url, None
    except UnsupportedCommand:
        if head == "relay":
            # A toggle with a timer: no RPC does it, the old path still does.
            return swap_host(url, host_of(url), host), None
        return None, f"Gen2/3 cannot do “{match.command}” with {', '.join(sorted(params)) or 'these values'}"


def still_answers(url: str, host: str, components: set[str]) -> bool:
    """Will a Gen2/3 device do the same when it is called with this Gen1 URL, unchanged?"""
    path, _ = _parts(url)
    head = path.strip("/").split("/")[0].lower()
    return head in (*LEGACY, "rpc") and rebuild_url(url, host, components)[0] is not None


# --- weekly rules ------------------------------------------------------------------

# Gen1 counts from Monday (read from the code of its own web page), cron from Sunday.
_DAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
_CRON_ORDER = ("SUN", *_DAYS[:-1])
_RULE = re.compile(r"(\d\d)(\d\d)(asr|bsr|ass|bss)?-([0-6]+)-(.+)")
_SUN = {"asr": ("sunrise", "+"), "bsr": ("sunrise", "-"), "ass": ("sunset", "+"), "bss": ("sunset", "-")}


def _call(component: str, idx: int, command: str) -> dict[str, Any] | None:
    if component == "cover":
        if command in ("open", "close", "stop"):
            return {"method": f"Cover.{command.title()}", "params": {"id": idx}}
        position = command.rstrip("%")
        if position.isdigit() and int(position) <= 100:
            return {"method": "Cover.GoToPosition", "params": {"id": idx, "pos": int(position)}}
    elif command in ("on", "off"):
        method = {"switch": "Switch", "light": "Light", "rgbw": "RGBW"}[component]
        return {"method": f"{method}.Set", "params": {"id": idx, "on": command == "on"}}
    return None


def schedule_from(rule: str, component: str, idx: int, enabled: bool) -> dict[str, Any] | None:
    """A Gen1 weekly rule, such as `0030bss-01234-on`, as a `Schedule.Create` job."""
    found = _RULE.fullmatch(rule.strip())
    call = _call(component, idx, found[5].lower()) if found else None
    if found is None or call is None:
        return None
    hours, minutes = int(found[1]), int(found[2])
    chosen = {_DAYS[int(day)] for day in found[4]}
    days = ",".join(day for day in _CRON_ORDER if day in chosen)
    if found[3]:
        event, sign = _SUN[found[3]]
        offset = f"{sign}{hours}h{minutes}m" if hours or minutes else ""
        timespec = f"@{event}{offset} * * {days}"
    else:
        timespec = f"0 {minutes} {hours} * * {days}"
    return {"enable": enabled, "timespec": timespec, "calls": [call]}


# --- the whole ---------------------------------------------------------------------


def _note(path: str, label: str, reason: str, channel: str | None = None) -> ConfigSkipped:
    # Not `set:…`: that is the key of a change, and a listed key is not written.
    return skipped(f"gen1:{path}", label, reason, channel)


class _Translation:
    def __init__(
        self, source: Wanted, settings: dict[str, Any], config: dict[str, Any], components: set[str],
        host: str, own_hosts: set[str],
    ) -> None:
        self.source, self.config, self.components = source, config, components
        self.host, self.own_hosts = host, own_hosts
        self.flat = transfer.flatten(settings)
        self.group, self.component = shape_of(settings)
        self.wanted = Wanted(
            gen=2, mode=wanted_mode(settings, config), mqtt_pass=source.mqtt_pass, accepted=source.accepted,
            not_copied=list(source.not_copied), todo=list(source.todo),
        )
        self.fields, self.left = self.wanted.fields, self.wanted.not_copied
        # What Gen2/3 cannot take, by the row it is shown as.
        self.lost: dict[tuple[str | None, str], list[str]] = {}
        self.input_types: dict[int, str | None] = {}

    def run(self) -> Wanted:
        self._inputs()
        for path, value in self.source.fields.items():
            channel = _CHANNEL.fullmatch(path)
            if channel and channel[1] not in (self.group, "inputs"):
                continue  # a 2.5 reports its relays in roller mode, and the other way round
            if channel and self._channel(channel[1], int(channel[2]), channel[3], value):
                continue
            if path in PLAIN:
                self.fields[PLAIN[path]] = None if value == "" else value
            elif path == "max_power":
                self._device_limit(value)
            elif path == "tzautodetect":
                if value:
                    self.left.append(_note(path, "Detect time zone and location",
                                           "Gen2/3 does not look them up; the values found last are set by hand"))
            elif not (channel and self._button_field(channel[3])):
                self._lose(path, value)
        if self.flat.get("factory_reset_from_switch") is False:
            for name in sorted(self.components):
                if name.startswith("input:"):
                    self.fields[f"{name}.factory_reset"] = False
        for (channel_label, label), items in self.lost.items():
            self.left.append(_note(f"{channel_label}:{label}", f"{label} ({', '.join(items)})",
                                   NO_COUNTERPART, channel_label))
        self._actions()
        self._schedules()
        return self.wanted

    def _lose(self, path: str, value: Any) -> None:
        if _matters(path, value, self.flat):
            row = row_for(1, path)
            key = (component_label(component_of(path)), row.label if row else path)
            self.lost.setdefault(key, []).append(f"{path.rsplit('.', 1)[-1]} {value}")

    # --- inputs

    @staticmethod
    def _button_field(name: str) -> bool:
        return name in ("btn_type", "button_type", "btn_reverse", "input_mode")

    def _urls_of(self, idx: int, kind: str, enabled_only: bool) -> int:
        return sum(
            1 for action in self.source.actions
            if action["cid"] == idx and action["urls"] and (action["enable"] or not enabled_only)
            and INPUT_EVENTS.get(action["event"], ("", ""))[1] == kind
        )

    def _type_by_actions(self, idx: int) -> str | None:
        for enabled_only in (True, False):
            buttons, switches = (self._urls_of(idx, kind, enabled_only) for kind in (BUTTON, SWITCH))
            if buttons or switches:
                return BUTTON if buttons >= switches else SWITCH
        return None

    def _type_now(self, idx: int) -> str:
        """The type an input keeps when nothing here sets it; a new profile sets it back."""
        profile = ((self.config.get("sys") or {}).get("device") or {}).get("profile")
        if self.wanted.mode and self.wanted.mode != profile:
            return SWITCH
        return (self.config.get(f"input:{idx}") or {}).get("type") or SWITCH

    def _inputs(self) -> None:
        """Decide each input's type, and with it which of its actions can be copied."""
        for path, native in self.source.fields.items():
            channel = _CHANNEL.fullmatch(path)
            if not channel or channel[1] not in (self.group, "inputs") or not self._button_field(channel[3]):
                continue
            group, idx, name = channel[1], int(channel[2]), channel[3]
            ours = (0, 1) if group == "rollers" else (idx,)
            if name == "btn_reverse":
                for each in ours:
                    self.fields[f"input:{each}.invert"] = bool(native)
            elif name in ("btn_type", "button_type"):
                known = BUTTON_TYPES.get(native)
                if known is None or (group == "lights" and native != "detached"):
                    if native:
                        self.left.append(_note(path, f"Button type ({native})", "it has no counterpart on Gen2/3; "
                                               "choose the input mode yourself", component_label(component_of(path))))
                    continue
                for each in ours:
                    self.input_types[each] = known[1] or self._type_by_actions(each)
                if group in ("relays", "lights"):
                    self.fields[f"{self.component}:{idx}.in_mode"] = known[0]
                elif group == "rollers":
                    self._roller_inputs(idx, native)
        for idx, kind in self.input_types.items():
            if kind:
                self.fields[f"input:{idx}.type"] = kind

    def _roller_inputs(self, idx: int, button_type: str) -> None:
        mode = self.flat.get(f"rollers.{idx}.input_mode")
        ours = "detached" if button_type == "detached" else ROLLER_INPUTS.get(str(mode))
        if ours:
            self.fields[f"cover:{idx}.in_mode"] = ours
        elif mode:
            self.left.append(_note(f"rollers.{idx}.input_mode", f"Input mode ({mode})", NO_COUNTERPART))

    # --- outputs

    def _channel(self, group: str, idx: int, name: str, value: Any) -> bool:
        """Translate one field of a relay, roller, light or input; False when it has no counterpart."""
        ours = f"{self.component}:{idx}" if group != "inputs" else f"input:{idx}"
        if group == "rollers" and name in ROLLER_PLAIN:
            self.fields[f"{ours}.{ROLLER_PLAIN[name]}"] = None if value == "" else value
        elif name == "name":
            self.fields[f"{ours}.name"] = value or None
        elif name == "default_state":
            self._power_on_state(group, idx, ours, value)
        elif name in ("auto_on", "auto_off") and group in ("relays", "lights"):
            for path, native in encode(2, name, value or 0, idx).items():
                self.fields[path.replace(f"switch:{idx}", ours, 1)] = native
        elif name == "max_power" and group == "relays":
            self._limit(ours, value)
        else:
            return False
        return True

    def _power_on_state(self, group: str, idx: int, ours: str, value: Any) -> None:
        path, label = f"{ours}.initial_state", "Power-on state"
        source, channel = f"{group}.{idx}.default_state", component_label(ours)
        state = (ROLLER_STATES if group == "rollers" else RELAY_STATES).get(value)
        if state is None:
            self.left.append(_note(source, f"{label} ({value})", NO_COUNTERPART, channel))
        elif state == "match_input" and self.fields.get(f"{ours}.in_mode") != "follow":
            # The firmware refuses it with any other input mode.
            known = f"{ours}.in_mode" in self.fields
            if known:
                self.fields[path] = "off"
            self.left.append(_note(source, f"{label} (like its switch)", "Gen2/3 can do that only for a toggle switch; "
                                   + ("it will be off" if known else "choose it yourself"), channel))
        else:
            self.fields[path] = state

    def _device_limit(self, value: Any) -> None:
        for path in self.flat:
            channel = _CHANNEL.fullmatch(path)
            if channel and channel[1] == self.group and channel[3] == "default_state" and self.group != "lights":
                if not self.flat.get(f"{self.group}.{channel[2]}.max_power"):
                    self._limit(f"{self.component}:{channel[2]}", value)

    def _limit(self, ours: str, value: Any) -> None:
        """A limit protects something, so it is copied, but never raised above the new device's own."""
        if not value:
            return
        own = [part["power_limit"] for part in self.config.values()
               if isinstance(part, dict) and isinstance(part.get("power_limit"), (int, float))]
        now = (self.config.get(ours) or {}).get("power_limit") or max(own, default=None)
        if now is not None and value > now:
            self.left.append(_note(f"{ours}.power_limit", f"Limits (max_power {value})",
                                   f"the new device keeps its lower limit of {now:g} W", component_label(ours)))
        else:
            self.fields[f"{ours}.power_limit"] = value

    # --- actions and schedules

    def _actions(self) -> None:
        found: list[dict[str, Any]] = []
        for action in self.source.actions:
            if not action["urls"]:
                continue
            event, reason = self._event(action)
            if reason:
                self._leave(action, action["urls"], reason)
                continue
            urls = []
            for url in action["urls"]:
                new, reason = url, None
                if host_of(url) in self.own_hosts:
                    new, reason = rebuild_url(url, self.host, self.components)
                if new and len(new) > MAX_URL:
                    new, reason = None, f"a Gen2/3 action takes at most {MAX_URL} characters"
                if new:
                    urls.append(new)
                else:
                    self._leave(action, [url], str(reason))
            if urls:
                found.append({"event": event, "cid": action["cid"], "enable": action["enable"],
                              "condition": None, "urls": urls, "source": action})
        found.sort(key=lambda action: not action["enable"])
        for action in found[MAX_HOOKS:]:
            self._leave(action["source"], action["urls"], f"a Gen2/3 device holds at most {MAX_HOOKS} actions")
        self.wanted.actions = [
            {key: value for key, value in action.items() if key != "source"} for action in found[:MAX_HOOKS]
        ]

    def _event(self, action: dict[str, Any]) -> tuple[str | None, str | None]:
        """(the Gen2/3 event, None), or (None, why there is none)."""
        key = action["event"]
        if key in INPUT_EVENTS:
            event, kind = INPUT_EVENTS[key]
            now = self.input_types.get(action["cid"]) or self._type_now(action["cid"])
            if now != kind:
                return None, f"this input becomes a {now}, and only a {kind} has this event on Gen2/3"
            return event, None
        if key in OUTPUT_EVENTS and self.group in ("relays", "lights"):
            return f"{self.component}.{OUTPUT_EVENTS[key]}", None
        if key in ROLLER_EVENTS and self.group == "rollers":
            return ROLLER_EVENTS[key], None
        if key in OUTPUT_EVENTS or key in ROLLER_EVENTS:
            return None, "the old device did not use it in its mode"
        return None, "Gen2/3 has no such event"

    def _leave(self, action: dict[str, Any], urls: list[str], reason: str) -> None:
        key = f"actions.{action['event']}.{action['cid']}"
        nth = sum(1 for item in self.left if item.key.startswith(f"gen1:{key}"))
        text = action_text({**action, "urls": urls})
        self.left.append(_note(f"{key}.{nth}", f"Action {action_label(1, action)}: {text}", reason))

    def _schedules(self) -> None:
        jobs: list[dict[str, Any]] = []
        for path, value in self.flat.items():
            channel = _CHANNEL.fullmatch(path)
            if not channel or channel[1] != self.group or channel[3] != "schedule_rules":
                continue
            idx, rules = int(channel[2]), value.split(",") if isinstance(value, str) else value or []
            enabled = bool(self.flat.get(f"{self.group}.{idx}.schedule"))
            for nth, rule in enumerate(filter(None, rules)):
                job = schedule_from(str(rule), self.component, idx, enabled)
                if job is None or len(jobs) == MAX_SCHEDULES:
                    self.left.append(_note(
                        f"{path}.{nth}", f"Weekly schedule {rule}",
                        "the app cannot translate it" if job is None
                        else f"a Gen2/3 device holds at most {MAX_SCHEDULES} schedules",
                        component_label(f"{self.component}:{idx}"),
                    ))
                else:
                    jobs.append(job)
        self.wanted.schedules = jobs


def translate(
    snapshot: dict[str, Any], config: dict[str, Any], components: set[str], *,
    host: str, own_hosts: Iterable[str | None], mac: str = "", mqtt_pass: str | None = None,
    accepted: Iterable[str] = (),
) -> Wanted:
    """What a Gen1 snapshot asks of a Gen2/3 device.

    `config` is what the new device reports now; `components` is what it has once
    it is in the mode it needs. Its address becomes `host`; `own_hosts` are the
    addresses under which the old device called itself.
    """
    source = transfer.wanted_from(1, snapshot, mac=mac, mqtt_pass=mqtt_pass, accepted=accepted)
    hosts = {name.lower() for name in own_hosts if name} | {"localhost", "127.0.0.1"}
    return _Translation(source, transfer.config_of(1, snapshot), config, components, host, hosts).run()
