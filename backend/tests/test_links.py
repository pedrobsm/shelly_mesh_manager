"""Repairing links (SPEC §9.4, §9.10 step 4.4): addresses that moved, and that changed hands."""

from __future__ import annotations

import json

import pytest

from app.demo_fixtures import OFFLINE_ID
from app.discovery import reassign_device_id, seed_addresses

from test_bulk import apply, by_id, client, lan  # noqa: F401 - fixtures and helpers
from test_replace import (  # noqa: F401
    BLINDS2, BLINDS2_IP, ENTRANCE_IP, GARAGE, HALL, HALL_IP, LIVING, LIVING_IP, NEW, NEW_IP, PORCH_IP, SECRET,
    net, planned, refresh, results, rows,
)

PORCH = "shelly1pm-porch"
EARLY, LATE = "2026-01-01T00:00:00+00:00", "2099-01-01T00:00:00+00:00"


def run(client, sql, *params):  # noqa: F811
    client.portal.call(client.app.state.db.execute, sql, params)


@pytest.fixture
def lived(client, net):  # noqa: F811
    """Start without the demo's own history, and say who lived where."""
    run(client, "DELETE FROM device_addresses WHERE first_seen = ?", EARLY)

    def add(device, ip, since=EARLY):
        run(client, "INSERT OR REPLACE INTO device_addresses VALUES (?, ?, ?, ?)", device, ip, since, since)

    return add


def move(client, net, ip, new_ip):  # noqa: F811
    """The router gives a device another address, and a scan finds it there."""
    [row] = rows(client, "SELECT id FROM devices WHERE ip = ?", ip)
    net.move(net.devices[ip], new_ip)
    run(client, "UPDATE devices SET ip = ? WHERE id = ?", new_ip, row["id"])
    refresh(client, net, new_ip)


def found(client) -> dict:  # noqa: F811
    return client.get("/api/links/repairs").json()


def urls_calling(items) -> dict:
    return {item["url_id"]: item for item in items}


def choose(*issues) -> list[dict]:
    return [{"url_id": i["url_id"], "target_device_id": i["candidates"][-1]["device_id"]} for i in issues]


def plan(client, repairs):  # noqa: F811
    return client.post("/api/links/plan", json={"repairs": repairs})


def test_every_caller_of_a_device_that_moved(client, net, lived):  # noqa: F811
    """DoD: the right proposal for every action that calls it, written only when confirmed."""
    move(client, net, HALL_IP, "192.168.1.77")
    net.writes.clear()
    issues = found(client)["broken"]
    assert {(i["device_id"], i["raw_url"]) for i in issues} == {
        (LIVING, f"http://{HALL_IP}/relay/0?turn=on"),
        (OFFLINE_ID, f"http://{HALL_IP}/relay/0?turn=on"),
        # The hall's own disabled action calls itself.
        (HALL, f"http://***@{HALL_IP}/rpc/Switch.Toggle?id=0"),
    }
    assert all(i["candidates"][0]["ip"] == "192.168.1.77" and i["reason"] == f"Hall moved from {HALL_IP} to 192.168.1.77"
               for i in issues)
    assert {i["device_id"]: i["online"] for i in issues} == {LIVING: True, OFFLINE_ID: False, HALL: True}

    response = plan(client, choose(*issues))
    assert SECRET not in response.text
    devices = by_id(response.json())
    assert devices[OFFLINE_ID]["error"] and not devices[OFFLINE_ID]["changes"]
    assert net.writes == []  # nothing yet
    job = apply(client, response.json())
    assert {d["device_id"]: d["state"] for d in job["devices"]} == {LIVING: "ok", HALL: "ok", OFFLINE_ID: "failed"}
    assert net.devices[LIVING_IP].actions["btn_on_url"][0]["urls"] == ["http://192.168.1.77/relay/0?turn=on"]
    assert net.devices["192.168.1.77"].hooks[-1]["urls"] == [f"http://me:{SECRET}@192.168.1.77/rpc/Switch.Toggle?id=0"]
    assert net.devices["192.168.1.77"].hooks[-1]["enable"] is False
    assert [i["device_id"] for i in found(client)["broken"]] == [OFFLINE_ID]
    logged = json.dumps(rows(client, "SELECT * FROM audit_log")) + json.dumps(rows(client, "SELECT * FROM link_confirmations"))
    assert SECRET not in logged


def test_a_dead_address_nobody_is_known_for(client, net, lived):  # noqa: F811
    [issue] = [i for i in found(client)["unknown"] if "192.168.1.99" in i["raw_url"]]
    assert issue["reason"] == "the app never saw a device at 192.168.1.99" and issue["candidates"] == []
    # Two devices had it: no guess.
    lived(HALL, "192.168.1.99")
    lived(LIVING, "192.168.1.99")
    [issue] = [i for i in found(client)["unknown"] if "192.168.1.99" in i["raw_url"]]
    assert "more than one device had 192.168.1.99: Hall, Living room" == issue["reason"]
    # One had it, but where it is now is not known.
    run(client, "DELETE FROM device_addresses WHERE device_id = ? AND ip = '192.168.1.99'", LIVING)
    run(client, "UPDATE devices SET ip = 'unassigned:x' WHERE id = ?", HALL)
    [issue] = [i for i in found(client)["unknown"] if "192.168.1.99" in i["raw_url"]]
    assert "its address now is not known" in issue["reason"]


def test_a_device_without_that_channel_is_no_proposal(client, net, lived):  # noqa: F811
    lived(BLINDS2, "192.168.1.99")
    [issue] = [i for i in found(client)["unknown"] if "192.168.1.99" in i["raw_url"]]
    assert issue["reason"].endswith("Blinds kitchen has no such channel")
    assert plan(client, [{"url_id": issue["url_id"], "target_device_id": BLINDS2}]).status_code == 409


def test_a_missing_channel_has_no_proposal(client, net, lived):  # noqa: F811
    net.devices[PORCH_IP].actions["btn_off_url"][0]["urls"] = [f"http://{HALL_IP}/relay/3?turn=off"]
    refresh(client, net, PORCH_IP)
    assert "Hall has no such channel" in {i["reason"] for i in found(client)["unknown"]}


def test_an_address_that_changed_hands(client, net, lived):  # noqa: F811
    """DoD: reported as suspicious with both candidates, and nothing is chosen for the user."""
    lived(GARAGE, BLINDS2_IP)
    lived(BLINDS2, BLINDS2_IP, LATE)
    listed = found(client)
    [issue] = listed["suspicious"]
    assert [(c["device_id"], c["current"], c["new_url"]) for c in issue["candidates"]] == [
        (BLINDS2, True, None), (GARAGE, False, "http://192.168.1.13/roller/0?go=stop")]
    assert issue["reason"] == f"{BLINDS2_IP} belonged to Garage before Blinds kitchen got it"
    job = apply(client, plan(client, choose(issue)).json())
    assert job["devices"][0]["state"] == "ok"
    assert net.devices["192.168.1.20"].actions["roller_stop_url"][0]["urls"] == ["http://192.168.1.13/roller/0?go=stop"]
    assert found(client)["suspicious"] == []


def test_a_url_made_after_the_change_is_not_suspicious(client, net, lived):  # noqa: F811
    lived(GARAGE, HALL_IP)
    lived(HALL, HALL_IP, "2026-06-01T00:00:00+00:00")
    config = json.dumps({"settings": {}, "actions": {}})
    for device in (LIVING, GARAGE, OFFLINE_ID):  # what they were before, without the URL
        run(client, "INSERT INTO config_snapshots (id, device_id, taken_at, config) VALUES (?, ?, ?, ?)",
            f"old-{device}", device, "2026-02-01T00:00:00+00:00", config)
    assert found(client)["suspicious"] == []


def test_a_suspicious_url_can_be_right(client, net, lived):  # noqa: F811
    lived(GARAGE, BLINDS2_IP)
    lived(BLINDS2, BLINDS2_IP, LATE)
    [issue] = found(client)["suspicious"]
    net.writes.clear()
    assert client.post("/api/links/keep", json={"url_id": issue["url_id"]}).status_code == 200
    refresh(client, net, "192.168.1.20")
    assert found(client)["suspicious"] == [] and net.writes == []
    # It changes hands once more: worth asking again.
    run(client, "UPDATE link_confirmations SET holder_id = ?", GARAGE)
    assert len(found(client)["suspicious"]) == 1
    assert client.post("/api/links/keep", json={"url_id": "nope"}).status_code == 404


def test_a_caller_that_was_offline_during_a_replacement(client, net, lived):  # noqa: F811
    """Gen1 replaced by Gen2 at its own address; one caller comes back later (§9.3 item 6)."""
    porch = net.devices.pop(PORCH_IP)
    run(client, "UPDATE devices SET online = 0 WHERE id = ?", PORCH)
    job = apply(client, planned(client, old=OFFLINE_ID))
    assert job["replacement"]["state"] == "partial"
    net.devices[PORCH_IP] = porch
    refresh(client, net, PORCH_IP)
    [issue] = [i for i in found(client)["broken"] if i["device_id"] == PORCH]
    assert issue["reason"] == f"Entrance at {ENTRANCE_IP} was replaced by Entrance"
    assert issue["candidates"][0]["new_url"] == f"http://{NEW_IP}/rpc/Switch.Set?id=1&on=false"
    apply(client, plan(client, choose(issue)).json())
    assert porch.actions["btn_off_url"][0]["urls"] == [f"http://{NEW_IP}/rpc/Switch.Set?id=1&on=false"]
    assert not [i for i in found(client)["broken"] if i["device_id"] == PORCH]


def test_an_address_taken_over_by_a_replacement_is_not_suspicious(client, net, lived):  # noqa: F811
    job = apply(client, planned(client, old=OFFLINE_ID, address="takeover"))
    assert job["replacement"]["state"] == "done"
    assert not [i for kind in found(client).values() for i in kind if ENTRANCE_IP in i["raw_url"]]


def test_changed_meanwhile(client, net, lived):  # noqa: F811
    lived(HALL, "192.168.1.99")
    [issue] = [i for i in found(client)["broken"] if i["device_id"] == PORCH]
    mine = net.devices[PORCH_IP].actions["btn_on_url"][0]
    mine["urls"] = ["http://192.168.1.10/relay/0?turn=on"]
    [device] = plan(client, choose(issue)).json()["devices"]
    assert device["changes"] == [] and "scan again" in device["skipped"][0]["reason"]
    # Between the preview and the job.
    mine["urls"] = ["http://192.168.1.99/relay/0?turn=on"]
    ready = plan(client, choose(issue)).json()
    mine["enabled"] = False
    [device] = apply(client, ready)["devices"]
    assert device["changes"][0]["result"] == "not_written"
    # Another device at the address the history believes in.
    net.devices[HALL_IP].info["mac"] = "FFFFFFFFFFFF"
    assert plan(client, choose(issue)).json()["error"] == "wrong_device"


def test_several_urls_of_one_action(client, net, lived):  # noqa: F811
    lived(HALL, "192.168.1.99")
    slot = net.devices[PORCH_IP].actions["btn_on_url"][0]
    slot["urls"] = ["http://192.168.1.99/relay/0?turn=on&x=%20", "http://192.168.1.10/relay/0?turn=on",
                    "http://192.168.1.99/relay/0?turn=off"]
    refresh(client, net, PORCH_IP)
    issues = [i for i in found(client)["broken"] if i["device_id"] == PORCH]
    assert len(issues) == 2
    ready = plan(client, choose(*issues)).json()
    assert len(ready["devices"][0]["changes"]) == 1
    apply(client, ready)
    assert slot["urls"] == [f"http://{HALL_IP}/relay/0?turn=on&x=%20", "http://192.168.1.10/relay/0?turn=on",
                            f"http://{HALL_IP}/relay/0?turn=off"]


def test_the_history(client, net, lived):  # noqa: F811
    move(client, net, HALL_IP, "192.168.1.77")
    history = "SELECT ip FROM device_addresses WHERE device_id = ? ORDER BY ip"
    assert [r["ip"] for r in rows(client, history, HALL)] == [HALL_IP, "192.168.1.77"]
    # An existing database starts with what it knows, replacements included.
    run(client, "DELETE FROM device_addresses")
    run(client, "UPDATE devices SET ip = 'unassigned:e' WHERE id = ?", OFFLINE_ID)
    run(client, "INSERT INTO replacements VALUES ('r', ?, ?, ?, 'done', 's', 'keep', ?, ?, '[]')",
        OFFLINE_ID, NEW, EARLY, ENTRANCE_IP, "192.168.1.88")
    client.portal.call(seed_addresses, client.app.state.db)
    client.portal.call(seed_addresses, client.app.state.db)
    assert [r["ip"] for r in rows(client, history, OFFLINE_ID)] == [ENTRANCE_IP]
    assert [r["ip"] for r in rows(client, history, NEW)] == [NEW_IP, "192.168.1.88"]
    # It follows a device to its proper id, and goes when the device is removed.
    client.portal.call(reassign_device_id, client.app.state.db, NEW, "shellyplus2pm-real")
    assert len(rows(client, history, "shellyplus2pm-real")) == 2
    assert client.delete(f"/api/devices/{OFFLINE_ID}").status_code == 200
    assert rows(client, history, OFFLINE_ID) == []


def test_the_demo_has_one_of_each(client):  # noqa: F811
    listed = found(client)
    [broken] = listed["broken"]
    assert broken["device_id"] == PORCH and broken["candidates"][0]["device_id"] == HALL
    assert [i["candidates"][1]["device_id"] for i in listed["suspicious"]] == [GARAGE]
    assert client.post("/api/links/plan", json={"repairs": []}).status_code == 422
