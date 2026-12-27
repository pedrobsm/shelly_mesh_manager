"""Plan, apply and revert against mocked devices (SPEC §8.2, §8.4)."""

from __future__ import annotations

import asyncio
import copy
import importlib
import json
import logging
import sqlite3
import time
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi.testclient import TestClient

from app.catalogue import write_path
from app.demo_fixtures import fixtures

G1, G1_IP = "shelly25-livingroom", "192.168.1.10"
PORCH, PORCH_IP = "shelly1pm-porch", "192.168.1.12"
G2, G2_IP = "shellyplus1-hall", "192.168.1.11"
COVER = "shellyplus2pm-garage"
SECRET = "hunter2-s3cret"


class FakeLan:
    """Every fixture device as a tiny Shelly that stores what it is told."""

    def __init__(self) -> None:
        self.writes: list[tuple[str, str, dict]] = []
        self.reboots: list[str] = []
        self.dead: set[str] = set()
        self.deaf: set[str] = set()  # answers 200, stores nothing
        self.dies_on_write: set[str] = set()
        self.refuses: dict[str, str] = {}  # ip -> body of a 400
        self.lookup_answers = True
        self.passwords: dict[str, str | None] = {}
        self.active = self.peak = 0
        self.config: dict[str, dict] = {}
        self.gen: dict[str, int] = {}
        for device in fixtures():
            self.gen[device.ip] = device.gen
            source = device.config["config" if device.gen >= 2 else "settings"]
            self.config[device.ip] = copy.deepcopy(source)

    async def handler(self, request: httpx.Request) -> httpx.Response:
        ip = request.url.host
        if ip in self.dead or ip not in self.config:
            raise httpx.ConnectTimeout("", request=request)
        return self.gen1(ip, request) if self.gen[ip] < 2 else await self.gen2(ip, request)

    def store(self, ip: str, component: str, fields: dict) -> None:
        self.writes.append((ip, component, fields))
        if ip in self.dies_on_write:
            self.dead.add(ip)
            raise httpx.ReadTimeout("")
        if ip not in self.deaf:
            for path, value in fields.items():
                if not path.endswith("pass"):
                    write_path(self.config[ip], path, value)

    def gen1(self, ip: str, request: httpx.Request) -> httpx.Response:
        path, config = request.url.path, self.config[ip]
        assert not request.url.query, "settings are never written in the URL"
        if path == "/reboot":
            self.reboots.append(ip)
            return httpx.Response(200, json={})
        if request.method == "GET":
            return httpx.Response(200, json=config)
        if ip in self.refuses:
            return httpx.Response(400, text=self.refuses[ip])
        form = dict(parse_qsl(request.content.decode(), keep_blank_values=True))
        words = {"true": True, "false": False}
        fields = {}
        for key, raw in form.items():
            value = words.get(raw, raw)
            if key in ("auto_on", "auto_off", "lat", "lng"):
                value = float(raw)
            if path.startswith("/settings/relay/"):
                key = f"relays.{path.rsplit('/', 1)[1]}.{key}"
            if path == "/settings/cloud":
                key = f"cloud.{key}"
            fields[key.replace("mqtt_", "mqtt.")] = value
        if fields.get("cloud.enabled") and config["mqtt"]["enable"]:
            return httpx.Response(400, text="cloud and MQTT exclude each other")
        if fields.get("mqtt.enable") is True:
            config["cloud"]["enabled"] = False  # and it stays off afterwards
        self.store(ip, path, fields)
        # As the real firmware does (checked on a 2.5): any location value turns
        # the detection off, and turning it on blanks the location first.
        if ip not in self.deaf:
            if fields.get("tzautodetect") is True:
                found = self.lookup_answers
                config.update(
                    timezone="Europe/Lisbon" if found else None,
                    lat=41.1 if found else 500.0,
                    lng=-8.6 if found else 500.0,
                )
            elif fields.keys() & {"timezone", "lat", "lng"}:
                config["tzautodetect"] = False
        return httpx.Response(200, json=config)

    async def gen2(self, ip: str, request: httpx.Request) -> httpx.Response:
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0)
        self.active -= 1
        body = json.loads(request.content)
        method, params = body["method"], body.get("params") or {}
        result: dict = {}
        if method == "Shelly.GetConfig":
            result = self.config[ip]
        elif method == "Mqtt.GetConfig":
            result = self.config[ip]["mqtt"]
        elif method == "Shelly.Reboot":
            self.reboots.append(ip)
        elif method.endswith(".SetConfig"):
            if ip in self.refuses:
                error = {"code": -103, "message": self.refuses[ip]}
                return httpx.Response(200, json={"id": body["id"], "error": error})
            component = method.split(".")[0].lower()
            prefix = f"{component}:{params['id']}" if "id" in params else component
            fields = {}

            def walk(node: dict, where: str) -> None:
                for key, value in node.items():
                    if isinstance(value, dict):
                        walk(value, f"{where}.{key}")
                    else:
                        fields[f"{where}.{key}"] = value

            walk(params["config"], prefix)
            if component == "mqtt":
                # As a real Gen3 answers: no user means no password, stored or new.
                kept = fields.get("mqtt.pass", self.passwords.get(ip))
                if kept and not fields.get("mqtt.user", self.config[ip]["mqtt"]["user"]):
                    error = {"code": -103, "message": "Invalid argument 'user': should not be empty!"}
                    return httpx.Response(200, json={"id": body["id"], "error": error})
                self.passwords[ip] = kept
            self.store(ip, method, fields)
            result = {"restart_required": component == "mqtt"}
        return httpx.Response(200, json={"id": body["id"], "result": result})


@pytest.fixture
def lan() -> FakeLan:
    return FakeLan()


@pytest.fixture
def client(tmp_path, monkeypatch, lan):
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SCAN_INTERVAL_MIN", "0")
    import app.config
    import app.main

    importlib.reload(app.config)
    importlib.reload(app.main)
    from app import bulk
    from app.demo_fixtures import seed_demo
    from app.graph import rebuild_edges

    async def seeding_scan(db, settings, method=None, scan_id=None, scope="full"):
        await seed_demo(db)
        await rebuild_edges(db)
        return {"scan_id": scan_id, "status": "done", "found": 6, "errors": []}

    async def no_rescan(db, settings, device_id):
        app.main.app.state.rescanned.append(device_id)
        return None

    monkeypatch.setattr("app.discovery.run_scan", seeding_scan)
    monkeypatch.setattr(bulk, "rescan_device", no_rescan)
    monkeypatch.setattr(
        bulk.BulkManager,
        "_client",
        lambda self: httpx.AsyncClient(transport=httpx.MockTransport(lan.handler)),
    )
    for name in ("RESTART_GRACE_S", "RESTART_POLL_S", "DETECT_POLL_S"):
        monkeypatch.setattr(bulk, name, 0.01)
    monkeypatch.setattr(bulk, "RESTART_WAIT_S", 0.1)
    monkeypatch.setattr(bulk, "DETECT_WAIT_S", 0.05)
    app.main.app.state.rescanned = []
    with TestClient(app.main.app) as test_client:
        # The boot scan seeds in the background, and a busy machine takes its time.
        deadline = time.monotonic() + 30
        while test_client.app.state.scans.running or not test_client.get("/api/devices").json():
            assert time.monotonic() < deadline, "the boot scan did not finish"
            time.sleep(0.02)
        yield test_client


def plan(client, *targets) -> dict:
    response = client.post("/api/config/plan", json={"targets": list(targets)})
    assert response.status_code == 200, response.text
    return response.json()


def target(device_id, channel=None, **values) -> dict:
    out = {"device_id": device_id, "values": values}
    return {**out, "channel_id": f"{device_id}:relay:{channel}"} if channel is not None else out


def finish(client, job_id: str) -> dict:
    for _ in range(300):
        job = client.get(f"/api/config/jobs/{job_id}").json()
        if job["status"] == "done":
            return job
        time.sleep(0.02)
    raise AssertionError("the job never finished")


def apply(client, planned: dict, restart: bool = False) -> dict:
    response = client.post(
        "/api/config/apply", json={"plan_id": planned["plan_id"], "restart": restart}
    )
    assert response.status_code == 202, response.text
    return finish(client, response.json()["job_id"])


def by_id(result: dict) -> dict:
    return {device["device_id"]: device for device in result["devices"]}


def audit(tmp_path) -> list[tuple]:
    connection = sqlite3.connect(tmp_path / "mesh.db", timeout=10)
    try:
        return connection.execute(
            "SELECT device_id, action, payload, result FROM audit_log ORDER BY rowid"
        ).fetchall()
    finally:
        connection.close()


# --- the preview ---------------------------------------------------------------


def test_the_preview_writes_nothing_and_reads_live(client, lan):
    lan.config[G1_IP]["relays"][0]["auto_off"] = 5.0  # since the last scan
    before = copy.deepcopy(lan.config)
    result = by_id(plan(client, target(G1, 0, auto_off=60), target(G2, power_on_state="on")))

    change = result[G1]["changes"][0]
    assert (change["key"], change["from"], change["to"]) == ("auto_off", 5.0, 60.0)
    assert change["channel_label"] == "Ceiling light"
    assert result[G2]["changes"][0]["from"] == "follow_input"
    assert lan.writes == [] and lan.config == before


def test_a_value_already_in_place_is_not_a_change(client):
    device = by_id(plan(client, target(G1, auto_off=0, name="Living room")))[G1]
    assert device["changes"] == [] and device["skipped"] == []


def test_a_relay_setting_without_a_channel_means_every_relay(client):
    changes = by_id(plan(client, target(G1, auto_off=9)))[G1]["changes"]
    assert [c["channel_id"] for c in changes] == [f"{G1}:relay:0", f"{G1}:relay:1"]


def test_what_is_skipped_is_listed_with_a_reason(client):
    result = by_id(
        plan(client, target(COVER, auto_off=9), target(G1, channel_name="x"), target(G2, mqtt_enable=True))
    )
    assert result[COVER]["skipped"][0]["reason"] == "this device has no relay"
    assert "choose which channel" in result[G1]["skipped"][0]["reason"]
    assert "needs a server" in result[G2]["skipped"][0]["reason"]
    assert all(device["changes"] == [] for device in result.values())
    assert result[G2]["needs_restart"] is False


def test_an_unreachable_device_does_not_block_the_plan(client, lan):
    lan.dead.add(G1_IP)
    result = by_id(plan(client, target(G1, auto_off=9), target(G2, auto_off=9)))
    assert "no answer" in result[G1]["error"] and result[G1]["changes"] == []
    assert len(result[G2]["changes"]) == 1


def test_another_device_at_the_same_address_is_refused(client, lan):
    lan.config[G1_IP]["device"]["mac"] = "000000000000"
    assert "another device" in by_id(plan(client, target(G1, auto_off=9)))[G1]["error"]


@pytest.mark.parametrize(
    ("targets", "status", "code"),
    [
        ([{"device_id": "nope", "values": {"name": "x"}}], 404, "not_found"),
        ([{"device_id": G1, "channel_id": f"{G2}:relay:0", "values": {"auto_on": 1}}], 404, "not_found"),
        ([target(G1, auto_off=-1)], 422, "invalid_value"),
        ([target(G1, 0, timezone="Europe/Lisbon")], 422, "invalid_target"),
        ([target(G1, name="Same"), target(G2, name="Same")], 422, "duplicate_name"),
        ([], 422, "invalid_request"),
    ],
)
def test_bad_requests_are_refused(client, targets, status, code):
    response = client.post("/api/config/plan", json={"targets": targets})
    assert (response.status_code, response.json()["error"]) == (status, code)


# --- applying ------------------------------------------------------------------


def test_one_job_on_both_generations(client, lan, tmp_path):
    planned = plan(
        client,
        target(G1, timezone="Europe/Athens", name="Lounge"),
        target(G1, 1, power_on_state="restore_last"),
        target(G2, timezone="Europe/Athens", auto_off=30),
    )
    job = apply(client, planned)
    assert [device["state"] for device in job["devices"]] == ["ok", "ok"]
    assert {c["result"] for d in job["devices"] for c in d["changes"]} == {"verified"}

    one, two = lan.config[G1_IP], lan.config[G2_IP]
    assert (one["timezone"], one["name"], one["tzautodetect"]) == ("Europe/Athens", "Lounge", False)
    assert [relay["default_state"] for relay in one["relays"]] == ["off", "last"]
    assert two["sys"]["location"] == {"tz": "Europe/Athens", "lat": 38.72, "lon": -9.14}
    assert (two["switch:0"]["auto_off"], two["switch:0"]["auto_off_delay"]) == (True, 30.0)
    # One row per write request, and each device was read again afterwards.
    assert sorted((row[0], row[1], row[3]) for row in audit(tmp_path)) == sorted(
        [(G1, "config_update", "verified")] * 2 + [(G2, "config_update", "verified")] * 2
    )
    assert sorted(client.app.state.rescanned) == sorted([G1, G2])


def test_a_device_changed_after_the_preview_is_not_overwritten(client, lan, tmp_path):
    planned = plan(client, target(G1, 0, auto_off=60), target(G2, auto_off=60))
    lan.config[G1_IP]["relays"][0]["auto_off"] = 7.0
    job = by_id(apply(client, planned))
    assert job[G1]["state"] == "failed" and "changed since the preview" in job[G1]["error"]
    assert job[G1]["changes"][0]["result"] == "not_written"
    assert job[G2]["state"] == "ok"
    assert lan.config[G1_IP]["relays"][0]["auto_off"] == 7.0
    assert [ip for ip, *_ in lan.writes] == [G2_IP]


def test_a_device_lost_mid_job_fails_alone(client, lan, tmp_path):
    planned = plan(
        client, target(G1, name="A", auto_off=60), target(G2, auto_off=60), target(PORCH, auto_off=60)
    )
    lan.dies_on_write.add(G1_IP)
    job = by_id(apply(client, planned))
    assert job[G1]["state"] == "failed"
    results = [change["result"] for change in job[G1]["changes"]]
    assert results == ["unknown", "not_written", "not_written"]
    assert job[G2]["state"] == job[PORCH]["state"] == "ok"
    assert [row[3][:6] for row in audit(tmp_path) if row[0] == G1] == ["failed"]


def test_a_device_that_ignores_the_write_is_not_a_success(client, lan):
    planned = plan(client, target(G2, auto_off=60))
    lan.deaf.add(G2_IP)
    device = by_id(apply(client, planned))[G2]
    assert device["state"] == "failed"
    assert device["changes"][0]["detail"] == "the device did not store the value"


def test_a_plan_is_applied_once(client, lan):
    planned = plan(client, target(G2, auto_off=60))
    apply(client, planned)
    again = client.post("/api/config/apply", json={"plan_id": planned["plan_id"]})
    assert (again.status_code, again.json()["error"]) == (404, "plan_gone")


def test_a_job_and_a_scan_exclude_each_other(client, monkeypatch):
    from app import bulk
    from app.discovery import ScanManager

    planned = plan(client, target(G2, auto_off=60))
    with monkeypatch.context() as patch:
        patch.setattr(ScanManager, "running", property(lambda self: True))
        response = client.post("/api/config/apply", json={"plan_id": planned["plan_id"]})
        assert (response.status_code, response.json()["error"]) == (409, "scan_running")
    with monkeypatch.context() as patch:
        patch.setattr(bulk.BulkManager, "running", property(lambda self: True))
        for path, body in (
            ("/api/scan", None),
            (f"/api/devices/{G1}/rescan", None),
            ("/api/config/apply", {"plan_id": planned["plan_id"]}),
        ):
            response = client.post(path, json=body)
            assert (response.status_code, response.json()["error"]) == (409, "job_running")
    # A refused plan is still there to be applied.
    assert apply(client, planned)["devices"][0]["state"] == "ok"


# --- restarts ------------------------------------------------------------------


def test_nothing_restarts_unless_asked(client, lan):
    values = {"mqtt_enable": True, "mqtt_server": "10.0.0.1:1883"}
    planned = plan(client, target(G1, **values), target(G2, **values), target(PORCH, auto_off=5))
    devices = by_id(planned)
    assert devices[G1]["needs_restart"] and devices[G2]["needs_restart"]
    assert not devices[PORCH]["needs_restart"]
    assert any("cloud" in warning for warning in devices[G1]["warnings"])
    job = by_id(apply(client, planned))
    assert job[G1]["restart_required"] and job[G2]["restart_required"]
    assert lan.reboots == []


def test_only_devices_that_need_it_restart_when_asked(client, lan, tmp_path):
    values = {"mqtt_server": "10.0.0.1:1883"}
    planned = plan(client, target(G1, **values), target(G2, **values), target(PORCH, auto_off=5))
    job = by_id(apply(client, planned, restart=True))
    assert sorted(lan.reboots) == sorted([G1_IP, G2_IP])
    assert job[G1]["restarted"] and not job[G1]["restart_required"]
    assert not job[PORCH]["restarted"]
    assert sum(row[1] == "config_restart" for row in audit(tmp_path)) == 2


def test_an_unverified_write_is_not_followed_by_a_restart(client, lan):
    planned = plan(client, target(G1, mqtt_server="10.0.0.1:1883"))
    lan.deaf.add(G1_IP)
    device = apply(client, planned, restart=True)["devices"][0]
    assert device["state"] == "failed" and not device["restarted"]
    assert lan.reboots == []


# --- the password ----------------------------------------------------------------


def test_the_password_leaks_nowhere(client, lan, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    seen: list[str] = []
    lan.config[G2_IP]["mqtt"]["user"] = "old"
    values = {"mqtt_server": "10.0.0.1", "mqtt_user": "u", "mqtt_pass": SECRET}
    planned = plan(client, target(G1, **values), target(G2, mqtt_pass=SECRET), target(PORCH, **values))
    seen.append(json.dumps(planned))
    lan.refuses[PORCH_IP] = f"Bad mqtt_pass {SECRET}!"
    job = apply(client, planned, restart=True)
    seen.append(json.dumps(job))
    seen.append(client.post(f"/api/config/jobs/{job['job_id']}/revert").text)
    lan.refuses.clear()

    # It did arrive, with its user, which a Gen2 device insists on.
    sent = {ip: fields for ip, _, fields in lan.writes if any(k.endswith("pass") for k in fields)}
    assert sent[G1_IP]["mqtt.pass"] == SECRET
    assert sent[G2_IP] == {"mqtt.pass": SECRET, "mqtt.user": "old"}
    devices = by_id(job)
    assert devices[PORCH]["state"] == "failed" and "(hidden)" in devices[PORCH]["error"]
    secret_change = next(c for c in devices[G1]["changes"] if c["secret"])
    assert (secret_change["result"], secret_change["from"], secret_change["to"]) == ("sent", None, None)

    # A request the API cannot even parse must not be quoted back either.
    for body in (
        {"targets": [{"values": {"mqtt_pass": SECRET}}]},
        {"targets": [{"device_id": G1, "values": [SECRET]}]},
        {"targets": [target(G1, mqtt_pass=[SECRET])]},
    ):
        response = client.post("/api/config/plan", json=body)
        assert response.status_code == 422
        seen.append(response.text)

    bulk = client.app.state.bulk
    seen.append(repr(bulk.jobs) + repr([d.changes for b in bulk.jobs.values() for d in b.devices]))
    seen.append(caplog.text)
    seen.append(json.dumps(audit(tmp_path)))
    seen.extend(path.read_bytes().decode("latin-1") for path in tmp_path.glob("mesh.db*"))
    assert not [text[:200] for text in seen if SECRET in text]


# --- reverting -------------------------------------------------------------------


def test_a_revert_restores_every_field(client, lan):
    lan.config[G1_IP]["tzautodetect"] = False
    before = copy.deepcopy(lan.config)
    job = apply(
        client,
        plan(
            client,
            target(G1, timezone="Asia/Tokyo", latitude=35.6, name="X", power_on_state="on"),
            target(G2, auto_off=5, auto_on=6, power_on_state="off", name="Y"),
        ),
    )
    assert lan.config != before
    revert = client.post(f"/api/config/jobs/{job['job_id']}/revert").json()
    # Previewed like any other plan, and not applied yet.
    assert {"from": "X", "to": "Living room"}.items() <= next(
        c for c in by_id(revert)[G1]["changes"] if c["key"] == "name"
    ).items()
    assert lan.config != before
    assert {d["state"] for d in apply(client, revert)["devices"]} == {"ok"}
    # Including the Gen2 delays that the switched-off timers had.
    assert lan.config == before


def test_a_revert_undoes_mqtt_with_its_side_effects(client, lan):
    """Gen1 lost its cloud connection; Gen2/3 holds on to a user with a password."""
    before = copy.deepcopy(lan.config)
    values = {
        "mqtt_enable": True, "mqtt_server": "10.0.0.1", "mqtt_user": "u", "mqtt_pass": SECRET,
    }
    planned = plan(client, target(G1, **values), target(G2, **values))
    cloud = next(c for c in by_id(planned)[G1]["changes"] if c["key"] == "cloud")
    assert (cloud["from"], cloud["to"]) == (True, False)
    job = apply(client, planned)
    assert {d["state"] for d in job["devices"]} == {"ok"}
    revert = client.post(f"/api/config/jobs/{job['job_id']}/revert").json()
    assert {d["state"] for d in apply(client, revert)["devices"]} == {"ok"}
    assert lan.config == before and lan.passwords[G2_IP] is None


def test_a_password_without_a_user_is_skipped(client):
    device = plan(client, target(G2, mqtt_pass=SECRET))["devices"][0]
    assert device["changes"] == [] and "needs an MQTT user" in device["skipped"][0]["reason"]


def test_a_revert_switches_the_detection_back_on(client, lan):
    planned = plan(client, target(G1, timezone="Asia/Tokyo"))
    assert [c["key"] for c in planned["devices"][0]["changes"]] == ["location_auto", "timezone"]
    job = apply(client, planned)
    revert = client.post(f"/api/config/jobs/{job['job_id']}/revert").json()["devices"][0]
    assert [c["key"] for c in revert["changes"]] == ["location_auto"]
    assert "finds its own value" in revert["skipped"][0]["reason"]


@pytest.mark.parametrize("answers", [True, False])
def test_a_reverted_device_is_never_left_without_a_time_zone(client, lan, answers):
    job = apply(client, plan(client, target(G1, timezone="Asia/Tokyo")))
    lan.lookup_answers = answers
    revert = client.post(f"/api/config/jobs/{job['job_id']}/revert").json()
    device = apply(client, revert)["devices"][0]
    config = lan.config[G1_IP]
    assert config["timezone"] == "Europe/Lisbon"
    if answers:
        assert device["state"] == "ok" and config["tzautodetect"] is True
    else:
        assert device["state"] == "failed" and "set by hand" in device["error"]
        assert (config["lat"], config["lng"], config["tzautodetect"]) == (38.72, -9.14, False)


def test_a_failed_write_is_offered_for_revert_only_if_it_may_have_landed(client, lan):
    planned = plan(client, target(G1, 0, auto_off=60), target(G2, auto_off=60))
    lan.config[G1_IP]["relays"][0]["auto_off"] = 7.0
    job = apply(client, planned)
    revert = client.post(f"/api/config/jobs/{job['job_id']}/revert").json()
    assert [device["device_id"] for device in revert["devices"]] == [G2]


# --- the catalogue endpoint and demo mode ------------------------------------------


def test_the_form_gets_the_catalogue(client):
    body = client.get("/api/config/settings").json()
    keys = [setting["key"] for setting in body["settings"]]
    assert "location_auto" not in keys and {"name", "auto_off", "mqtt_pass"} <= set(keys)
    assert "Europe/Lisbon" in body["timezones"]


def test_demo_mode_runs_the_whole_flow_without_a_network(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    import app.config
    import app.main

    importlib.reload(app.config)
    importlib.reload(app.main)

    async def refuse(*args, **kwargs):
        raise AssertionError("demo mode must not touch the network")

    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    with TestClient(app.main.app) as client:
        planned = plan(
            client,
            target(G1, name="Lounge", mqtt_enable=True, mqtt_pass=SECRET, timezone="Asia/Tokyo"),
            target(G2, 0, channel_name="Lamp", auto_off=5),
            target(COVER, auto_off=5),
        )
        job = apply(client, planned, restart=True)
        assert job["simulated"] is True
        assert [d["state"] for d in job["devices"]] == ["ok", "ok", "skipped"]
        devices = {d["id"]: d for d in client.get("/api/devices").json()}
        assert devices[G1]["name"] == "Lounge"
        assert devices[G2]["channels"][0]["name"] == "Lamp"
        assert {row[3] for row in audit(tmp_path)} == {"simulated"}

        revert = client.post(f"/api/config/jobs/{job['job_id']}/revert").json()
        assert [d["state"] for d in apply(client, revert)["devices"]] == ["ok", "ok"]
        assert client.get(f"/api/devices/{G1}").json()["name"] == "Living room"
        assert plan(client, target(G1, name="Living room"))["devices"][0]["changes"] == []
    assert SECRET not in (tmp_path / "mesh.db").read_bytes().decode("latin-1")
