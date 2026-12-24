"""The bulk-configuration catalogue (SPEC §8.1): every setting, both dialects.

This is the single place that knows which settings exist and how each generation
stores them. The API and the form are built from `SETTINGS`; `encode()` turns a
value into native fields and `decode()` is its exact inverse.

A *native field* is named by the path under which the device reports it:
`relays.0.auto_off` or `mqtt.enable` in a Gen1 `/settings`, `switch:0.auto_off` or
`sys.location.tz` in a Gen2/3 `Shelly.GetConfig`. Writing, verifying and undoing
all work on those paths, so what is compared is what the device really stores.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from zoneinfo import available_timezones

from .adapters import gen1, gen2

MISSING = object()

POWER_ON_STATES = ("off", "on", "restore_last", "follow_input")
_GEN1_STATES = {"off": "off", "on": "on", "restore_last": "last", "follow_input": "switch"}
_GEN2_STATES = {
    "off": "off",
    "on": "on",
    "restore_last": "restore_last",
    "follow_input": "match_input",
}

# Gen1 models with a relay whose power-on state cannot follow an input: the plugs
# have no input, and the 1L names its two inputs separately (`switch1`/`switch2`).
_GEN1_NO_FOLLOW = ("SHPLG", "SHSW-L")

NAME_MAX = 64
TEXT_MAX = 255


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    scope: str  # device | relay
    type: str  # string | enum | number | bool | secret
    group: str
    options: tuple[str, ...] = ()
    unit: str | None = None
    # One value per device or channel; the same value for all makes no sense.
    individual: bool = False
    # False for a consequence of another setting: previewed, never chosen.
    offered: bool = True


SETTINGS: dict[str, Setting] = {
    setting.key: setting
    for setting in (
        Setting("name", "Device name", "device", "string", "names", individual=True),
        Setting("channel_name", "Channel name", "relay", "string", "names", individual=True),
        Setting(
            "power_on_state", "Power-on state", "relay", "enum", "relays", options=POWER_ON_STATES
        ),
        Setting("auto_on", "Auto-on", "relay", "number", "relays", unit="s"),
        Setting("auto_off", "Auto-off", "relay", "number", "relays", unit="s"),
        Setting(
            "location_auto",
            "Detect time zone and location",
            "device",
            "bool",
            "location",
            offered=False,
        ),
        Setting("timezone", "Time zone", "device", "string", "location"),
        Setting("latitude", "Latitude", "device", "number", "location"),
        Setting("longitude", "Longitude", "device", "number", "location"),
        Setting(
            "cloud", "Shelly cloud connection", "device", "bool", "mqtt", offered=False
        ),
        Setting("mqtt_enable", "MQTT enabled", "device", "bool", "mqtt"),
        Setting("mqtt_server", "MQTT server", "device", "string", "mqtt"),
        Setting("mqtt_user", "MQTT user", "device", "string", "mqtt"),
        Setting("mqtt_pass", "MQTT password", "device", "secret", "mqtt"),
    )
}

LOCATION_KEYS = ("timezone", "latitude", "longitude")
MQTT_KEYS = ("mqtt_enable", "mqtt_server", "mqtt_user", "mqtt_pass")
SECRET_PATH = "mqtt.pass"

# Settings stored as one plain field: (Gen1 path, Gen2/3 path).
_PLAIN: dict[str, tuple[str, str | None]] = {
    "name": ("name", "sys.device.name"),
    "channel_name": ("relays.{i}.name", "switch:{i}.name"),
    "location_auto": ("tzautodetect", None),
    "cloud": ("cloud.enabled", None),
    "timezone": ("timezone", "sys.location.tz"),
    "latitude": ("lat", "sys.location.lat"),
    "longitude": ("lng", "sys.location.lon"),
    "mqtt_enable": ("mqtt.enable", "mqtt.enable"),
    "mqtt_server": ("mqtt.server", "mqtt.server"),
    "mqtt_user": ("mqtt.user", "mqtt.user"),
    "mqtt_pass": (SECRET_PATH, SECRET_PATH),
}


class InvalidValue(ValueError):
    """A value the catalogue refuses. The message never repeats a secret."""


# --- reading a config by path --------------------------------------------------


def read_path(config: Any, path: str) -> Any:
    """The value at `path`, or MISSING when the device does not report it."""
    current = config
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit() and int(part) < len(current):
            current = current[int(part)]
        else:
            return MISSING
    return current


def write_path(config: Any, path: str, value: Any) -> None:
    """Set a value in a config held in memory (demo mode)."""
    *parents, last = path.split(".")
    current = config
    for part in parents:
        current = current[int(part)] if isinstance(current, list) else current.setdefault(part, {})
    current[last] = value


def same(left: Any, right: Any) -> bool:
    """Equal as far as a device can tell: '' is null, and floats are stored rounded."""
    if left is MISSING or right is MISSING:
        return left is right
    left, right = (None if value == "" else value for value in (left, right))
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(left, right, abs_tol=1e-4)
    return left == right


# --- encode / decode -----------------------------------------------------------


def _plain_path(gen: int, key: str, idx: int) -> str:
    path = _PLAIN[key][0 if gen < 2 else 1]
    if path is None:
        raise InvalidValue(f"{SETTINGS[key].label} does not exist on Gen {gen}")
    return path.format(i=idx)


def encode(gen: int, key: str, value: Any, idx: int = 0) -> dict[str, Any]:
    """The native fields that store `value` for this setting."""
    if key == "power_on_state":
        # A state we cannot name (a 1L's `switch1`) passes through both ways.
        if gen < 2:
            return {f"relays.{idx}.default_state": _GEN1_STATES.get(value, value)}
        return {f"switch:{idx}.initial_state": _GEN2_STATES.get(value, value)}
    if key in ("auto_on", "auto_off"):
        if gen < 2:
            return {f"relays.{idx}.{key}": float(value)}
        if not value:
            # The delay is left alone: a disabled timer keeps the one it had.
            return {f"switch:{idx}.{key}": False}
        return {f"switch:{idx}.{key}": True, f"switch:{idx}.{key}_delay": float(value)}
    if value is None and gen < 2:
        value = ""  # Gen1 has no null; an empty value clears the field
    return {_plain_path(gen, key, idx): value}


def decode(gen: int, key: str, config: Any, idx: int = 0) -> Any:
    """The setting's value in the UI's vocabulary, or MISSING."""
    if key == "power_on_state":
        path, table = (
            (f"relays.{idx}.default_state", _GEN1_STATES)
            if gen < 2
            else (f"switch:{idx}.initial_state", _GEN2_STATES)
        )
        native = read_path(config, path)
        if native is MISSING:
            return MISSING
        return next((ours for ours, theirs in table.items() if theirs == native), native)
    if key in ("auto_on", "auto_off"):
        if gen < 2:
            seconds = read_path(config, f"relays.{idx}.{key}")
            return seconds if seconds is MISSING else float(seconds or 0)
        enabled = read_path(config, f"switch:{idx}.{key}")
        delay = read_path(config, f"switch:{idx}.{key}_delay")
        if enabled is MISSING or delay is MISSING:
            return MISSING
        return float(delay or 0) if enabled else 0.0
    value = read_path(config, _plain_path(gen, key, idx))
    return None if value == "" else value


# --- what a device supports ----------------------------------------------------


def relay_indexes(gen: int, config: dict[str, Any]) -> list[int]:
    """Relays the device really has now: none in roller, cover or light mode."""
    channels = (
        gen1.channels_from_settings(config) if gen < 2 else gen2.channels_from_config(config)
    )
    return [channel.idx for channel in channels if channel.kind == "relay"]


def unsupported(
    gen: int, model: str, config: dict[str, Any], key: str, value: Any, idx: int = 0
) -> str | None:
    """Why this device cannot take this value, or None when it can."""
    setting = SETTINGS[key]
    if setting.scope == "relay" and idx not in relay_indexes(gen, config):
        return "the device has no such relay in its current mode"
    if key == "power_on_state" and value == "follow_input":
        if gen < 2 and model.upper().startswith(_GEN1_NO_FOLLOW):
            return "this model's power-on state cannot follow the input"
        if gen >= 2 and not any(name.startswith("input:") for name in config):
            return "this device has no input to follow"
    if key != "mqtt_pass" and decode(gen, key, config, idx) is MISSING:
        return "this device does not report the setting"
    return None


# --- validation ----------------------------------------------------------------


@lru_cache(maxsize=1)
def timezones() -> tuple[str, ...]:
    """Region/City names. Gen1 stores any text as its time zone, so we check it."""
    return tuple(sorted(name for name in available_timezones() if "/" in name or name == "UTC"))


def _number(label: str, value: Any, low: float, high: float | None, digits: int) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise InvalidValue(f"{label} must be a number")
    if value < low or (high is not None and value > high):
        limit = f"between {low:g} and {high:g}" if high is not None else f"{low:g} or more"
        raise InvalidValue(f"{label} must be {limit}")
    return round(float(value), digits)


def check_value(key: str, value: Any) -> Any:
    """Validate and normalise one requested value; raises InvalidValue."""
    setting = SETTINGS.get(key)
    if setting is None or not setting.offered:
        raise InvalidValue(f"unknown setting {key!r}")
    label = setting.label
    if setting.type == "bool":
        if not isinstance(value, bool):
            raise InvalidValue(f"{label} must be true or false")
        return value
    if setting.type == "enum":
        if value not in setting.options:
            raise InvalidValue(f"{label} must be one of {', '.join(setting.options)}")
        return value
    if key == "latitude":
        return _number(label, value, -90, 90, 5)
    if key == "longitude":
        return _number(label, value, -180, 180, 5)
    if setting.type == "number":
        return _number(label, value, 0, None, 1)

    if value is not None and not isinstance(value, str):
        raise InvalidValue(f"{label} must be text")
    if setting.type == "secret":
        if not value or len(value) > TEXT_MAX:
            raise InvalidValue(f"{label} must have 1 to {TEXT_MAX} characters")
        return value
    text = (value or "").strip()
    if any(ord(char) < 32 for char in text):
        raise InvalidValue(f"{label} must be a single line")
    if len(text) > (NAME_MAX if setting.group == "names" else TEXT_MAX):
        raise InvalidValue(f"{label} is too long")
    if key == "timezone" and text not in timezones():
        raise InvalidValue("Time zone must be a name such as Europe/Lisbon")
    if key == "mqtt_server" and not re.fullmatch(r"[^\s/:@]+(:\d{1,5})?", text):
        raise InvalidValue("MQTT server must be a host or host:port, without mqtt://")
    return text or None
