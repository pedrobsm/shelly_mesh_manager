"""Export, import and restoring one device (SPEC §9.5, §9.10 step 4.5)."""

from __future__ import annotations

import copy
import json
import os
import time

import pytest

from app import backup
from app.demo_fixtures import OFFLINE_ID

from test_bulk import apply, client, lan  # noqa: F401 - fixtures and helpers
from test_replace import (  # noqa: F401
    GARAGE, HALL, HALL_IP, LIVING, LIVING_IP, SECRET, net, refresh, rows,
)

PORCH = "shelly1pm-porch"
PASSWORD = "device-pa55word"


def run(client, sql, *params):  # noqa: F811
    client.portal.call(client.app.state.db.execute, sql, params)


def export(client, credentials=False) -> dict:  # noqa: F811
    response = client.get("/api/backup", params={"credentials": credentials})
    assert response.status_code == 200 and "attachment" in response.headers["content-disposition"]
    return response.json()


def load(client, data, mode="replace"):  # noqa: F811
    content = data if isinstance(data, bytes) else json.dumps(data).encode()
    return client.post(f"/api/backup/import?mode={mode}", content=content, headers={"content-type": "application/json"})


@pytest.fixture
def quiet(client, monkeypatch):  # noqa: F811
    """An import starts a scan; here that would put the fixtures back."""
    async def start(*args, **kwargs):
        return "scan-after-import"
    monkeypatch.setattr(client.app.state.scans, "start", start)
    run(client, "INSERT OR REPLACE INTO credentials (device_id, username, password) VALUES (?, 'admin', ?)", LIVING, PASSWORD)
    run(client, "INSERT OR REPLACE INTO node_layout (node_id, x, y) VALUES (?, 12.5, -3)", LIVING)
    return client


def state(client) -> dict:  # noqa: F811
    return {table: sorted(json.dumps(r, sort_keys=True) for r in rows(client, f"SELECT * FROM {table}"))
            for table in backup.TABLES}


def test_an_export_brings_everything_back(quiet, net):  # noqa: F811
    """DoD: export, start empty, import: the same devices, actions, snapshots, positions and passwords."""
    before, graph = state(quiet), quiet.get("/api/graph").json()
    data = export(quiet, credentials=True)
    for table in reversed(backup.TABLES):
        run(quiet, f"DELETE FROM {table}")
    net.writes.clear()
    response = load(quiet, data)
    assert response.status_code == 200, response.text
    assert response.json()["scan_id"] == "scan-after-import"
    assert state(quiet) == before
    after = quiet.get("/api/graph").json()
    assert {n["id"] for n in after["nodes"]} == {n["id"] for n in graph["nodes"]}
    assert len(after["edges"]) == len(graph["edges"])
    assert net.writes == []


def test_passwords_only_when_asked(quiet):
    plain = json.dumps(export(quiet))
    assert PASSWORD not in plain and "credentials" not in json.loads(plain)["tables"]
    assert PASSWORD in json.dumps(export(quiet, credentials=True))
    # A file without them does not cost the app those it has.
    assert load(quiet, json.loads(plain)).json()["credentials"] == 1
    assert rows(quiet, "SELECT password FROM credentials")[0]["password"] == PASSWORD
    [saved] = (quiet.app.state.settings.data_dir / "backups").glob("*.json")
    assert PASSWORD not in saved.read_text() and saved.stat().st_mode & 0o077 == 0


def broken_files(good):
    def change(edit):
        data = copy.deepcopy(good)
        edit(data)
        return data
    t = "tables"
    return {
        "cut": json.dumps(good).encode()[:-200],
        "not json": b"\x00\xff",
        "nested": b"[" * 100_000,
        "other file": {"hello": 1},
        "newer": change(lambda d: d.update(version=99)),
        "no version": change(lambda d: d.pop("version")),
        "no tables": change(lambda d: d.update(tables=[])),
        "missing table": change(lambda d: d[t].pop("devices")),
        "unknown table": change(lambda d: d[t].update(sqlite_master=[])),
        "unknown column": change(lambda d: d[t]["devices"][0].update({"x) VALUES (1); --": 1})),
        "missing column": change(lambda d: d[t]["devices"][0].pop("ip")),
        "wrong type": change(lambda d: d[t]["devices"][0].update(online="yes")),
        "huge number": change(lambda d: d[t]["devices"][0].update(online=2**80)),
        "not text": change(lambda d: d[t]["devices"][0].update(name="\ud800")),
        "bad ip": change(lambda d: d[t]["devices"][0].update(ip="evil.example/x")),
        "bad status": change(lambda d: d[t]["devices"][0].update(status="gone")),
        "twice": change(lambda d: d[t]["devices"].append(d[t]["devices"][0])),
        "orphan": change(lambda d: d[t]["channels"][0].update(device_id="nobody")),
        "bad config": change(lambda d: d[t]["config_snapshots"][0].update(config="[]")),
    }


def test_a_bad_file_changes_nothing(quiet):
    """DoD: refused as a whole, with the reason."""
    before = state(quiet)
    for name, data in broken_files(export(quiet, credentials=True)).items():
        for mode in ("replace", "merge"):
            response = load(quiet, data, mode)
            assert response.status_code == 422, name
            assert response.json()["error"] == "bad_backup", name
            assert response.json()["detail"].endswith("Nothing was changed."), name
            assert PASSWORD not in response.text, name
    assert state(quiet) == before
    assert not (quiet.app.state.settings.data_dir / "backups").exists()


def test_what_is_refused_before_reading(quiet, monkeypatch):
    data = export(quiet)
    assert quiet.post("/api/backup/import?mode=replace", content=json.dumps(data),
                      headers={"content-type": "text/plain"}).status_code == 415
    assert load(quiet, data, "wipe").status_code == 422
    monkeypatch.setattr("app.api.MAX_BYTES", 100)
    assert load(quiet, data).status_code == 413


def test_merge_only_adds(quiet):
    data = export(quiet, credentials=True)
    for row in data["tables"]["devices"]:
        row["name"] = f"old {row['id']}"
    run(quiet, "DELETE FROM devices WHERE id = ?", GARAGE)
    run(quiet, "DELETE FROM credentials")
    run(quiet, "UPDATE devices SET name = 'mine' WHERE id = ?", LIVING)
    result = load(quiet, data, "merge").json()
    assert (result["devices"], result["credentials"]) == (1, 1)
    names = {r["id"]: r["name"] for r in rows(quiet, "SELECT id, name FROM devices")}
    assert names[LIVING] == "mine" and names[GARAGE] == f"old {GARAGE}"
    assert rows(quiet, "SELECT * FROM action_slots WHERE device_id = ?", GARAGE)
    assert load(quiet, data, "merge").json()["devices"] == 0


def test_merge_with_an_address_that_is_taken(quiet):
    data = export(quiet)
    [ip] = [r["ip"] for r in data["tables"]["devices"] if r["id"] == GARAGE]
    run(quiet, "DELETE FROM devices WHERE id = ?", GARAGE)
    run(quiet, "UPDATE devices SET ip = ? WHERE id = ?", ip, LIVING)
    assert load(quiet, data, "merge").status_code == 200
    found = {r["id"]: r["ip"] for r in rows(quiet, "SELECT id, ip FROM devices")}
    assert found[LIVING] == ip and found[GARAGE] == f"unassigned:{GARAGE}"


def test_not_during_a_scan_or_a_job(quiet, monkeypatch):
    data = export(quiet)
    monkeypatch.setattr(type(quiet.app.state.scans), "running", property(lambda self: True))
    assert load(quiet, data).json()["error"] == "scan_running"
    monkeypatch.undo()
    monkeypatch.setattr(type(quiet.app.state.bulk), "running", property(lambda self: True))
    assert load(quiet, data).json()["error"] == "job_running"


def test_the_daily_copy(quiet):
    manager = quiet.app.state.backup
    due = lambda: quiet.portal.call(manager.save_if_due)  # noqa: E731
    first = due()
    assert first and due() is None

    def age():
        for file in manager.folder.glob("*.json"):
            os.utime(file, (time.time() - 90_000,) * 2)

    age()
    run(quiet, "UPDATE devices SET last_seen = 'later', online = 0")
    assert due() is None  # a scan alone is no change
    run(quiet, "UPDATE devices SET name = 'changed' WHERE id = ?", LIVING)
    assert due()
    max(manager.folder.glob("*.json")).write_text("{")  # damaged: write a new one
    age()
    assert due()
    for _ in range(9):
        quiet.portal.call(manager.save)
    files = sorted(f.name for f in manager.folder.iterdir())
    assert len(files) == backup.KEPT and first not in files


# --- restoring one device ----------------------------------------------------------


def snapshot(client, device) -> str:  # noqa: F811
    return client.get(f"/api/devices/{device}/snapshots").json()[0]["id"]


def restore(client, device, snapshot_id, **extra):  # noqa: F811
    return client.post("/api/restore/plan", json={"device_id": device, "snapshot_id": snapshot_id, **extra})


@pytest.mark.parametrize("device, ip", [(LIVING, LIVING_IP), (HALL, HALL_IP)])
def test_a_device_gets_its_configuration_back(client, net, device, ip):  # noqa: F811
    chosen, there = snapshot(client, device), net.devices[ip]
    if device == LIVING:
        original = copy.deepcopy(there.actions["btn_on_url"][0])
        there.actions["btn_on_url"][0].update(urls=[], enabled=False)
        there.config["relays"][0]["auto_off"] = 77
    else:
        original = [{k: h[k] for k in ("event", "enable", "urls")} for h in there.hooks]
        there.hooks.clear()
        there.config["switch:0"]["auto_off_delay"] = 77
    refresh(client, net, ip)
    net.writes.clear()
    response = restore(client, device, chosen)
    assert response.status_code == 200, response.text
    assert SECRET not in response.text and net.writes == []
    ready = response.json()
    [planned] = ready["devices"]
    assert planned["changes"] and "new device" not in response.text
    assert not [c for c in planned["changes"] if "address" in c["key"]]
    job = apply(client, ready)
    assert job["replacement"]["state"] == "done", job
    if device == LIVING:
        assert there.actions["btn_on_url"][0] == original
        assert there.config["relays"][0]["auto_off"] != 77
    else:
        assert [{k: h[k] for k in ("event", "enable", "urls")} for h in there.hooks] == original
        assert there.config["switch:0"]["auto_off_delay"] != 77
    assert restore(client, device, chosen).json()["devices"][0]["changes"] == []
    assert rows(client, "SELECT * FROM replacements") == []


def test_what_cannot_be_restored(client, net):  # noqa: F811
    chosen = snapshot(client, LIVING)
    assert restore(client, LIVING, "nope").json()["error"] == "no_snapshot"
    assert restore(client, HALL, chosen).json()["error"] == "no_snapshot"
    assert restore(client, OFFLINE_ID, snapshot(client, OFFLINE_ID)).json()["error"] == "device_offline"
    net.devices.pop(LIVING_IP)
    assert restore(client, LIVING, chosen).status_code == 502
