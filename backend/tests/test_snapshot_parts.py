"""What a Gen2/3 snapshot needs beyond the inventory (SPEC §9.2)."""

from __future__ import annotations

import json
import sqlite3

import httpx
import pytest
import pytest_asyncio

from app.adapters import gen2
from app.adapters.base import DeviceError, ProbeResult
from app.db import Database
from app.discovery import store_inventory, store_snapshot

IP = "192.168.1.30"


class FakeGen2:
    """A Gen2/3 device as seen on hardware on 2026-12-27 (`.143` and `.31`)."""

    def __init__(self, *, chunk: int = 10_000, kvs_as_list: bool = True, page: int = 2):
        self.chunk, self.kvs_as_list, self.page = chunk, kvs_as_list, page
        self.jobs = [{"id": 1, "enable": True, "timespec": "0 0 0 * * *",
                      "calls": [{"method": "Shelly.Update", "params": {"stage": "stable"}}]}]
        self.scripts = {1: "// olá\nprint('é');\n"}
        self.running = False
        self.kvs = {"time": "07:00", "a": 1, "b": {"x": 2}}
        self.rev = 1
        self.missing: set[str] = set()
        self.broken: set[str] = set()
        self.bodies: list[bytes] = []

    def answer(self, method: str, params: dict) -> dict:
        self.rev += 1  # every read sees another counter: none may count as a change
        if method == "Shelly.GetDeviceInfo":
            return {"id": "shelly-fake", "mac": "AABB", "model": "SNSW", "gen": 2, "ver": "1.7.6"}
        if method == "Shelly.GetConfig":
            return {"sys": {"cfg_rev": self.rev, "device": {"name": "Fake"}},
                    "switch:0": {"id": 0, "name": None}}
        if method == "Webhook.ListSupported":
            return {"types": {"switch.on": {}}}
        if method == "Webhook.List":
            return {"hooks": [], "rev": self.rev}
        if method == "Schedule.List":
            return {"jobs": self.jobs, "rev": self.rev}
        if method == "Script.List":
            return {"scripts": [{"id": i, "name": f"s{i}", "enable": False, "running": self.running}
                                for i in self.scripts]}
        if method == "Script.GetCode":
            data = self.scripts[params["id"]].encode()
            start = params.get("offset", 0)
            end = start + self.chunk
            return {"data": data[start:end].decode(errors="replace"),
                    "left": max(0, len(data) - end)}
        if method == "KVS.GetMany":
            items = [{"key": k, "etag": str(self.rev), "value": v} for k, v in self.kvs.items()]
            if not self.kvs_as_list:
                return {"items": {i["key"]: {"etag": i["etag"], "value": i["value"]} for i in items}}
            start = params.get("offset", 0)
            return {"items": items[start : start + self.page], "offset": start, "total": len(items)}
        raise AssertionError(method)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.bodies.append(request.content)
        call = json.loads(request.content)
        component = call["method"].split(".")[0]
        if component in self.missing:
            error = {"code": 404, "message": f"No handler for {call['method']}"}
            return httpx.Response(200, json={"id": call["id"], "error": error})
        if component in self.broken:
            raise httpx.ReadTimeout("")
        result = self.answer(call["method"], call.get("params") or {})
        return httpx.Response(200, json={"id": call["id"], "result": result})

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    async def inventory(self):
        async with self.client() as client:
            return await gen2.inventory(client, ProbeResult(ip=IP, gen=2, info={}))


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "mesh.db")
    await database.connect()
    yield database
    await database.close()


async def snapshots(db: Database) -> list[dict]:
    found = await db.fetchall("SELECT config FROM config_snapshots ORDER BY rowid")
    return [json.loads(row["config"]) for row in found]


@pytest.mark.asyncio
@pytest.mark.parametrize("kvs_as_list", [True, False])
async def test_a_snapshot_holds_schedules_scripts_and_values(db, kvs_as_list):
    device = FakeGen2(kvs_as_list=kvs_as_list)
    await store_inventory(db, await device.inventory())
    [stored] = await snapshots(db)
    assert stored["schedules"] == device.jobs
    assert [(s["id"], s["name"], s["code"]) for s in stored["scripts"]] == [
        (1, "s1", device.scripts[1])
    ]
    assert stored["kvs"] == device.kvs


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk", range(4, 12))
async def test_a_chunk_may_end_inside_a_character(chunk):
    device = FakeGen2(chunk=chunk)
    device.scripts[1] = "// é€ab😀 \ufffd ção\n" * 5
    async with device.client() as client:
        assert await gen2.read_script(client, IP, 1) == device.scripts[1]


@pytest.mark.asyncio
async def test_a_script_that_never_ends_is_an_error():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"id": 1, "result": {"data": "", "left": 9}})
        )
    ) as client:
        with pytest.raises(DeviceError):
            await gen2.read_script(client, IP, 1)


@pytest.mark.asyncio
async def test_an_untouched_device_adds_no_snapshot(db):
    device = FakeGen2()
    for running in (False, True, False):
        device.running = running
        await store_inventory(db, await device.inventory())
    assert len(await snapshots(db)) == 1


@pytest.mark.asyncio
async def test_new_code_adds_a_snapshot(db):
    device = FakeGen2()
    await store_inventory(db, await device.inventory())
    device.scripts[1] += "// more\n"
    await store_inventory(db, await device.inventory())
    assert [s["scripts"][0]["code"][-8:] for s in await snapshots(db)][1] == "// more\n"


@pytest.mark.asyncio
async def test_a_stored_value_refreshes_the_latest_snapshot(db):
    device = FakeGen2()
    await store_inventory(db, await device.inventory())
    # Named like a live reading elsewhere; here the user chose the name.
    device.kvs["time"] = "08:00"
    await store_inventory(db, await device.inventory())
    [stored] = await snapshots(db)
    assert stored["kvs"]["time"] == "08:00"


@pytest.mark.asyncio
async def test_a_pinned_snapshot_is_neither_changed_nor_pruned(db):
    device = FakeGen2()
    await store_inventory(db, await device.inventory())
    await db.execute("UPDATE config_snapshots SET pinned = 1")
    device.kvs["time"] = "08:00"
    await store_inventory(db, await device.inventory())
    assert [s["kvs"]["time"] for s in await snapshots(db)] == ["07:00", "08:00"]
    for index in range(12):
        await store_snapshot(db, "shelly-fake", {"config": {"index": index}})
    pinned = await db.fetchall("SELECT pinned FROM config_snapshots ORDER BY rowid")
    assert [row["pinned"] for row in pinned] == [1] + [0] * 10


@pytest.mark.asyncio
async def test_a_device_without_scripts_has_none(db):
    device = FakeGen2()
    device.missing = {"Script", "KVS"}
    inventory = await device.inventory()
    assert inventory.unread == []
    await store_inventory(db, inventory)
    [stored] = await snapshots(db)
    assert "scripts" not in stored and "kvs" not in stored and stored["schedules"]


@pytest.mark.asyncio
async def test_a_device_that_cannot_list_its_events_is_still_read():
    """Firmware 2.1.1 fails on its own list (#82); the usual events are offered instead."""
    config = {"sys": {}, "switch:0": {"id": 0}, "input:0": {"id": 0}, "script:1": {"id": 1}}

    def answer(listed: dict | None):
        def handle(request: httpx.Request) -> httpx.Response:
            call = json.loads(request.content)
            result = {
                "Shelly.GetDeviceInfo": {"id": "shelly1pmg3-x", "gen": 3, "ver": "2.1.1"},
                "Shelly.GetConfig": config,
                "Webhook.ListSupported": listed,
                "Webhook.List": {"hooks": [{"id": 1, "cid": 0, "enable": True, "event": "switch.on",
                                            "urls": ["http://192.168.1.9/relay/0?turn=on"]}]},
                "Webhook.Create": {"id": 7},
            }.get(call["method"], {})
            body = {"result": result} if result is not None else {
                "error": {"code": -113, "message": "Internal error: Response bigger than 2000!!"}}
            return httpx.Response(200, json={"id": call["id"], **body})
        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    names = ["switch.on", "switch.off", "input.toggle_on", "input.toggle_off", "input.button_push",
             "input.button_longpush", "input.button_doublepush", "input.button_triplepush"]
    probe = ProbeResult(ip=IP, gen=3, info={})
    async with answer(None) as broken, answer({"types": {name: {} for name in names}}) as working:
        inventory = await gen2.inventory(broken, probe)
        assert inventory.slots == (await gen2.inventory(working, probe)).slots
        assert len(inventory.slots) == 8 and [c.kind for c in inventory.channels] == ["relay"]
        assert inventory.config["supported"] == {}  # unknown, not guessed
        assert await gen2.create_hook(broken, IP, 0, "switch.off", True, ["http://x/"]) == 7


@pytest.mark.asyncio
async def test_a_failed_read_does_not_look_like_a_deleted_script(db):
    device = FakeGen2()
    await store_inventory(db, await device.inventory())
    device.broken = {"Script"}
    inventory = await device.inventory()
    assert inventory.unread == ["scripts"] and inventory.channels  # the graph is unaffected
    await store_inventory(db, inventory)
    [stored] = await snapshots(db)
    assert stored["scripts"][0]["code"] == device.scripts[1]


@pytest.mark.asyncio
async def test_a_part_never_read_is_listed_until_it_is(db):
    device = FakeGen2()
    device.broken = {"Script"}
    await store_inventory(db, await device.inventory())
    device.broken = set()
    await store_inventory(db, await device.inventory())
    first, second = await snapshots(db)
    assert first["unread"] == ["scripts"] and "scripts" not in first
    assert "unread" not in second and second["scripts"]


@pytest.mark.asyncio
async def test_text_is_sent_as_utf8(db):
    """The firmware does not decode \\uXXXX: "Sótão" became "S?t?o" (#76)."""
    sent: list[bytes] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json={"id": 1, "result": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        await gen2.write_config(client, IP, "sys", {"sys.device.name": "Sótão"})
    assert "Sótão".encode() in sent[0]


@pytest.mark.asyncio
async def test_an_existing_database_gains_the_column(tmp_path):
    path = tmp_path / "mesh.db"
    with sqlite3.connect(path) as old:
        old.executescript(
            """CREATE TABLE config_snapshots (id TEXT PRIMARY KEY, device_id TEXT NOT NULL,
                                             taken_at TEXT NOT NULL, config TEXT NOT NULL);
               INSERT INTO config_snapshots VALUES ('s', 'd', 'then', '{}');"""
        )
    for _ in range(2):  # and starting again changes nothing
        db = Database(path)
        await db.connect()
        row = await db.fetchone("SELECT * FROM config_snapshots")
        await db.close()
        assert (row["id"], row["pinned"]) == ("s", 0)
