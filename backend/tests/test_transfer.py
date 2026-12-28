"""The transfer table (SPEC §9.3 item 3): every row survives a round trip (§9.10)."""

from __future__ import annotations

import httpx
import pytest

from app import transfer
from app.catalogue import read_path, write_path
from app.demo_lan import FakeShelly, SimulatedLan
from app.replace import DeviceIO, Unit
from app.transfer import ROWS, build_steps, host_of, mentions, redact_url, swap_host, wanted_from

# (value on the new device, value in the snapshot) by the last part of the path.
SAMPLES: dict[str, tuple] = {
    "mode": ("roller", "relay"),
    "profile": ("cover", "switch"),
    "timezone": ("Europe/Lisbon", "Europe/Athens"),
    "tz": ("Europe/Lisbon", "Europe/Athens"),
    "btn_type": ("toggle", "momentary"),
    "type": ("switch", "analog"),
    "in_mode": ("detached", "cycle"),
    "initial_state": ("off", "restore_last"),
    "default_state": ("off", "last"),
    "input_mode": ("openclose", "onebutton"),
    "schedule_rules": ([], ["0700-0123456-on", "2315-56-off"]),
    "consumption_types": (["lights"], ["lights", "switch"]),
    "maxtime": (20.0, 25.0),
    "id": ("shellyswitch25-AAAAAA", "attic"),
}
WORDS = "name server peer user client_id topic_prefix ssl_ca appliance_type button_type btn1_type btn2_type".split()
SWITCHES = (
    "enable enabled swap retain invert reverse in_locked auto_on auto_off schedule clean_session tz_dst "
    "tz_dst_auto discoverable eco_mode eco_mode_enabled led_status_disable debug_enable "
    "allow_cross_origin favorites_enabled invert_directions swap_inputs maintenance_mode rpc_ntf "
    "status_ntf use_client_cert enable_rpc enable_control pon_wifi_reset factory_reset "
    "factory_reset_from_switch autorecover_voltage_errors coiot_execute_enable"
).split()
BELOW = {"xpercent": "expr", "xcounts": "expr", "xfreq": "expr"}


def sample(gen: int, path: str) -> tuple:
    last = path.rsplit(".", 1)[-1]
    if last in SAMPLES and not (last == "id" and gen > 1):
        return SAMPLES[last]
    if gen < 2 and last in ("auto_on", "auto_off"):
        return 0.0, 33.0
    if last in SWITCHES:
        return False, True
    if last in WORDS or last == "expr" or last.startswith(("safety_", "obstacle_m", "obstacle_a")):
        return "before", "after"
    return 1, 2


def concrete(pattern: str) -> str:
    head = pattern.rsplit(".", 2)[-2] if pattern.endswith("**") else ""
    path = pattern.replace("**", BELOW.get(head, "enable"))
    return path.replace("*", "0")


CASES = [
    pytest.param(gen, row, id=f"gen{gen}-{row.label}")
    for row in ROWS
    for gen, patterns in ((1, row.gen1), (2, row.gen2))
    if patterns and row.label not in ("Mode", "Detect time zone and location")
]


def device(gen: int, config: dict, **more) -> FakeShelly:
    return FakeShelly("10.0.0.2", gen, {"mac": "A4CF12F45B99", "type": "SHSW-25"}, config, **more)


async def copy(gen: int, source: dict, target: FakeShelly, **options) -> tuple[list, list]:
    """Write every difference to `target`; returns what is still different, and what was left out."""
    wanted = wanted_from(gen, {"settings" if gen < 2 else "config": source}, **options)
    lan = SimulatedLan([target])
    unit = Unit("x", None, target.ip, gen, "SHSW-25", target.mac)
    key = "settings" if gen < 2 else "config"
    async with httpx.AsyncClient(transport=lan) as client:
        io = DeviceIO(client, unit, None)
        steps, _ = build_steps(wanted, {key: target.config})
        for where, group in io.setting_requests([s for s in steps if s.stage == "settings"], wanted.mode):
            await io.write_settings(where, group, wanted.mode)
    return build_steps(wanted, {key: target.config})


@pytest.mark.asyncio
@pytest.mark.parametrize(("gen", "row"), CASES)
async def test_every_row_survives_a_round_trip(gen, row):
    source: dict = {}
    target: dict = {}
    if gen < 2:  # what the firmware's side effects and the time zone rule look at
        for config in (source, target):
            config.update(timezone="Europe/Lisbon", lat=1.0, lng=1.0, mqtt={"enable": False},
                          cloud={"enabled": False}, mode="roller")
        if any(".safety_" in pattern for pattern in row.gen1):
            for config in (source, target):
                config["rollers"] = {"0": {"input_mode": "onebutton"}}
    paths = [concrete(pattern) for pattern in (row.gen1 if gen < 2 else row.gen2)]
    if "tz_dst_auto" in paths:
        paths.remove("tz_dst_auto")  # while it is on, the other two are not settings
    for path in paths:
        before, after = sample(gen, path)
        write_path(target, path, before)
        write_path(source, path, after)
    for config in (source, target):  # numbered groups are lists on Gen1
        for name in ("relays", "rollers", "lights", "inputs", "emeters", "favorites"):
            if name in config:
                config[name] = [config[name]["0"]]

    left, skipped = await copy(gen, source, device(gen, target))
    assert [step.key for step in left if step.stage == "settings"] == []
    assert skipped == []
    for path in paths:
        assert transfer.same(read_path(target, path), sample(gen, path)[1]), path


@pytest.mark.parametrize(
    ("gen", "config", "name"),
    [(1, {"relays": [{"laser_mode": 3}]}, "laser_mode"), (2, {"switch:1": {"laser": {"mode": 3}}}, "laser.mode")],
)
def test_a_field_the_table_does_not_know_is_reported(gen, config, name):
    wanted = wanted_from(gen, {"settings" if gen < 2 else "config": config})
    assert [(item.label, item.reason) for item in wanted.not_copied] == [
        (name, "this app does not know the setting")
    ]
    assert not wanted.fields


@pytest.mark.parametrize("gen, config", [
    (1, lambda on: {"settings": {"wifi_ap": {"enabled": on, "ssid": "shelly"}}}),
    (2, lambda on: {"config": {"wifi": {"ap": {"enable": on, "is_open": True}}}}),
])
def test_an_open_access_point_the_old_device_did_not_have_is_reported(gen, config):
    assert "access point" in transfer.access_point_todo(gen, config(False), gen, config(True))[0]
    for old, new in ((True, True), (True, False), (False, False)):
        assert transfer.access_point_todo(gen, config(old), gen, config(new)) == []


def test_what_is_never_copied_is_neither_copied_nor_reported():
    gen1 = {"device": {"mac": "A4CF12F45B10"}, "login": {"username": "admin"}, "pin_code": "1234", "fw": "1",
            "wifi_sta": {"ssid": "home", "ip": "1.2.3.4"}, "rollers": [{"positioning": True, "state": "stop"}],
            "mqtt": {"id": "shellyswitch25-F45B10", "user": "me"}, "mode": "roller"}
    wanted = wanted_from(1, {"settings": gen1}, mac="A4CF12F45B10")
    assert wanted.fields == {"mqtt.user": "me"} and wanted.not_copied == []
    assert [text.split(" ")[0] for text in wanted.todo] == ["Set", "Enter", "Calibrate"]

    gen2 = {"sys": {"device": {"mac": "A8032ABD7CB0", "fw_id": "x"}, "cfg_rev": 3,
                    "ui_data": {"pin_locks": [{"value": "", "enable": False}]}},
            "wifi": {"sta": {"ssid": "home"}}, "cloud": {"server": "x"}, "script:1": {"id": 1, "name": "a"},
            "mqtt": {"client_id": "shellyplus1-a8032abd7cb0", "topic_prefix": "attic"}}
    wanted = wanted_from(2, {"config": gen2}, mac="A8032ABD7CB0")
    assert wanted.fields == {"mqtt.topic_prefix": "attic"} and wanted.not_copied == [] and wanted.todo == []
    # Its own id comes back when a device gets its own settings back.
    same = wanted_from(2, {"config": gen2}, mac="A8032ABD7CB0", same_device=True)
    assert "mqtt.client_id" in same.fields


@pytest.mark.asyncio
async def test_a_gen1_location_is_set_by_hand_unless_both_find_it_themselves():
    old = {"tzautodetect": True, "timezone": "Europe/Athens", "lat": 2.0, "lng": 3.0}
    both = {"tzautodetect": True, "timezone": "Europe/Lisbon", "lat": 1.0, "lng": 1.0}
    assert await copy(1, old, device(1, dict(both))) == ([], [])
    target = device(1, {**both, "tzautodetect": False, "mqtt": {}, "cloud": {}})
    assert await copy(1, old, target) == ([], [])
    assert (target.config["timezone"], target.config["tzautodetect"]) == ("Europe/Athens", False)


def test_a_gen1_name_cannot_be_emptied():
    steps, left = build_steps(wanted_from(1, {"settings": {"name": None}}), {"settings": {"name": "Hall"}})
    assert steps == [] and "empty name" in left[0].reason


@pytest.mark.parametrize(
    ("url", "after"),
    [
        ("http://10.0.0.1/relay/0?turn=on&x=%C3%A3", "http://10.0.0.9/relay/0?turn=on&x=%C3%A3"),
        ("HTTP://me:pw@10.0.0.1:80/status#10.0.0.1", "HTTP://me:pw@10.0.0.9:80/status#10.0.0.1"),
        ("http://10.0.0.1", "http://10.0.0.9"),
        ("http://10.0.0.1?go=http://10.0.0.1/", "http://10.0.0.9?go=http://10.0.0.1/"),
        ("http://10.0.0.10/relay/0", "http://10.0.0.10/relay/0"),
        ("http://ha/?next=http://10.0.0.1/", "http://ha/?next=http://10.0.0.1/"),
        ("not a url", "not a url"),
    ],
)
def test_only_the_host_of_a_url_changes(url, after):
    assert swap_host(url, "10.0.0.1", "10.0.0.9") == after


def test_urls_are_shown_without_their_password():
    assert redact_url("http://admin:s3cret@10.0.0.1/a@b") == "http://***@10.0.0.1/a@b"
    assert redact_url("http://10.0.0.1/a@b") == "http://10.0.0.1/a@b"
    assert host_of("http://admin:s3cret@10.0.0.1:8080/x") == "10.0.0.1"


def test_places_that_hold_an_address_are_found():
    snapshot = {
        "schedules": [{"timespec": "0 0 0 * * *", "calls": [{"params": {"url": "http://10.0.0.1/x"}}]}],
        "scripts": [{"name": "a", "code": "let ip = '10.0.0.1';"}, {"name": "b", "code": "'10.0.0.12'"}],
        "kvs": {"host": "10.0.0.1", "other": "110.0.0.1"},
    }
    assert mentions(snapshot, "10.0.0.1") == ["schedule at 0 0 0 * * *", "script 'a'", "stored value 'host'"]
