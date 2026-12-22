"""What stands for an event once its webhook is deleted (#42)."""

from __future__ import annotations

import pytest
import pytest_asyncio

from app.db import Database
from app.slots import _replace_hook_slot

DEVICE = "shellyplus2pm-test"


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(tmp_path / "mesh.db")
    await database.connect()
    await database.execute(
        """
        INSERT INTO devices (id, ip, gen, model, online, first_seen, last_seen)
        VALUES (?, '192.168.1.31', 2, 'SNSW-102P16EU', 1, 'now', 'now')
        """,
        (DEVICE,),
    )
    yield database
    await database.close()


async def add_hook(db: Database, hook_id: int, native_key: str, cid: int, **extra) -> dict:
    row = {
        "id": f"{DEVICE}:hook:{hook_id}",
        "device_id": DEVICE,
        "source_kind": extra.get("source_kind", "relay"),
        "source_idx": cid,
        "event": extra.get("event", "out_off"),
        "native_key": native_key,
        "enabled": 1,
        "name": "Turn off all lights",
    }
    await db.execute(
        """
        INSERT INTO action_slots (id, device_id, source_kind, source_idx, event, native_key,
                                  enabled, name)
        VALUES (:id, :device_id, :source_kind, :source_idx, :event, :native_key, :enabled, :name)
        """,
        row,
    )
    return row


async def slot_ids(db: Database) -> set[str]:
    return {row["id"] for row in await db.fetchall("SELECT id FROM action_slots")}


@pytest.mark.asyncio
async def test_the_last_webhook_leaves_the_events_empty_slot_behind(db):
    hook = await add_hook(db, 2, "switch.off", 1)

    returned = await _replace_hook_slot(db, hook)

    assert returned == f"{DEVICE}:newhook:switch.off:1"
    assert await slot_ids(db) == {returned}
    empty = await db.fetchone("SELECT * FROM action_slots WHERE id = ?", (returned,))
    # Same as what inventory synthesizes: no URLs, disabled, unnamed, same source.
    assert empty["enabled"] == 0 and empty["name"] is None
    assert (empty["source_kind"], empty["source_idx"], empty["event"], empty["native_key"]) == (
        "relay",
        1,
        "out_off",
        "switch.off",
    )


@pytest.mark.asyncio
async def test_a_second_webhook_for_the_same_event_stays_the_slot(db):
    first = await add_hook(db, 2, "switch.off", 1)
    second = await add_hook(db, 3, "switch.off", 1)

    returned = await _replace_hook_slot(db, first)

    assert returned == second["id"]
    # No synthetic slot while a real webhook still covers that event and component.
    assert await slot_ids(db) == {second["id"]}


@pytest.mark.asyncio
async def test_another_component_does_not_count_as_a_sibling(db):
    deleted = await add_hook(db, 2, "switch.off", 1)
    await add_hook(db, 3, "switch.off", 0)  # same event, relay 0

    returned = await _replace_hook_slot(db, deleted)

    assert returned == f"{DEVICE}:newhook:switch.off:1"


@pytest.mark.asyncio
async def test_an_event_the_ui_cannot_name_gets_no_empty_slot(db):
    hook = await add_hook(db, 2, "custom.thing", 0, source_kind="sensor", event="custom_thing")

    returned = await _replace_hook_slot(db, hook)

    # Inventory would not synthesize one either, so nothing stands in for it.
    assert returned == hook["id"]
    assert await slot_ids(db) == set()
