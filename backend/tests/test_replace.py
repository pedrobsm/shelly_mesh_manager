"""Replacing a device by one of the same family, and undoing it (SPEC §9.3, §9.10 step 4.2)."""

from __future__ import annotations

import copy
import json
import logging

import httpx
import pytest

from app import replace
from app.demo_fixtures import OFFLINE_ID
from app.discovery import known_addresses
from app.demo_lan import RpcFailure, SimulatedLan, load_lan

from test_bulk import apply, by_id, client, lan  # noqa: F401 - fixtures and helpers

HALL, HALL_IP = "shellyplus1-hall", "192.168.1.11"
NEW, NEW_IP = "shellyplus2pm-new", "192.168.1.15"
LIVING, GARAGE = "shelly25-livingroom", "shellyplus2pm-garage"
BLINDS2, BLINDS2_IP = "shelly25-blinds2", "192.168.1.21"
SECRET = "hunter2-s3cret"
CODE = "let password = 'code-s3cret'; print('Sótão');" * 60


class Lan(SimulatedLan):
    """The simulated network with things that can go wrong."""

    def __init__(self, devices):
        super().__init__(devices)
        self.squatters: set[str] = set()
        self.refuse: dict[str, str] = {}  # a method or page → what the device says
        self.deaf: set[str] = set()  # answers fine and stores nothing
        self.lost = False  # an address change that ends nowhere near
        self.dies_on: str | None = None

    async def occupied(self, ip):
        return ip in self.squatters or await super().occupied(ip)

    def move(self, device, ip):
        super().move(device, "192.168.1.200" if self.lost else ip)

    def wrote(self, device, what, value):
        super().wrote(device, what, value)
        if what == self.dies_on:
            del self.devices[device.ip]
            raise httpx.ReadTimeout("")
        if what in self.refuse:
            raise RpcFailure(-103, self.refuse[what])

    def rpc(self, device, method, params):
        if method in self.deaf:
            return {}
        return super().rpc(device, method, params)


@pytest.fixture
def net(client, monkeypatch) -> Lan:  # noqa: F811
    for name in ("RESTART_GRACE_S", "TURN_GRACE_S", "RESTART_POLL_S", "DETECT_POLL_S", "ADDRESS_POLL_S"):
        monkeypatch.setattr(replace, name, 0.01)
    for name in ("RESTART_WAIT_S", "LOCATION_WAIT_S", "ADDRESS_WAIT_S"):
        monkeypatch.setattr(replace, name, 0.05)
    hall = client.portal.call(load_lan, client.app.state.db, Lan)
    device = hall.devices[HALL_IP]
    device.config["wifi"]["sta"].update(
        ipv4mode="static", ip=HALL_IP, netmask="255.255.255.0", gw="192.168.1.1", nameserver="192.168.1.1"
    )
    device.config["switch:0"].update(in_mode="momentary", initial_state="off", auto_off=True, auto_off_delay=5.0)
    device.config["input:0"]["type"] = "button"
    device.config["sys"]["future"] = {"field": 7}
    device.schedules = [
        {"id": 4, "enable": True, "timespec": "0 0 0 * * *",
         "calls": [{"method": "Script.Start", "params": {"id": 3}, "origin": "x"}]}
    ]
    device.scripts = [{"id": 3, "name": "scene", "enable": True, "running": True, "code": CODE}]
    device.kvs = {"token": SECRET, "count": 4, "url": f"http://{HALL_IP}/x"}
    device.hooks.append({"id": 2, "cid": 0, "enable": False, "event": "input.toggle_on", "name": None,
                         "ssl_ca": "ca.pem", "condition": None, "repeat_period": 0,
                         "urls": [f"http://me:{SECRET}@{HALL_IP}/rpc/Switch.Toggle?id=0"]})
    hall.devices[NEW_IP].kvs = {"leftover": 1}
    client.app.state.replace.lan = hall
    refresh(client, hall, HALL_IP, NEW_IP)
    hall.writes.clear()
    return hall


def refresh(client, net, *ips):  # noqa: F811
    """What a scan does: read these devices and store what they say."""
    manager = client.app.state.replace

    async def read():
        connection, _ = await manager._connect()
        async with connection:
            for ip in ips:
                row = await manager.db.fetchone("SELECT * FROM devices WHERE ip = ?", (ip,))
                await manager._store(await (await manager._io(connection, await manager._unit(row))).read())

    client.portal.call(read)


def rows(client, sql, *params):  # noqa: F811
    return [dict(row) for row in client.portal.call(client.app.state.db.fetchall, sql, params)]


def unplug(client, net, ip):  # noqa: F811
    gone = net.devices.pop(ip)
    client.portal.call(client.app.state.db.execute, "UPDATE devices SET online = 0 WHERE ip = ?", (ip,))
    return gone


def ask(client, old=HALL, new=NEW, address="keep", **more):  # noqa: F811
    return client.post("/api/replace/plan", json={"old_id": old, "new_id": new, "address": address, **more})


def planned(client, **more) -> dict:  # noqa: F811
    response = ask(client, **more)
    assert response.status_code == 200, response.text
    return response.json()


def state_of(device) -> dict:
    """Everything a device stores, without the ids it hands out itself."""
    strip = lambda items: [{k: v for k, v in item.items() if k not in ("id", "running")} for item in items]  # noqa: E731
    return copy.deepcopy({
        "config": device.config, "actions": device.actions, "hooks": strip(device.hooks), "kvs": device.kvs,
        "schedules": strip(device.schedules), "scripts": strip(device.scripts),
    })


def keys(device: dict) -> set[str]:
    return {change["key"] for change in device["changes"]}


def results(job: dict) -> set[str]:
    return {change["result"] for device in job["devices"] for change in device["changes"]}


def record(client) -> dict:  # noqa: F811
    return client.get("/api/replacements").json()[0]


# --- the preview ---------------------------------------------------------------


def test_the_preview_writes_nothing_and_says_what_is_left_out(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    plan = planned(client)
    assert net.writes == []
    new = by_id(plan)[NEW]
    assert {"set:sys.device.name", "set:switch:0.in_mode", "script:scene", "kvs:token", "kvs:leftover",
            "schedule:0", "action:switch.off:0:0", "action:input.toggle_on:0:0"} <= keys(new)
    assert [(item["label"], item["reason"]) for item in new["skipped"]] == [
        ("future.field", "this app does not know the setting")
    ]
    # The copied value that holds the old address is named, never edited.
    assert any("stored value 'url' contains 192.168.1.11" in text for text in new["warnings"])
    assert plan["replacement"]["overwrites"] is False and plan["replacement"]["id"] is None
    # The device that calls it and is offline is listed; it cannot be changed.
    callers = by_id(plan)
    assert set(callers) == {NEW, LIVING, GARAGE, OFFLINE_ID}
    assert "offline" in callers[OFFLINE_ID]["error"]


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"old": NEW, "new": LIVING}, 422, "other_generation"),
        ({"old": HALL, "new": HALL}, 422, "same_device"),
        ({"old": LIVING, "new": OFFLINE_ID}, 409, "device_offline"),
        ({"old": "nope"}, 404, "not_found"),
        ({"snapshot_id": "nope"}, 404, "no_snapshot"),
        ({"old": GARAGE, "address": "takeover"}, 409, "no_static_address"),
        ({"address": "takeover"}, 409, "address_in_use"),  # the old one still answers
    ],
)
def test_what_does_not_fit_is_refused(client, net, body, status, code):  # noqa: F811
    response = ask(client, **body)
    assert (response.status_code, response.json()["error"]) == (status, code)
    assert net.writes == []


def test_an_address_of_another_network_is_not_taken(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    snapshot = rows(client, "SELECT id, config FROM config_snapshots WHERE device_id = ? ORDER BY rowid DESC LIMIT 1", HALL)[0]

    def with_sta(**changes):
        config = json.loads(snapshot["config"])
        config["config"]["wifi"]["sta"].update(changes)
        client.portal.call(client.app.state.db.execute, "UPDATE config_snapshots SET config = ? WHERE id = ?",
                           (json.dumps(config), snapshot["id"]))

    for changes, code in (({"ip": "10.0.0.4"}, "other_subnet"), ({"gw": "10.0.0.1", "ip": HALL_IP}, "bad_gateway")):
        with_sta(**changes)
        assert ask(client, address="takeover").json()["error"] == code


# --- keeping the new address -----------------------------------------------------


def test_replace_keep_the_new_address_and_roll_back(client, net):  # noqa: F811
    old = unplug(client, net, HALL_IP)
    before = {ip: state_of(device) for ip, device in net.devices.items()}
    client.put("/api/layout", json=[{"node_id": HALL, "x": 11, "y": 12}, {"node_id": NEW, "x": 1, "y": 2}])

    job = apply(client, planned(client))
    assert results(job) == {"verified"}, job
    new = net.devices[NEW_IP]
    assert new.config["switch:0"]["in_mode"] == "momentary" and new.config["sys"]["device"]["name"] == "Hall"
    assert new.scripts[0]["code"] == CODE and new.scripts[0]["running"] is True
    assert new.schedules[0]["calls"][0]["params"] == {"id": new.scripts[0]["id"]}  # follows the script
    assert new.kvs == old.kvs
    # Its own action that called the old device calls itself now; only the host changed.
    assert new.hooks[1]["urls"] == [f"http://me:{SECRET}@{NEW_IP}/rpc/Switch.Toggle?id=0"]
    assert new.hooks[1]["enable"] is False
    assert net.devices["192.168.1.10"].actions["btn_on_url"][0]["urls"] == [f"http://{NEW_IP}/relay/0?turn=on"]
    # Even a URL the resolver cannot parse is carried over.
    assert net.devices["192.168.1.13"].hooks[1]["urls"] == [f"http://{NEW_IP}/status"]

    # The offline caller could not be changed, so the work is not finished.
    assert job["replacement"]["state"] == "partial"
    devices = {device["id"]: device for device in client.get("/api/devices").json()}
    assert (devices[HALL]["status"], devices[HALL]["replaced_by"]) == ("replaced", NEW)
    graph = client.get("/api/graph").json()
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert HALL not in nodes and nodes[NEW]["position"] == {"x": 11, "y": 12}
    assert HALL in {node["id"] for node in client.get("/api/graph?replaced=1").json()["nodes"]}
    # What still calls the old address is broken, and shows as such.
    red = [edge for edge in graph["edges"] if edge["source"] == OFFLINE_ID]
    assert [edge["status"] for edge in red] == ["dangling"]

    named = {device["id"]: device["name"] for device in client.get("/api/devices").json()}
    assert named[NEW] == "Hall"
    restart_app(client)
    back = client.post(f"/api/replacements/{record(client)['id']}/rollback").json()
    job = apply(client, back)
    assert results(job) == {"verified"}, job
    assert job["replacement"]["state"] == "rolled_back"
    assert {ip: state_of(device) for ip, device in net.devices.items()} == before
    nodes = {node["id"]: node for node in client.get("/api/graph").json()["nodes"]}
    assert nodes[HALL]["position"] == {"x": 11, "y": 12} and nodes[NEW]["position"] == {"x": 1, "y": 2}
    assert record(client)["can_roll_back"] is False
    # A name that was cleared on the device is cleared here too.
    assert client.get(f"/api/devices/{NEW}").json()["name"] is None


def test_the_demo_shows_every_action_of_a_device_it_copies(client):  # noqa: F811
    """Without the simulated network of the other tests: what the demo itself says (#74)."""
    demo = client.portal.call(load_lan, client.app.state.db, Lan)
    client.app.state.replace.lan = demo
    copied = by_id(planned(client, old=LIVING, new=BLINDS2))[BLINDS2]
    assert {"action:btn_on_url:0:0", "action:btn_off_url:0:0", "action:out_off_url:0:0"} <= keys(copied)
    roller = by_id(planned(client, old=GARAGE, new=NEW))[NEW]
    said = keys(roller) | {item["key"] for item in roller["skipped"]}
    assert len([key for key in said if key.startswith("action:")]) == 2
    job = apply(client, planned(client, old=GARAGE, new=NEW))
    assert results(job) == {"verified"} and job["replacement"]["state"] == "done", job


def restart_app(client):  # noqa: F811
    """Lose everything that is only in memory, as a restart does."""
    client.app.state.bulk.plans.clear()
    client.app.state.bulk.jobs.clear()
    client.portal.call(client.app.state.replace.close_interrupted)


# --- taking over the address -----------------------------------------------------


def test_take_over_the_address_and_roll_back(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    before = {device.mac: state_of(device) for device in net.devices.values()}
    net.devices[NEW_IP].info["dhcp_ip"] = NEW_IP
    plan = planned(client, address="takeover")
    assert plan["replacement"]["target_ip"] == HALL_IP
    assert len(plan["devices"]) == 1  # nobody else has to change
    assert plan["devices"][0]["changes"][-1]["key"] == "address"  # the last write

    job = apply(client, plan)
    assert results(job) == {"verified"} and job["replacement"]["state"] == "done"
    assert net.devices[HALL_IP].mac == "A8032ABD7CF5" and NEW_IP not in net.devices
    assert net.writes[-1][1] == "Wifi.SetConfig"
    devices = {device["id"]: device for device in client.get("/api/devices").json()}
    assert devices[NEW]["ip"] == HALL_IP and devices[HALL]["ip"].startswith("unassigned:")
    edges = {edge["source"]: edge for edge in client.get("/api/graph").json()["edges"] if edge["target"] == NEW}
    assert edges[LIVING]["status"] == "ok"

    restart_app(client)
    job = apply(client, client.post(f"/api/replacements/{record(client)['id']}/rollback").json())
    assert job["replacement"]["state"] == "rolled_back", job
    assert {device.mac: state_of(device) for device in net.devices.values()} == before
    devices = {device["id"]: device for device in client.get("/api/devices").json()}
    assert (devices[HALL]["status"], devices[HALL]["ip"], devices[NEW]["ip"]) == ("active", HALL_IP, NEW_IP)


def test_a_gen1_takes_over_with_another_mode(client, net):  # noqa: F811
    net.devices[BLINDS2_IP].actions["btn_on_url"] = [{"index": 0, "urls": [], "enabled": False}]
    before = state_of(net.devices[BLINDS2_IP])
    plan = planned(client, old=OFFLINE_ID, new=BLINDS2, address="takeover")
    assert plan["replacement"]["overwrites"] is True
    assert plan["devices"][0]["changes"][0]["key"] == "mode"
    job = apply(client, plan)
    assert job["replacement"]["state"] == "done", job
    new = net.devices["192.168.1.14"]
    assert (new.config["mode"], new.config["name"]) == ("relay", "Entrance")
    assert [relay["name"] for relay in new.config["relays"]] == ["Entrance light", "Doorstep"]
    assert new.actions["btn_on_url"][0]["urls"] == ["http://192.168.1.11/relay/0?turn=on"]

    job = apply(client, client.post(f"/api/replacements/{record(client)['id']}/rollback").json())
    assert job["replacement"]["state"] == "rolled_back", job
    after = state_of(net.devices[BLINDS2_IP])
    # The relays had no name, and a Gen1 cannot be given an empty one: said, not hidden.
    assert {item["key"] for item in by_id(job)[BLINDS2]["skipped"]} == {"set:relays.0.name", "set:relays.1.name"}
    for relay in (*before["config"]["relays"], *after["config"]["relays"]):
        relay.pop("name")
    assert after == before


def test_an_address_taken_since_the_preview_is_left_alone(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    plan = planned(client, address="takeover")
    net.squatters.add(HALL_IP)
    job = apply(client, plan)
    address = job["devices"][0]["changes"][-1]
    assert address["result"] == "not_written" and "something answers" in address["detail"]
    assert not any(what == "Wifi.SetConfig" for _, what, _ in net.writes)
    assert job["replacement"]["state"] == "failed"
    assert client.get(f"/api/devices/{HALL}").json()["status"] == "active"

    net.squatters.clear()  # run again: only the address is left
    again = planned(client, address="takeover")
    assert keys(again["devices"][0]) == {"address"}
    assert apply(client, again)["replacement"]["state"] == "done"
    assert len(client.get("/api/replacements").json()) == 1  # one record, with the first snapshot


def test_a_device_that_lands_elsewhere_is_found_and_reported(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    plan = planned(client, address="takeover")
    net.lost = True
    job = apply(client, plan)
    assert "answers at 192.168.1.200, not at 192.168.1.11" in job["devices"][0]["error"]
    assert job["replacement"]["state"] == "failed"
    assert client.get(f"/api/devices/{NEW}").json()["ip"] == "192.168.1.200"


# --- when something goes wrong -----------------------------------------------------


def test_a_failure_on_the_new_device_touches_no_other(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    others = {ip: state_of(device) for ip, device in net.devices.items() if ip != NEW_IP}
    net.refuse["Schedule.Create"] = "no room"
    job = apply(client, planned(client))
    assert "no room" in by_id(job)[NEW]["error"] and job["replacement"]["state"] == "failed"
    assert {ip for ip, _, _ in net.writes} == {NEW_IP}
    assert {ip: state_of(device) for ip, device in net.devices.items() if ip != NEW_IP} == others
    assert client.get(f"/api/devices/{HALL}").json()["status"] == "active"

    # Running it again continues: only what is missing is left.
    net.refuse.clear()
    again = planned(client)
    assert keys(by_id(again)[NEW]) == {"schedule:0"}
    job = apply(client, again)
    assert results(job) == {"verified"} and job["replacement"]["state"] == "partial"
    # And the state to go back to is still the one from before the first attempt.
    assert len(client.get("/api/replacements").json()) == 1
    job = apply(client, client.post(f"/api/replacements/{record(client)['id']}/rollback").json())
    assert net.devices[NEW_IP].config["sys"]["device"]["name"] is None
    assert net.devices[NEW_IP].kvs == {"leftover": 1} and net.devices[NEW_IP].hooks == []


def test_what_a_device_refuses_can_be_left_out(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    net.refuse["Schedule.Create"] = "no room"
    job = apply(client, planned(client))
    failed = [change["key"] for change in by_id(job)[NEW]["changes"] if change["result"] == "failed"]
    assert failed == ["schedule:0"]
    plan = planned(client, accept=failed)
    assert ("schedule:0", "left out by you") in [(s["key"], s["reason"]) for s in by_id(plan)[NEW]["skipped"]]
    job = apply(client, plan)
    assert job["replacement"]["state"] == "partial"  # only the offline caller is missing
    assert client.get(f"/api/devices/{HALL}").json()["status"] == "replaced"


def test_one_bad_setting_does_not_hide_the_others(client, net):  # noqa: F811
    """A request refused as a whole is sent again piece by piece."""
    unplug(client, net, HALL_IP)
    real = net._set_config

    def picky(device, component, params):
        if "auto_off_delay" in params["config"]:
            raise RpcFailure(-103, "Invalid argument 'auto_off_delay'")
        return real(device, component, params)

    net._set_config = picky
    job = apply(client, planned(client))
    bad = {change["key"]: change["detail"] for change in by_id(job)[NEW]["changes"] if change["result"] == "failed"}
    assert list(bad) == ["set:switch:0.auto_off_delay"] and "auto_off_delay" in bad["set:switch:0.auto_off_delay"]
    assert net.devices[NEW_IP].config["switch:0"]["in_mode"] == "momentary"


def test_a_write_that_does_not_stick_is_a_failure(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    net.deaf.add("KVS.Set")
    job = apply(client, planned(client))
    change = next(c for c in by_id(job)[NEW]["changes"] if c["key"] == "kvs:token")
    assert (change["result"], change["detail"]) == ("failed", "the device did not store the value")
    assert {ip for ip, _, _ in net.writes} == {NEW_IP}


def test_a_device_that_dies_half_way(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    net.dies_on = "Webhook.Create"
    job = apply(client, planned(client))
    assert job["replacement"]["state"] == "failed" and "verified" not in results(job)
    assert {ip for ip, _, _ in net.writes} == {NEW_IP}
    # The other devices can still be rolled back; the dead one says why it is not.
    back = client.post(f"/api/replacements/{record(client)['id']}/rollback").json()
    assert "not rolled back" in by_id(back)[NEW]["error"]


def test_a_new_device_changed_since_the_preview_is_refused(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    plan = planned(client)
    net.devices[NEW_IP].config["switch:1"]["auto_on"] = True
    job = apply(client, plan)
    assert "changed since the preview" in by_id(job)[NEW]["error"]
    assert net.writes == [] and client.get("/api/replacements").json() == []


def test_an_action_changed_since_the_preview_is_not_overwritten(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    plan = planned(client)
    mine = [f"http://{HALL_IP}/relay/0?turn=off"]
    net.devices["192.168.1.10"].actions["btn_on_url"][0]["urls"] = list(mine)
    job = by_id(apply(client, plan))
    assert job[LIVING]["changes"][0]["result"] == "not_written" and job[GARAGE]["state"] == "ok"
    assert net.devices["192.168.1.10"].actions["btn_on_url"][0]["urls"] == mine


def test_a_channel_the_new_device_lacks_is_listed_with_its_users(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    net.devices[NEW_IP].config = {
        key: value for key, value in net.devices[NEW_IP].config.items() if not key.startswith(("switch:", "input:"))
    }
    refresh(client, net, NEW_IP)
    skipped = {item["key"]: item for item in by_id(planned(client))[NEW]["skipped"]}
    assert skipped["part:switch:0"]["reason"].startswith("the new device does not have it; used by Entrance")
    assert "Living room · SW1 · button on" in skipped["part:switch:0"]["reason"]
    assert skipped["action:switch.off:0:0"]["reason"] == "the new device has no Relay 0"


def test_a_replaced_device_that_answers_is_a_normal_one_again(client, net):  # noqa: F811
    old = unplug(client, net, HALL_IP)
    apply(client, planned(client))
    assert HALL_IP not in client.portal.call(known_addresses, client.app.state.db)
    net.devices[HALL_IP] = old
    refresh(client, net, HALL_IP)
    device = client.get(f"/api/devices/{HALL}").json()
    assert (device["status"], device["replaced_by"], device["online"]) == ("active", None, True)


# --- secrets -----------------------------------------------------------------------


def test_no_secret_gets_out(client, net, caplog):  # noqa: F811
    net.devices[HALL_IP].config["mqtt"]["user"] = "me"
    refresh(client, net, HALL_IP)
    unplug(client, net, HALL_IP)
    client.portal.call(client.app.state.db.execute, "INSERT INTO credentials VALUES (?, 'admin', 'dev-s3cret')", (NEW,))
    net.refuse["KVS.Set"] = f"cannot store {SECRET}"
    said = []
    with caplog.at_level(logging.DEBUG, logger="app"):
        for refused in (True, False):
            if not refused:
                net.refuse.clear()
            plan = planned(client, mqtt_pass="mqtt-s3cret")
            job = apply(client, plan)
            said += [json.dumps(plan), json.dumps(job)]
        said.append(json.dumps(client.post(f"/api/replacements/{record(client)['id']}/rollback").json()))
    assert net.devices[NEW_IP].mqtt_pass == "mqtt-s3cret"
    said.append(json.dumps(client.get(f"/api/devices/{HALL}/snapshots").json()))
    said.append(client.get("/api/replacements").text)
    said.append(json.dumps(rows(client, "SELECT * FROM audit_log")))
    said.append(json.dumps(rows(client, "SELECT * FROM replacements")))
    said.append(caplog.text)
    said.append(repr(client.app.state.bulk.jobs))
    for text in said:
        assert "s3cret" not in text
    assert "***@" in said[0]


def test_a_refused_mqtt_password_is_a_failure(client, net):  # noqa: F811
    net.devices[HALL_IP].config["mqtt"]["user"] = "me"
    refresh(client, net, HALL_IP)
    unplug(client, net, HALL_IP)
    real = net._set_config

    def picky(device, component, params):
        if "pass" in params["config"]:
            raise RpcFailure(-103, "Invalid argument 'pass': too long")
        return real(device, component, params)

    net._set_config = picky
    job = apply(client, planned(client, mqtt_pass="mqtt-s3cret"))
    change = next(c for c in by_id(job)[NEW]["changes"] if c["key"] == "set:mqtt.pass")
    assert change["result"] == "failed" and "too long" in change["detail"]
    assert job["replacement"]["state"] == "failed" and {ip for ip, _, _ in net.writes} == {NEW_IP}


def test_an_mqtt_password_without_a_user_is_left_out(client, net):  # noqa: F811
    unplug(client, net, HALL_IP)
    new = by_id(planned(client, mqtt_pass="mqtt-s3cret"))[NEW]
    assert "set:mqtt.pass" not in keys(new)
    assert "set:mqtt.pass" in {item["key"] for item in new["skipped"]}


def test_snapshots_are_described_not_shown(client, net):  # noqa: F811
    net.devices[HALL_IP].config["switch:0"]["auto_off_delay"] = 9.0
    refresh(client, net, HALL_IP)
    found = client.get(f"/api/devices/{HALL}/snapshots").json()
    assert found[0]["summary"] == [] and found[0]["static_ip"] == HALL_IP
    assert found[1]["summary"] == ["Relay 0 · Auto-off (auto_off_delay)"]


def test_the_report_asks_to_switch_off_the_new_devices_access_point(client, net):  # noqa: F811
    net.devices[HALL_IP].config["wifi"]["ap"] = {"enable": False, "is_open": False}
    refresh(client, net, HALL_IP)
    assert not [text for text in planned(client)["replacement"]["todo"] if "access point" in text]
    net.devices[NEW_IP].config["wifi"]["ap"] = {"enable": True, "is_open": True}
    assert [text for text in planned(client)["replacement"]["todo"] if "access point" in text]


# --- Gen1 → Gen2/3 (step 4.3) --------------------------------------------------------

ENTRANCE_IP, PORCH_IP, LIVING_IP = "192.168.1.14", "192.168.1.12", "192.168.1.10"


def test_a_gen1_is_replaced_by_a_gen2_and_back(client, net):  # noqa: F811
    """The whole way with the address kept: translated, callers rebuilt, and undone byte for byte."""
    net.devices[PORCH_IP].actions["btn_off_url"][0]["urls"] = [
        f"http://{ENTRANCE_IP}/relay/1?turn=off&timer=5", f"http://{ENTRANCE_IP}/status"]
    before = {ip: state_of(device) for ip, device in net.devices.items()}
    plan = planned(client, old=OFFLINE_ID)
    new = by_id(plan)[NEW]
    assert {"set:sys.device.name", "set:switch:0.name", "set:switch:1.initial_state",
            "action:input.toggle_on:0:0", "schedule:0"} <= keys(new)
    assert "mode" not in keys(new)
    assert {item["label"] for item in new["skipped"]} == {
        "LED (led_status_disable True)", "Detect time zone and location"}
    assert any("Home Assistant" in text and "different one" in text for text in new["warnings"])
    # A URL without an equivalent is listed at the device that has it.
    assert [item["reason"] for item in by_id(plan)["shelly1pm-porch"]["skipped"]] == [
        "the app cannot tell what it does; build it again"]

    job = apply(client, plan)
    assert results(job) == {"verified"} and job["replacement"]["state"] == "done", job
    fresh = net.devices[NEW_IP]
    assert fresh.hooks[0]["event"] == "input.toggle_on" and fresh.hooks[0]["urls"] == [f"http://{HALL_IP}/relay/0?turn=on"]
    assert fresh.schedules[0]["timespec"] == "@sunset * * SUN,MON,TUE,WED,THU,FRI,SAT"
    assert fresh.schedules[0]["calls"] == [{"method": "Switch.Set", "params": {"id": 1, "on": True}}]
    assert net.devices[LIVING_IP].actions["btn_off_url"][0]["urls"] == [f"http://{NEW_IP}/rpc/Switch.Set?id=0&on=false"]
    assert net.devices[PORCH_IP].actions["btn_off_url"][0]["urls"] == [
        f"http://{NEW_IP}/rpc/Switch.Set?id=1&on=false&toggle_after=5", f"http://{ENTRANCE_IP}/status"]
    edges = [edge for edge in client.get("/api/graph").json()["edges"] if edge["target"] == NEW]
    assert {edge["status"] for edge in edges} == {"ok"}

    restart_app(client)
    job = apply(client, client.post(f"/api/replacements/{record(client)['id']}/rollback").json())
    assert job["replacement"]["state"] == "rolled_back" and results(job) == {"verified"}, job
    assert {ip: state_of(device) for ip, device in net.devices.items()} == before


def test_a_gen2_at_the_address_of_a_gen1(client, net):  # noqa: F811
    net.devices[PORCH_IP].actions["btn_off_url"][0]["urls"] = [f"http://{ENTRANCE_IP}/status"]
    refresh(client, net, PORCH_IP)
    plan = planned(client, old=OFFLINE_ID, address="takeover")
    assert len(plan["devices"]) == 1
    warned = [text for text in plan["devices"][0]["warnings"] if "does not answer" in text]
    assert len(warned) == 1 and warned[0].startswith("Porch · SW1 · button off calls http://192.168.1.14/status")
    job = apply(client, plan)
    assert job["replacement"]["state"] == "done" and net.devices[ENTRANCE_IP].mac == "A8032ABD7CF5", job
    # The Gen1 URL of the living room still reaches a relay.
    edges = {edge["source"]: edge for edge in client.get("/api/graph").json()["edges"] if edge["target"] == NEW}
    assert edges[LIVING]["status"] == "ok"


@pytest.mark.parametrize("turned", [False, True])
def test_a_gen1_roller_becomes_a_cover(client, net, turned):  # noqa: F811
    """The new device changes its profile, and turning the motor round restarts it once more."""
    old = net.devices[BLINDS2_IP]
    old.config["rollers"][0]["swap"] = turned
    old.actions["roller_stop_url"][0] = {"index": 0, "enabled": True, "urls": [f"http://{BLINDS2_IP}/roller/0?go=stop"]}
    old.config["mqtt"].update(server="10.0.0.5:1883")
    refresh(client, net, BLINDS2_IP)
    before = state_of(net.devices[NEW_IP])
    plan = planned(client, old=BLINDS2)
    assert by_id(plan)[NEW]["changes"][0]["key"] == "mode"
    assert "Relay" not in json.dumps(by_id(plan)[NEW]["skipped"])
    job = apply(client, plan)
    assert job["replacement"]["state"] == "done" and results(job) == {"verified"}, job
    new = net.devices[NEW_IP]
    assert new.config["cover:0"]["maxtime_open"] == 20.0 and new.config["cover:0"]["invert_directions"] is turned
    assert [hook["urls"] for hook in new.hooks] == [[f"http://{NEW_IP}/rpc/Cover.Stop?id=0"]]
    assert any("Calibrate" in text for text in job["replacement"]["todo"])
    job = apply(client, client.post(f"/api/replacements/{record(client)['id']}/rollback").json())
    assert job["replacement"]["state"] == "rolled_back", job
    after = state_of(new)
    for idx in (0, 1):  # back in its profile, it reports limits that the fixture leaves out
        switch = f"switch:{idx}"
        after["config"][switch] = {key: after["config"][switch][key] for key in before["config"][switch]}
    assert after == before


def test_a_channel_a_gen2_lacks_is_listed_with_its_users(client, net):  # noqa: F811
    hall = net.devices[HALL_IP]
    assert "switch:1" not in hall.config
    plan = planned(client, old=OFFLINE_ID, new=HALL)
    skipped = {item["key"]: item for item in by_id(plan)[HALL]["skipped"]}
    assert "used by Porch · SW1 · button off" in skipped["part:switch:1"]["reason"]
    assert skipped["schedule:0"]["reason"] == "the new device has no Relay 1"
    assert by_id(plan)["shelly1pm-porch"]["skipped"][0]["reason"].startswith("the new device has no Relay 1")


def test_the_same_family_survives_a_motor_that_turns_round(client, net):  # noqa: F811
    """`invert_directions` restarts the device by itself; the writes after it must wait (4.2)."""
    net.devices["192.168.1.13"].config["cover:0"].update(invert_directions=True, maxtime_open=11.0)
    refresh(client, net, "192.168.1.13")
    job = apply(client, planned(client, old=GARAGE, new=NEW))
    assert job["replacement"]["state"] == "done", job
    assert net.devices[NEW_IP].config["cover:0"]["invert_directions"] is True and len(net.devices[NEW_IP].hooks) == 2


def test_a_new_device_that_cannot_list_its_events(client, net):  # noqa: F811
    """The list is unknown (#82), so nothing is refused beforehand; the device decides."""
    net.devices[NEW_IP].supported = None
    job = apply(client, planned(client, old=OFFLINE_ID))
    assert job["replacement"]["state"] == "done" and results(job) == {"verified"}, job
    assert net.devices[NEW_IP].hooks[0]["event"] == "input.toggle_on"
