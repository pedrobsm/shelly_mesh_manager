"""A Gen1 configuration on a Gen2/3 device (SPEC §9.3 item 4, §9.10 step 4.3)."""

from __future__ import annotations

import pytest

from app.adapters.gen1 import GEN1_ACTION_EVENTS
from app.resolver import DeviceRef, resolve
from app.translate import INPUT_EVENTS, rebuild_url, schedule_from, still_answers, translate

RELAYS = {"input:0", "input:1", "switch:0", "switch:1"}
COVER = {"input:0", "input:1", "cover:0"}
OLD, NEW = "10.0.0.1", "10.0.0.9"
HOOK = "http://10.0.0.5/x"


def relay(**fields) -> dict:
    return {"name": None, "btn_type": "toggle", "btn_reverse": 0, "default_state": "off", "auto_on": 0.0,
            "auto_off": 0.0, "max_power": 0, "schedule": False, "schedule_rules": [], **fields}


def live(profile: str | None = "switch", **parts) -> dict:
    config = {"sys": {"device": {"name": None, "profile": profile}}}
    for idx in (0, 1):
        config[f"input:{idx}"] = {"type": "switch"}
        config[f"switch:{idx}"] = {"in_mode": "follow", "power_limit": 2800}
    return {**config, **parts}


def turned(settings: dict, actions: dict | None = None, components=RELAYS, config: dict | None = None, **more):
    snapshot = {"settings": settings, "actions": {
        key: [{"index": idx, "enabled": on, "urls": urls} for idx, on, urls in entries]
        for key, entries in (actions or {}).items()
    }}
    return translate(snapshot, config or live(), components, host=NEW, own_hosts=(OLD,), **more)


def reasons(wanted) -> dict[str, str]:
    return {item.label: item.reason for item in wanted.not_copied}


# --- the event table -------------------------------------------------------------

EVENT_TABLE = [
    ("btn_on_url", "toggle", "input.toggle_on"),
    ("btn_off_url", "toggle", "input.toggle_off"),
    ("shortpush_url", "momentary", "input.button_push"),
    ("longpush_url", "momentary", "input.button_longpush"),
    ("double_shortpush_url", "momentary", "input.button_doublepush"),
    ("triple_shortpush_url", "momentary", "input.button_triplepush"),
    ("out_on_url", "toggle", "switch.on"),
    ("out_off_url", "momentary", "switch.off"),
]


@pytest.mark.parametrize(("key", "button", "event"), EVENT_TABLE)
@pytest.mark.parametrize("enabled", [True, False])
def test_every_event_of_a_relay_device(key, button, event, enabled):
    settings = {"mode": "relay", "relays": [relay(), relay(btn_type=button)]}
    wanted = turned(settings, {key: [(1, enabled, [HOOK])]})
    assert [(a["event"], a["cid"], a["enable"], a["urls"]) for a in wanted.actions] == [(event, 1, enabled, [HOOK])]
    assert wanted.not_copied == [] and wanted.mode == "switch"


@pytest.mark.parametrize(("key", "event"), [
    ("roller_open_url", "cover.open"), ("roller_close_url", "cover.closed"), ("roller_stop_url", "cover.stopped"),
])
def test_every_event_of_a_roller(key, event):
    settings = {"mode": "roller", "rollers": [{"button_type": "toggle", "input_mode": "openclose"}], "relays": [relay()]}
    wanted = turned(settings, {key: [(0, True, [HOOK])]}, COVER)
    assert [(a["event"], a["cid"]) for a in wanted.actions] == [(event, 0)]
    assert wanted.mode == "cover" and wanted.not_copied == []


def test_every_other_event_is_listed():
    """Whatever Gen1 can report is either in the table above or named to the user (#64)."""
    table = {key for key, *_ in EVENT_TABLE} | {"roller_open_url", "roller_close_url", "roller_stop_url"}
    others = {*GEN1_ACTION_EVENTS, "under_power_url", "something_new_url"} - table
    assert {"shortpush_longpush_url", "longpush_shortpush_url", "over_power_url"} <= others
    wanted = turned({"relays": [relay()]}, {key: [(0, True, [HOOK])] for key in others})
    assert wanted.actions == []
    assert len(wanted.not_copied) == len(others) == len({item.key for item in wanted.not_copied})
    assert {item.reason for item in wanted.not_copied} == {"Gen2/3 has no such event"}


def test_an_event_of_the_other_mode_is_listed():
    settings = {"mode": "relay", "relays": [relay()], "rollers": [{}]}
    wanted = turned(settings, {"roller_open_url": [(0, True, [HOOK])], "roller_stop_url": [(0, False, [])]})
    assert list(reasons(wanted).values()) == ["the old device did not use it in its mode"]


@pytest.mark.parametrize(("button", "copied"), [("toggle", "input.toggle_on"), ("momentary", "input.button_push")])
def test_the_button_type_decides_between_two_kinds_of_action(button, copied):
    both = {"btn_on_url": [(0, True, [HOOK])], "shortpush_url": [(0, True, [HOOK])]}
    wanted = turned({"relays": [relay(btn_type=button)]}, both)
    assert [a["event"] for a in wanted.actions] == [copied]
    assert len(wanted.not_copied) == 1 and "only a" in wanted.not_copied[0].reason


@pytest.mark.parametrize(("actions", "kind"), [
    ({"longpush_url": [(0, True, [HOOK])]}, "button"),
    ({"btn_off_url": [(0, True, [HOOK])]}, "switch"),
    ({"btn_off_url": [(0, True, [HOOK])], "longpush_url": [(0, False, [HOOK])]}, "switch"),
    ({"btn_off_url": [(0, False, [HOOK])], "longpush_url": [(0, False, [])]}, "switch"),
    ({}, None),
])
def test_a_detached_input_becomes_what_its_actions_need(actions, kind):
    wanted = turned({"relays": [relay(btn_type="detached")]}, actions)
    assert wanted.fields["switch:0.in_mode"] == "detached" and wanted.fields.get("input:0.type") == kind


def test_an_input_only_device():
    settings = {"inputs": [{"name": "Door", "btn_type": "momentary", "btn_reverse": 1}, {"btn_type": "toggle"}]}
    wanted = turned(settings, {"shortpush_url": [(0, True, [HOOK])], "btn_on_url": [(1, True, [HOOK])]},
                    config=live(None))
    assert wanted.fields == {"input:0.type": "button", "input:0.invert": True, "input:0.name": "Door",
                             "input:1.type": "switch"}
    assert len(wanted.actions) == 2 and wanted.mode is None and wanted.not_copied == []


# --- settings ----------------------------------------------------------------------


def test_the_settings_of_a_relay():
    settings = {
        "name": "Hall", "mode": "relay", "timezone": "Europe/Lisbon", "lat": 38.7, "lng": -9.1, "tz_dst_auto": True,
        "eco_mode_enabled": True, "discoverable": False, "sntp": {"server": "pool"}, "max_power": 1840,
        "mqtt": {"enable": True, "server": "10.0.0.5:1883", "user": "", "id": "shellyswitch25-AABBCC"},
        "cloud": {"enabled": False}, "coiot": {"enabled": True, "update_period": 15, "peer": ""},
        "relays": [relay(name="Lamp", btn_type="momentary", default_state="last", auto_off=30.0),
                   relay(btn_type="edge", btn_reverse=1, auto_on=5.0, max_power=100)],
        "rollers": [{"maxtime": 20.0, "swap": True}],
    }
    wanted = turned(settings, mac="A4CF12AABBCC", mqtt_pass="secret")
    assert wanted.fields == {
        "sys.device.name": "Hall", "sys.location.tz": "Europe/Lisbon", "sys.location.lat": 38.7,
        "sys.location.lon": -9.1, "sys.device.eco_mode": True, "sys.device.discoverable": False,
        "sys.sntp.server": "pool", "mqtt.enable": True, "mqtt.server": "10.0.0.5:1883", "mqtt.user": None,
        "cloud.enable": False,
        "switch:0.name": "Lamp", "switch:0.in_mode": "momentary", "switch:0.initial_state": "restore_last",
        "switch:0.auto_on": False, "switch:0.auto_off": True, "switch:0.auto_off_delay": 30.0,
        "switch:0.power_limit": 1840, "input:0.type": "button", "input:0.invert": False,
        "switch:1.name": None, "switch:1.in_mode": "flip", "switch:1.initial_state": "off",
        "switch:1.auto_on": True, "switch:1.auto_on_delay": 5.0, "switch:1.auto_off": False,
        "switch:1.power_limit": 100, "input:1.type": "switch", "input:1.invert": True,
    }
    assert wanted.not_copied == [] and wanted.mqtt_pass == "secret" and "secret" not in repr(wanted)


@pytest.mark.parametrize(("button", "state"), [("toggle", "match_input"), ("momentary", "off"), ("detached", "off")])
def test_only_a_toggle_switch_can_be_followed_after_a_power_cut(button, state):
    wanted = turned({"relays": [relay(btn_type=button, default_state="switch")]})
    assert wanted.fields["switch:0.initial_state"] == state
    assert len(wanted.not_copied) == (state == "off")


def test_the_settings_of_a_roller():
    settings = {"mode": "roller", "relays": [relay(name="not in use")], "max_power": 500, "rollers": [{
        "name": "Blind", "button_type": "momentary", "btn_reverse": 1, "input_mode": "openclose", "swap": True,
        "swap_inputs": False, "maxtime": 20.0, "maxtime_open": 21.0, "maxtime_close": 22.0, "default_state": "stop",
        "obstacle_mode": "disabled", "obstacle_power": 200, "safety_mode": "while_opening", "schedule": True,
        "schedule_rules": ["0800-0123456-open", "2100-0123456-30%"]}]}
    wanted = turned(settings, components=COVER)
    assert wanted.fields == {
        "input:0.type": "button", "input:1.type": "button", "input:0.invert": True, "input:1.invert": True,
        "cover:0.in_mode": "dual", "cover:0.name": "Blind", "cover:0.invert_directions": True,
        "cover:0.swap_inputs": False, "cover:0.maxtime_open": 21.0, "cover:0.maxtime_close": 22.0,
        "cover:0.initial_state": "stopped", "cover:0.power_limit": 500,
    }
    assert [job["calls"][0] for job in wanted.schedules] == [
        {"method": "Cover.Open", "params": {"id": 0}},
        {"method": "Cover.GoToPosition", "params": {"id": 0, "pos": 30}},
    ]
    assert wanted.not_copied == [] and any("Calibrate" in text for text in wanted.todo)
    one = turned({**settings, "rollers": [{**settings["rollers"][0], "input_mode": "onebutton",
                                           "obstacle_mode": "while_opening"}]}, components=COVER)
    assert one.fields["cover:0.in_mode"] == "single"
    said = " ".join(reasons(one))
    assert "obstacle_power 200" in said and "safety_mode while_opening" in said


def test_a_dimmer():
    settings = {"lights": [{"name": "Lamp", "btn_type": "one_button", "default_state": "last", "auto_off": 9.0}]}
    config = {"sys": {"device": {"name": None}}, "light:0": {}, "input:0": {"type": "button"}}
    wanted = turned(settings, {"out_on_url": [(0, True, [HOOK])]}, {"light:0", "input:0"}, config)
    assert wanted.mode is None and wanted.actions[0]["event"] == "light.on"
    assert wanted.fields == {"light:0.name": "Lamp", "light:0.initial_state": "restore_last",
                             "light:0.auto_off": True, "light:0.auto_off_delay": 9.0}
    assert list(reasons(wanted)) == ["Button type (one_button)"]


@pytest.mark.parametrize("night", [False, True])
def test_a_light_that_follows_its_button(night):
    lamp = {"btn_type": "momentary", "default_state": "switch",
            "night_mode": {"enabled": night, "start_time": "22:00", "end_time": "06:00", "brightness": 10}}
    wanted = turned({"lights": [lamp]}, components={"light:0"}, config={"sys": {"device": {}}, "light:0": {}})
    assert "light:0.initial_state" not in wanted.fields
    assert reasons(wanted)["Power-on state (like its switch)"].endswith("choose it yourself")
    assert any("22:00" in label for label in reasons(wanted)) is night


def test_what_has_no_counterpart_is_listed_once_per_row():
    settings = {
        "led_status_disable": True, "debug_enable": False, "longpush_time": 1200, "tzautodetect": True,
        "timezone": "Europe/Lisbon", "coiot": {"enabled": True, "peer": "10.0.0.5:5683"},
        "ap_roaming": {"enabled": False, "threshold": -70}, "unknown_field": 3,
        "factory_reset_from_switch": False, "max_power": 3500, "relays": [relay(btn_type="cycle", appliance_type="Light")],
    }
    wanted = turned(settings)
    assert set(reasons(wanted)) == {
        "unknown_field", "Button type (cycle)", "Detect time zone and location", "LED (led_status_disable True)",
        "Push timing (longpush_time 1200)", "CoIoT (peer 10.0.0.5:5683)", "Appliance type (appliance_type Light)",
        "Limits (max_power 3500)",
    }
    # A protection that can be kept is, and a limit is never raised.
    assert wanted.fields["input:0.factory_reset"] is False and "switch:0.power_limit" not in wanted.fields
    assert "switch:0.in_mode" not in wanted.fields


# --- URLs ----------------------------------------------------------------------------


@pytest.mark.parametrize(("path", "components", "after"), [
    ("/relay/0?turn=toggle", RELAYS, "/rpc/Switch.Toggle?id=0"),
    ("/relay/1?turn=on&timer=30", RELAYS, "/rpc/Switch.Set?id=1&on=true&toggle_after=30"),
    ("/relay/1?turn=off&timer=0", RELAYS, "/rpc/Switch.Set?id=1&on=false"),
    ("/relay/0?turn=toggle&timer=5", RELAYS, "/relay/0?turn=toggle&timer=5"),  # only the old path can
    ("/roller/0?go=open&duration=4", COVER, "/rpc/Cover.Open?id=0&duration=4"),
    ("/roller/0?go=to_pos&roller_pos=40", COVER, "/rpc/Cover.GoToPosition?id=0&pos=40"),
    ("/roller/0?go=stop", COVER, "/rpc/Cover.Stop?id=0"),
    ("/light/0?turn=on&brightness=40", {"light:0"}, "/rpc/Light.Set?id=0&on=true&brightness=40"),
    ("/light/0?dim=up&step=25", {"light:0"}, "/rpc/Light.DimUp?id=0"),
    ("/white/3?turn=off", {"light:3"}, "/rpc/Light.Set?id=3&on=false"),
    ("/color/0?turn=on&gain=60", {"rgbw:0"}, "/rpc/RGBW.Set?id=0&on=true&brightness=60"),
    ("/color/0?turn=toggle", {"rgb:0"}, "/rpc/RGB.Toggle?id=0"),
])
def test_a_url_is_built_again_and_means_the_same(path, components, after):
    url, reason = rebuild_url(f"http://{OLD}{path}", NEW, components)
    assert (url, reason) == (f"http://{NEW}{after}", None)
    before, now = (resolve(text, {}) for text in (f"http://{OLD}{path}", url))
    assert (before.command, before.target_channel_idx) == (now.command, now.target_channel_idx)


@pytest.mark.parametrize(("url", "reason"), [
    ("http://10.0.0.1/status", "cannot tell"),
    ("http://10.0.0.1/settings/relay/0?name=x", "cannot tell"),
    ("http://10.0.0.1:8080/relay/0?turn=on", "cannot tell"),
    ("http://10.0.0.1:x/relay/0?turn=on", "cannot read"),
    ("http://10.0.0.1/roller/0?go=open&offset=20", "nothing for offset"),
    ("http://10.0.0.1/relay/2?turn=on", "no Relay 2"),
    ("http://10.0.0.1/color/0?turn=on&red=255", "nothing for red"),
    ("http://me:pw@10.0.0.1/relay/0?turn=on", "user and password"),
])
def test_a_url_without_an_equivalent_is_not_guessed(url, reason):
    built, why = rebuild_url(url, NEW, RELAYS | COVER)
    assert built is None and reason in why and "pw" not in why


def test_which_gen1_urls_still_work_unchanged():
    assert still_answers("http://10.0.0.1/relay/0?turn=on", OLD, RELAYS)
    assert not still_answers("http://10.0.0.1/white/0?turn=on", OLD, {"light:0"})
    assert not still_answers("http://10.0.0.1/status", OLD, RELAYS)
    assert not still_answers("http://10.0.0.1/roller/0?go=open", OLD, RELAYS)


def test_actions_that_call_the_device_itself():
    own = [f"http://{OLD}/relay/0?turn=toggle", "http://localhost/relay/1?turn=on", f"http://{OLD}/status",
           "http://10.0.0.7/relay/0?turn=on"]
    wanted = turned({"relays": [relay(), relay()]}, {"btn_on_url": [(0, True, own)], "btn_off_url": [(0, True, own[2:3])]})
    assert [a["urls"] for a in wanted.actions] == [[
        f"http://{NEW}/rpc/Switch.Toggle?id=0", f"http://{NEW}/rpc/Switch.Set?id=1&on=true",
        "http://10.0.0.7/relay/0?turn=on",  # another device keeps its own URL
    ]]
    assert len(wanted.not_copied) == 2


def test_more_actions_than_a_device_holds():
    actions = {key: [(idx, idx % 2 == 0, [HOOK]) for idx in range(8)] for key in ("btn_on_url", "btn_off_url", "out_on_url")}
    wanted = turned({"relays": [relay() for _ in range(8)]}, actions)
    assert len(wanted.actions) == 20 and sum(a["enable"] for a in wanted.actions) == 12
    assert len(wanted.not_copied) == 4
    assert "action" not in {key for action in wanted.actions for key in action} and len(INPUT_EVENTS) == 6


# --- weekly rules ----------------------------------------------------------------------


@pytest.mark.parametrize(("rule", "timespec", "on"), [
    # Gen1 counts from Monday, cron from Sunday.
    ("0705-0-on", "0 5 7 * * MON", True),
    ("2330-6-off", "0 30 23 * * SUN", False),
    ("0000-0123456-on", "0 0 0 * * SUN,MON,TUE,WED,THU,FRI,SAT", True),
    ("0030bss-56-on", "@sunset-0h30m * * SUN,SAT", True),
    ("0115asr-4-off", "@sunrise+1h15m * * FRI", False),
    ("0000ass-1-on", "@sunset * * TUE", True),
])
def test_a_weekly_rule(rule, timespec, on):
    assert schedule_from(rule, "switch", 1, True) == {
        "enable": True, "timespec": timespec, "calls": [{"method": "Switch.Set", "params": {"id": 1, "on": on}}],
    }


def test_rules_that_are_off_or_unknown():
    rules = ["0700-0-on", "0800-0-dim", "nonsense"]
    wanted = turned({"relays": [relay(schedule_rules=rules)]})
    assert [job["enable"] for job in wanted.schedules] == [False]
    assert set(reasons(wanted)) == {"Weekly schedule 0800-0-dim", "Weekly schedule nonsense"}
    many = turned({"relays": [relay(schedule=True, schedule_rules=["0700-0-on"] * 15)] * 2})
    assert len(many.schedules) == 20 and len(many.not_copied) == 10


def test_a_built_url_resolves_on_the_new_device():
    new = DeviceRef("new", NEW, 3, {("relay", 0): "a", ("relay", 1): "b"})
    url, _ = rebuild_url(f"http://{OLD}/relay/1?turn=toggle", NEW, RELAYS)
    assert resolve(url, {NEW: new}).status == "ok"
