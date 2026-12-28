"""Demo fixtures (SPEC §3.8) — the 'runs at first try' guarantee.

DEMO_MODE=true seeds this network and performs no network I/O whatsoever. The
fixture exercises every node type, every edge status, both port-visibility rules,
self-loop rendering and all label formats.
"""

from __future__ import annotations

from .adapters.base import DeviceInventory, InventoryChannel, InventorySlot
from .adapters.gen2 import hook_id_of
from .db import Database
from .transfer import host_of

HA_HOST = "192.168.1.5:8123"


def _gen1_slot(device_id: str, key: str, idx: int, source: str, event: str, *, enabled: bool,
               urls: list[str] | None = None) -> InventorySlot:
    return InventorySlot(
        id=f"{device_id}:act:{key}:{idx}",
        source_kind=source,
        source_idx=idx,
        event=event,
        native_key=key,
        enabled=enabled,
        urls=list(urls or []),
    )


def _hook_slot(device_id: str, hook_id: int, event_native: str, source: str, source_idx: int,
               event: str, *, enabled: bool, urls: list[str], name: str | None = None
               ) -> InventorySlot:
    return InventorySlot(
        id=f"{device_id}:hook:{hook_id}",
        source_kind=source,
        source_idx=source_idx,
        event=event,
        native_key=event_native,
        enabled=enabled,
        urls=list(urls),
        name=name,
    )


def _synthetic(device_id: str, events: list[tuple[str, str, int, str]]) -> list[InventorySlot]:
    """Gen2/3 slots for supported events with no webhook yet — see gen2.synthetic_slots."""
    from .adapters.gen2 import synthetic_slot_id

    return [
        InventorySlot(
            id=synthetic_slot_id(device_id, native, cid),
            source_kind=source,
            source_idx=cid,
            event=event,
            native_key=native,
            enabled=False,
            urls=[],
        )
        for native, source, cid, event in events
    ]


def _gen1_settings(name: str, mac: str, mode: str, relays: list[str], ip: str = "") -> dict:
    """The part of a Gen1 `/settings` that §8.1 and §9.3 work with."""
    return {
        "name": name,
        "mode": mode,
        "device": {"mac": mac},
        "wifi_sta": {"enabled": True, "ssid": "demo", "ipv4_method": "static", "ip": ip,
                     "gw": "192.168.1.1", "mask": "255.255.255.0", "dns": None},
        "led_status_disable": False,
        "longpush_time": 800,
        "timezone": "Europe/Lisbon",
        "lat": 38.72,
        "lng": -9.14,
        "tzautodetect": True,
        "mqtt": {"enable": False, "server": "192.168.33.3:1883", "user": ""},
        "cloud": {"enabled": True},
        "relays": [
            {"name": relay, "appliance_type": "General", "default_state": "off",
             "btn_type": "toggle", "btn_reverse": 0, "auto_on": 0.0, "auto_off": 0.0,
             "schedule": False, "schedule_rules": []}
            for relay in relays
        ],
        # A 2.5 reports its roller in relay mode too, and the other way round.
        "rollers": [{"maxtime": 20.0, "maxtime_open": 20.0, "maxtime_close": 20.0, "swap": False,
                     "input_mode": "openclose", "button_type": "toggle", "positioning": True}]
        if len(relays) == 2 else [],
    }


def _gen2_config(name: str | None, mac: str, profile: str, switches: list[str]) -> dict:
    """The part of a Gen2/3 `Shelly.GetConfig` that bulk configuration reads."""
    return {
        "sys": {
            "device": {"name": name, "mac": mac, "profile": profile},
            "location": {"tz": "Europe/Lisbon", "lat": 38.72, "lon": -9.14},
        },
        "mqtt": {"enable": False, "server": None, "user": None},
        "cloud": {"enable": True, "server": "shelly-api-eu.shelly.cloud:6022/jrpc"},
        "wifi": {"sta": {"ssid": "demo", "enable": True, "ipv4mode": "dhcp", "ip": None,
                         "netmask": None, "gw": None, "nameserver": None}},
        **{
            f"input:{idx}": {"id": idx, "name": None, "type": "switch", "enable": True, "invert": False}
            for idx in range(max(len(switches), 2 if profile == "cover" else 1))
        },
        **{
            f"switch:{idx}": {
                "id": idx,
                "name": switch or None,
                "in_mode": "follow",
                "initial_state": "match_input",
                "auto_on": False,
                "auto_on_delay": 60.0,
                "auto_off": False,
                "auto_off_delay": 60.0,
            }
            for idx, switch in enumerate(switches)
        },
    }


def fixtures() -> list[DeviceInventory]:
    """The exact fixture network of SPEC §3.8."""
    livingroom = DeviceInventory(
        id="shelly25-livingroom",
        ip="192.168.1.10",
        gen=1,
        model="SHSW-25",
        name="Living room",
        fw_version="20230913-112003/v1.14.0",
        profile="relay",
        raw_info={"type": "SHSW-25", "mac": "A4CF12F45B10", "auth": False,
                  "fw": "20230913-112003/v1.14.0", "num_outputs": 2},
        channels=[
            InventoryChannel("relay", 0, "Ceiling light"),
            InventoryChannel("relay", 1, "Reading lamp"),
        ],
        slots=[
            # SW1 button-on -> relay 0 of the hall device.
            _gen1_slot("shelly25-livingroom", "btn_on_url", 0, "input", "btn_on", enabled=True,
                       urls=["http://192.168.1.11/relay/0?turn=on"]),
            # Output-off -> Home Assistant webhook.
            _gen1_slot("shelly25-livingroom", "out_off_url", 0, "relay", "out_off", enabled=True,
                       urls=[f"http://{HA_HOST}/api/webhook/lights_all_off"]),
            # Enabled but empty, and disabled: both hidden until "Show inactive actions".
            _gen1_slot("shelly25-livingroom", "out_on_url", 0, "relay", "out_on", enabled=True),
            _gen1_slot("shelly25-livingroom", "btn_on_url", 1, "input", "btn_on", enabled=False),
            _gen1_slot("shelly25-livingroom", "btn_off_url", 0, "input", "btn_off", enabled=True,
                       urls=["http://192.168.1.14/relay/0?turn=off"]),
        ],
        config={"settings": _gen1_settings("Living room", "A4CF12F45B10", "relay",
                                           ["Ceiling light", "Reading lamp"], "192.168.1.10"), "actions": {}},
    )

    blinds = DeviceInventory(
        id="shelly25-blinds",
        ip="192.168.1.20",
        gen=1,
        model="SHSW-25",
        name="Blinds living room",
        fw_version="20230913-112003/v1.14.0",
        profile="roller",
        raw_info={"type": "SHSW-25", "mac": "A4CF12F45B20", "auth": False,
                  "fw": "20230913-112003/v1.14.0", "num_outputs": 2},
        channels=[InventoryChannel("roller", 0, "Blinds")],
        slots=[
            _gen1_slot("shelly25-blinds", "roller_stop_url", 0, "roller", "roller_stop",
                       enabled=True, urls=["http://192.168.1.21/roller/0?go=stop"]),
        ],
        config={"settings": _gen1_settings("Blinds living room", "A4CF12F45B20", "roller",
                                           ["", ""], "192.168.1.20"), "actions": {}},
    )

    blinds2 = DeviceInventory(
        id="shelly25-blinds2",
        ip="192.168.1.21",
        gen=1,
        model="SHSW-25",
        name="Blinds kitchen",
        fw_version="20230913-112003/v1.14.0",
        profile="roller",
        raw_info={"type": "SHSW-25", "mac": "A4CF12F45B21", "auth": False,
                  "fw": "20230913-112003/v1.14.0", "num_outputs": 2},
        channels=[InventoryChannel("roller", 0, "Blinds kitchen")],
        slots=[
            _gen1_slot("shelly25-blinds2", "roller_stop_url", 0, "roller", "roller_stop",
                       enabled=False),
        ],
        config={"settings": _gen1_settings("Blinds kitchen", "A4CF12F45B21", "roller",
                                           ["", ""], "192.168.1.21"), "actions": {}},
    )

    hall = DeviceInventory(
        id="shellyplus1-hall",
        ip="192.168.1.11",
        gen=2,
        model="SNSW-001X16EU",
        name="Hall",
        fw_version="1.4.4",
        profile="switch",
        raw_info={"id": "shellyplus1-hall", "mac": "A8032ABD7CB0", "model": "SNSW-001X16EU",
                  "gen": 2, "ver": "1.4.4", "app": "Plus1", "auth_en": False},
        channels=[InventoryChannel("relay", 0, "Hall light")],
        slots=[
            _hook_slot("shellyplus1-hall", 0, "switch.off", "relay", 0, "out_off", enabled=True,
                       name="Porch off after 30s",
                       urls=["http://192.168.1.12/rpc/Switch.Set?id=0&on=false&toggle_after=30"]),
            # Events the device supports but has no webhook for: empty slots the
            # editor can fill, the Gen2/3 counterpart of an empty Gen1 slot (#33).
            *_synthetic("shellyplus1-hall", [("switch.on", "relay", 0, "out_on"),
                                             ("input.toggle_on", "input", 0, "btn_on")]),
        ],
        config={
            "config": _gen2_config("Hall", "A8032ABD7CB0", "switch", ["Hall light"]),
            "webhooks": {},
            "supported": {"types": {"switch.on": {}, "switch.off": {}, "input.toggle_on": {}}},
        },
    )

    porch = DeviceInventory(
        id="shelly1pm-porch",
        ip="192.168.1.12",
        gen=1,
        model="SHSW-PM",
        name="Porch",
        fw_version="20230913-112003/v1.14.0",
        profile="relay",
        raw_info={"type": "SHSW-PM", "mac": "A4CF12F45B12", "auth": False,
                  "fw": "20230913-112003/v1.14.0", "num_outputs": 1},
        channels=[InventoryChannel("relay", 0, "Porch light")],
        slots=[
            # Enabled action pointing at an IP that is not in the inventory.
            _gen1_slot("shelly1pm-porch", "btn_on_url", 0, "input", "btn_on", enabled=True,
                       urls=["http://192.168.1.99/relay/0?turn=on"]),
            _gen1_slot("shelly1pm-porch", "btn_off_url", 0, "input", "btn_off", enabled=True,
                       urls=["http://192.168.1.14/relay/1?turn=off"]),
        ],
        config={"settings": _gen1_settings("Porch", "A4CF12F45B12", "relay",
                                           ["Porch light"], "192.168.1.12"),
                "actions": {}},
    )

    garage = DeviceInventory(
        id="shellyplus2pm-garage",
        ip="192.168.1.13",
        gen=3,
        model="S3SW-002P16EU",
        name="Garage",
        fw_version="1.4.4",
        profile="cover",
        raw_info={"id": "shellyplus2pm-garage", "mac": "A8032ABD7CD3", "model": "S3SW-002P16EU",
                  "gen": 3, "ver": "1.4.4", "app": "Plus2PM", "auth_en": False,
                  "profile": "cover"},
        channels=[InventoryChannel("cover", 0, "Garage door")],
        slots=[
            # Disabled self-loop: hidden by default, dashed when "Show inactive" is on.
            _hook_slot("shellyplus2pm-garage", 0, "input.toggle_on", "input", 0, "btn_on",
                       enabled=False, name="Open garage",
                       urls=["http://192.168.1.13/rpc/Cover.Open?id=0"]),
            # Enabled, but the URL is not a command pattern -> amber dotted 'unparsed' edge.
            _hook_slot("shellyplus2pm-garage", 1, "cover.stopped", "cover", 0, "roller_stop",
                       enabled=True, name="Poll hall",
                       urls=["http://192.168.1.11/status"]),
        ],
        config={"config": {**_gen2_config("Garage", "A8032ABD7CD3", "cover", []),
                           "cover:0": {"name": "Garage door"}},
                "webhooks": {}, "supported": {}},
    )

    # Offline (§9.8): two other devices still call it. For removing and replacing.
    entrance = DeviceInventory(
        id=OFFLINE_ID,
        ip="192.168.1.14",
        gen=1,
        model="SHSW-25",
        name="Entrance",
        fw_version="20230913-112003/v1.14.0",
        profile="relay",
        raw_info={"type": "SHSW-25", "mac": "A4CF12F45B14", "auth": False,
                  "fw": "20230913-112003/v1.14.0", "num_outputs": 2},
        channels=[
            InventoryChannel("relay", 0, "Entrance light"),
            InventoryChannel("relay", 1, "Doorstep"),
        ],
        slots=[
            _gen1_slot(OFFLINE_ID, "btn_on_url", 0, "input", "btn_on", enabled=True,
                       urls=["http://192.168.1.11/relay/0?turn=on"]),
        ],
        config={"settings": _gen1_settings("Entrance", "A4CF12F45B14", "relay",
                                           ["Entrance light", "Doorstep"], "192.168.1.14"),
                "actions": {"btn_on_url": [{"index": 0, "enabled": True,
                                            "urls": ["http://192.168.1.11/relay/0?turn=on"]}]}},
    )

    # Something for a Gen1 → Gen2/3 replacement to translate, and one thing it cannot (§9.8).
    entrance.config["settings"]["led_status_disable"] = True
    entrance.config["settings"]["relays"][1].update(schedule=True, schedule_rules=["0000bss-0123456-on"])

    # Fresh out of the box (§9.8): no name, no action. Something to replace with.
    events = [("switch.on", "relay", "out_on"), ("switch.off", "relay", "out_off"),
              ("input.toggle_on", "input", "btn_on"), ("input.toggle_off", "input", "btn_off"),
              ("input.button_push", "input", "shortpush"), ("input.button_longpush", "input", "longpush"),
              ("input.button_doublepush", "input", "double_shortpush"),
              ("input.button_triplepush", "input", "triple_shortpush")]
    spare = DeviceInventory(
        id="shellyplus2pm-new",
        ip="192.168.1.15",
        gen=2,
        model="SNSW-102P16EU",
        name=None,
        fw_version="1.7.6",
        profile="switch",
        raw_info={"id": "shellyplus2pm-new", "mac": "A8032ABD7CF5", "model": "SNSW-102P16EU",
                  "gen": 2, "ver": "1.7.6", "app": "Plus2PM", "auth_en": False, "profile": "switch"},
        channels=[InventoryChannel("relay", 0), InventoryChannel("relay", 1)],
        slots=_synthetic("shellyplus2pm-new", [(native, source, cid, event) for native, source, event
                                               in events for cid in (0, 1)]),
        config={"config": _gen2_config(None, "A8032ABD7CF5", "switch", ["", ""]),
                "webhooks": {}, "supported": {"types": {native: {} for native, _, _ in events}},
                "schedules": [], "scripts": [], "kvs": {}},
    )

    devices = [livingroom, blinds, blinds2, hall, porch, garage, entrance, spare]
    for device in devices:
        _describe_actions(device)
    return devices


def _describe_actions(device: DeviceInventory) -> None:
    """Put the slots into the saved configuration too, in the shape a real device reports."""
    if device.gen >= 2:
        device.config["webhooks"] = {
            "hooks": [
                {"id": hook_id_of(slot.id), "cid": slot.source_idx, "event": slot.native_key,
                 "enable": slot.enabled, "name": slot.name, "urls": list(slot.urls),
                 "ssl_ca": "ca.pem", "condition": None, "repeat_period": 0}
                for slot in device.slots
                if hook_id_of(slot.id) is not None
            ]
        }
        return
    count = 2 if device.model == "SHSW-25" else 1
    names = [f"{name}_url" for name in ("btn_on", "btn_off", "longpush", "shortpush", "out_on", "out_off")]
    actions = {name: [{"index": idx, "enabled": False, "urls": []} for idx in range(count)] for name in names}
    if device.model == "SHSW-25":
        for name in ("roller_open_url", "roller_close_url", "roller_stop_url"):
            actions[name] = [{"index": 0, "enabled": False, "urls": []}]
    for slot in device.slots:
        actions[slot.native_key][slot.source_idx] = {
            "index": slot.source_idx, "enabled": slot.enabled, "urls": list(slot.urls)
        }
    device.config["actions"] = actions


OFFLINE_ID = "shelly25-entrance"
LONG_AGO = "2026-01-01T00:00:00+00:00"


async def seed_demo(db: Database, *, scan: bool = False) -> list[str]:
    """Seed the fixture network into the DB. Returns the ids of what is online.

    A scan cannot find a device that is off, so once the offline one has been
    removed only a restart of the demo brings it back.
    """
    from .discovery import store_inventory

    devices = fixtures()
    ids = [device.id for device in devices]
    placeholders = ",".join("?" for _ in ids)
    await db.execute(f"DELETE FROM devices WHERE id NOT IN ({placeholders})", ids)
    settled: set[str] = set()
    if scan:
        # A finished replacement stays as it is: the old device is gone, the new
        # one keeps what was copied. A restart starts the demo over.
        for row in await db.fetchall("SELECT id, replaced_by FROM devices WHERE status = 'replaced'"):
            settled |= {row["id"], row["replaced_by"]}
        pairs = await db.fetchall("SELECT old_ip, new_ip FROM replacements WHERE state IN ('done', 'partial')")
        settled |= {device.id for device in devices if any(_calls(device, pair["old_ip"]) for pair in pairs)}
    else:
        await db.execute("DELETE FROM replacements")
        await db.execute("DELETE FROM device_addresses")
        await db.execute("DELETE FROM link_confirmations")
    for device in devices:
        if device.id in settled:
            continue
        if device.id == OFFLINE_ID:
            known = await db.fetchone("SELECT 1 AS x FROM devices WHERE id = ?", (OFFLINE_ID,))
            if known is None and scan:
                continue
        await store_inventory(db, device)
    await db.execute("UPDATE devices SET online = 0 WHERE id = ?", (OFFLINE_ID,))
    if not scan:
        # Two links to repair (§9.4): the hall moved away from the address the porch
        # calls, and the kitchen blinds got one that the garage had before.
        await db.executemany(
            "INSERT INTO device_addresses (device_id, ip, first_seen, last_seen) VALUES (?, ?, ?, ?)",
            [("shellyplus1-hall", "192.168.1.99", LONG_AGO, LONG_AGO),
             ("shellyplus2pm-garage", "192.168.1.21", LONG_AGO, LONG_AGO)],
        )
    gone = {row["id"] for row in await db.fetchall("SELECT id FROM devices WHERE status = 'replaced'")}
    return [device_id for device_id in ids if device_id != OFFLINE_ID and device_id not in gone]


def _calls(device: DeviceInventory, ip: str | None) -> bool:
    return bool(ip) and any(host_of(url) == ip for slot in device.slots for url in slot.urls)
