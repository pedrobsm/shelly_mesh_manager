"""The bulk-configuration catalogue: encode and decode are inverses (SPEC §8.4)."""

from __future__ import annotations

import pytest

from app import catalogue
from app.catalogue import (
    MISSING,
    SETTINGS,
    InvalidValue,
    check_value,
    decode,
    encode,
    read_path,
    same,
    unsupported,
    write_path,
)
from app.demo_fixtures import _gen1_settings, _gen2_config

SAMPLES = {
    "name": ["Kitchen", None],
    "channel_name": ["Ceiling", None],
    "power_on_state": list(catalogue.POWER_ON_STATES),
    "auto_on": [0.0, 12.5, 3600.0],
    "auto_off": [0.0, 0.5, 60.0],
    "location_auto": [True, False],
    "cloud": [True, False],
    "timezone": ["Europe/Athens"],
    "latitude": [-33.86882, 0.0],
    "longitude": [151.20929, -9.14],
    "mqtt_enable": [True, False],
    "mqtt_server": ["10.0.0.1:1883", "broker.local"],
    "mqtt_user": ["shelly", None],
    "mqtt_pass": ["s3cret"],
}


def config_for(gen: int) -> dict:
    if gen < 2:
        return _gen1_settings("Old", "AABBCCDDEEFF", "relay", ["a", "b"])
    return _gen2_config("Old", "AABBCCDDEEFF", "switch", ["a", "b"])


def cases():
    for key in SETTINGS:
        for gen in (1, 2, 3):
            if not SETTINGS[key].offered and gen >= 2:
                continue  # a Gen1 concept
            for value in SAMPLES[key]:
                yield pytest.param(gen, key, value, id=f"gen{gen}-{key}-{value}")


def test_every_catalogue_row_has_samples():
    assert set(SAMPLES) == set(SETTINGS)


@pytest.mark.parametrize(("gen", "key", "value"), cases())
def test_a_value_reads_back_as_it_was_written(gen, key, value):
    idx = 1 if SETTINGS[key].scope == "relay" else 0
    config = config_for(gen)
    for path, native in encode(gen, key, value, idx).items():
        write_path(config, path, native)
    assert same(decode(gen, key, config, idx), value)


@pytest.mark.parametrize("gen", [1, 2])
def test_undoing_the_native_fields_restores_the_config(gen):
    """Including a Gen2 delay that a disabled timer still remembers."""
    for key, values in SAMPLES.items():
        if key == "mqtt_pass" or (not SETTINGS[key].offered and gen == 2):
            continue
        config = config_for(gen)
        before = config_for(gen)
        for value in values:
            native = encode(gen, key, value, 0)
            undo = {path: read_path(config, path) for path in native}
            for path, new in native.items():
                write_path(config, path, new)
            for path, old in undo.items():
                write_path(config, path, old)
            assert config == before, (key, value)


def test_the_documented_native_names():
    assert encode(1, "power_on_state", "restore_last", 1) == {"relays.1.default_state": "last"}
    assert encode(1, "power_on_state", "follow_input") == {"relays.0.default_state": "switch"}
    assert encode(3, "power_on_state", "follow_input") == {"switch:0.initial_state": "match_input"}
    assert encode(2, "auto_off", 0.0) == {"switch:0.auto_off": False}
    assert encode(2, "auto_off", 30.0) == {
        "switch:0.auto_off": True,
        "switch:0.auto_off_delay": 30.0,
    }
    assert encode(1, "name", None) == {"name": ""}
    assert encode(2, "name", None) == {"sys.device.name": None}


def test_a_state_without_a_name_of_ours_survives_both_ways():
    config = config_for(1)
    write_path(config, "relays.0.default_state", "switch1")
    assert decode(1, "power_on_state", config) == "switch1"
    assert encode(1, "power_on_state", "switch1") == {"relays.0.default_state": "switch1"}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("nope", 1),
        ("location_auto", True),  # a consequence, never a choice
        ("cloud", False),
        ("power_on_state", "last"),  # native word, not ours
        ("auto_off", -1),
        ("auto_off", True),
        ("auto_off", "60"),
        ("auto_off", float("nan")),
        ("latitude", 91),
        ("longitude", -181),
        ("timezone", "Not/AZone"),
        ("timezone", ""),
        ("mqtt_enable", "yes"),
        ("mqtt_server", "mqtt://10.0.0.1"),
        ("mqtt_server", "user:pw@10.0.0.1"),
        ("mqtt_server", ""),
        ("name", "x" * 65),
        ("name", "two\nlines"),
        ("mqtt_pass", ""),
    ],
)
def test_bad_values_are_refused(key, value):
    with pytest.raises(InvalidValue):
        check_value(key, value)


def test_a_refused_password_is_not_repeated():
    with pytest.raises(InvalidValue) as caught:
        check_value("mqtt_pass", "hunter2" * 60)
    assert "hunter2" not in str(caught.value)


def test_what_a_device_cannot_do_is_named():
    gen1, gen2 = config_for(1), config_for(2)
    assert unsupported(1, "SHSW-25", gen1, "power_on_state", "follow_input") is None
    assert "cannot follow" in unsupported(1, "SHPLG-S", gen1, "power_on_state", "follow_input")
    assert unsupported(1, "SHPLG-S", gen1, "power_on_state", "on") is None
    gen2 = {key: value for key, value in gen2.items() if not key.startswith("input:")}
    assert "no input" in unsupported(2, "SNPL", gen2, "power_on_state", "follow_input")
    assert "no such relay" in unsupported(1, "SHSW-25", gen1, "auto_off", 5, 2)
    # A 2.5 in roller mode still lists relays[] it does not have.
    roller = _gen1_settings("b", "AABBCCDDEEFF", "roller", ["", ""])
    assert "no such relay" in unsupported(1, "SHSW-25", roller, "auto_off", 5, 0)
    del gen1["mqtt"]
    assert "does not report" in unsupported(1, "SHSW-25", gen1, "mqtt_enable", True)
    assert read_path(gen1, "mqtt.enable") is MISSING
