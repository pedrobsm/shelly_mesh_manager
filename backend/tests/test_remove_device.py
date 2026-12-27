"""Forgetting a device that is gone (SPEC §9.1)."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.bulk import BulkManager
from app.demo_fixtures import OFFLINE_ID

from test_api import app_module, client, live_client  # noqa: F401 - fixtures

GHOST = "unknown:192.168.1.14"


def rows(client, sql, *params):  # noqa: F811
    return client.portal.call(client.app.state.db.fetchall, sql, params)


def test_references_name_the_actions_that_call_it(client):  # noqa: F811
    callers = client.get(f"/api/devices/{OFFLINE_ID}/references").json()
    assert [(c["device_name"], c["slot_label"], c["enabled"]) for c in callers] == [
        ("Living room", "SW1 · button off", True),
        ("Porch", "SW1 · button off", True),
    ]
    assert callers[0]["raw_url"] == "http://192.168.1.14/relay/0?turn=off"
    # Its own action is not a reference, and neither is a self-loop.
    assert client.get("/api/devices/shellyplus2pm-garage/references").json() == []
    assert client.get("/api/devices/nope/references").status_code == 404


def test_removing_takes_everything_but_the_audit_log(client):  # noqa: F811
    db = client.app.state.db
    client.portal.call(
        db.execute, "INSERT INTO credentials VALUES (?, 'admin', 'hunter2')", (OFFLINE_ID,)
    )
    client.portal.call(
        db.execute,
        "INSERT INTO audit_log VALUES ('old', 'then', ?, 'slot_update', '{}', 'ok')",
        (OFFLINE_ID,),
    )
    client.put("/api/layout", json=[{"node_id": OFFLINE_ID, "x": 1, "y": 2}])

    assert client.delete(f"/api/devices/{OFFLINE_ID}").status_code == 200

    assert client.get(f"/api/devices/{OFFLINE_ID}").status_code == 404
    for table in ("channels", "action_slots", "credentials", "config_snapshots"):
        assert not rows(client, f"SELECT 1 FROM {table} WHERE device_id = ?", OFFLINE_ID), table
    assert not rows(client, "SELECT 1 FROM node_layout WHERE node_id = ?", OFFLINE_ID)
    assert not rows(client, "SELECT 1 FROM action_urls WHERE slot_id LIKE ?", f"{OFFLINE_ID}:%")

    log = rows(client, "SELECT * FROM audit_log WHERE device_id = ? ORDER BY rowid", OFFLINE_ID)
    assert [row["action"] for row in log] == ["slot_update", "device_remove"]
    payload = json.loads(log[1]["payload"])
    assert payload["name"] == "Entrance" and payload["snapshots"] == 1
    assert "hunter2" not in log[1]["payload"]


def test_the_actions_that_called_it_turn_red(client):  # noqa: F811
    client.delete(f"/api/devices/{OFFLINE_ID}")
    graph = client.get("/api/graph").json()
    broken = [e for e in graph["edges"] if e["target"] == GHOST]
    assert sorted(e["source"] for e in broken) == ["shelly1pm-porch", "shelly25-livingroom"]
    assert {e["status"] for e in broken} == {"dangling"}
    # The URLs on those devices were left alone.
    assert {e["rawUrl"] for e in broken} == {
        "http://192.168.1.14/relay/0?turn=off",
        "http://192.168.1.14/relay/1?turn=off",
    }


def test_an_online_or_unknown_device_is_refused(client):  # noqa: F811
    refused = client.delete("/api/devices/shellyplus1-hall")
    assert refused.status_code == 409 and refused.json()["error"] == "device_online"
    assert client.get("/api/devices/shellyplus1-hall").status_code == 200
    assert client.delete("/api/devices/nope").status_code == 404


def test_not_during_a_scan_or_a_job(live_client, monkeypatch):  # noqa: F811
    # The boot scan of the live app is still running.
    busy = live_client.delete("/api/devices/whatever")
    assert busy.status_code == 409 and busy.json()["error"] == "scan_running"
    live_client.portal.call(asyncio.sleep, 0.6)
    monkeypatch.setattr(BulkManager, "running", property(lambda self: True))
    busy = live_client.delete("/api/devices/whatever")
    assert busy.status_code == 409 and busy.json()["error"] == "job_running"


def test_a_demo_scan_does_not_bring_it_back(client):  # noqa: F811
    client.delete(f"/api/devices/{OFFLINE_ID}")
    scan_id = client.post("/api/scan").json()["scan_id"]
    for _ in range(100):
        if client.get(f"/api/scan/{scan_id}").json()["status"] != "running":
            break
        client.portal.call(asyncio.sleep, 0.05)
    assert client.get(f"/api/devices/{OFFLINE_ID}").status_code == 404
    assert len(client.get("/api/devices").json()) == 6
