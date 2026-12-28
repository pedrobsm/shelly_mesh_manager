"""Everything the app knows as one file, and back (SPEC §9.5).

An export is the tables themselves, so that nothing is lost on the way to
another host. An import checks the whole file in a database of its own before
it touches the real one, and never writes to a device.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import __version__
from .bulk import BulkError, BulkManager
from .config import Settings
from .db import SCHEMA, Database
from .discovery import ScanManager, now_iso
from .graph import rebuild_edges
from .models import BackupImported

log = logging.getLogger(__name__)

FORMAT, VERSION = "shelly-mesh-manager-backup", 1
MAX_BYTES = 50 * 1024 * 1024
KEPT = 7
EVERY = timedelta(hours=24)
CHECK_EVERY_S = 3600

# In an order that satisfies the foreign keys. `edges` is derived, and the scan
# and audit logs belong to the app that wrote them.
CREDENTIALS = "credentials"
TABLES = (
    "devices", "channels", "action_slots", "action_urls", "config_snapshots", CREDENTIALS, "device_addresses",
    "link_confirmations", "replacements", "node_layout", "app_settings",
)
# Every scan changes these, so they are no reason for another automatic export.
RESTLESS = {"devices": {"last_seen", "online"}, "device_addresses": {"last_seen"}}
JSON_OBJECTS = {("devices", "raw_info"), ("config_snapshots", "config")}
ALLOWED = {
    ("devices", "status"): {"active", "replaced"},
    ("devices", "gen"): {1, 2, 3, 4},
    ("replacements", "state"): {"running", "done", "partial", "failed", "rolled_back"},
    ("replacements", "address"): {"takeover", "keep"},
}
TYPES = {"TEXT": (str,), "INTEGER": (int,), "REAL": (int, float)}

Tables = dict[str, list[dict[str, Any]]]


class BadBackup(Exception):
    """The file cannot be imported; says why without quoting what is in it."""


def _insert(table: str, row: dict[str, Any], verb: str = "INSERT") -> tuple[str, list[Any]]:
    # Column names were compared with the schema before they get here.
    return f"{verb} INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values())


def _check_value(table: str, column: Any, value: Any) -> None:
    where = f"{table}.{column['name']}"
    if value is None:
        if column["notnull"] or column["pk"]:
            raise BadBackup(f"{where} is empty")
        return
    if isinstance(value, bool) or not isinstance(value, TYPES[column["type"]]):
        raise BadBackup(f"{where} has a value of the wrong kind")
    key = (table, column["name"])
    if key in ALLOWED and value not in ALLOWED[key]:
        raise BadBackup(f"{where} has an unknown value")
    if key in JSON_OBJECTS or key == ("replacements", "rewrites"):
        try:
            parsed = json.loads(value)
        except ValueError:
            parsed = None
        if not isinstance(parsed, dict if key in JSON_OBJECTS else list):
            raise BadBackup(f"{where} is damaged")
    if key == ("devices", "ip") and not value.startswith(("unassigned:", "migrating:")):
        try:
            ipaddress.ip_address(value)
        except ValueError:
            raise BadBackup(f"{where} is not an address") from None


def check(raw: bytes) -> Tables:
    """The tables of a backup file, after trying them out in an empty database."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise BadBackup("this is not a complete JSON file") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise BadBackup("this is not a backup of Shelly Mesh Manager")
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise BadBackup("the file does not say which version it is")
    if version > VERSION:
        raise BadBackup("this backup was made by a newer version of the app; update this one first")
    tables = data.get("tables")
    if not isinstance(tables, dict) or not all(isinstance(rows, list) for rows in tables.values()):
        raise BadBackup("the file has no tables")
    if set(tables) - set(TABLES):
        raise BadBackup("the file has a table this app does not know")
    if missing := [table for table in TABLES if table not in tables and table != CREDENTIALS]:
        raise BadBackup(f"the file is incomplete: {missing[0]} is missing")

    trial = sqlite3.connect(":memory:")
    trial.row_factory = sqlite3.Row
    try:
        trial.executescript(SCHEMA)
        trial.execute("PRAGMA foreign_keys=ON")
        for table in TABLES:
            columns = {row["name"]: row for row in trial.execute(f"PRAGMA table_info({table})")}
            for row in tables.get(table, []):
                if not isinstance(row, dict) or set(row) != set(columns):
                    raise BadBackup(f"a row of {table} does not have the expected fields")
                for name, column in columns.items():
                    _check_value(table, column, row[name])
                try:
                    trial.execute(*_insert(table, row))
                except (sqlite3.Error, OverflowError, UnicodeError) as exc:
                    reason = ("refers to something that is not in the file" if "FOREIGN" in str(exc)
                              else "is there twice" if "UNIQUE" in str(exc) else "cannot be stored")
                    raise BadBackup(f"a row of {table} {reason}") from None
    finally:
        trial.close()
    return {table: tables[table] for table in TABLES if table in tables}


def _digest(tables: Tables) -> str:
    """What a backup says, without what every scan changes."""
    calm = {
        table: [{k: v for k, v in row.items() if k not in RESTLESS.get(table, ())} for row in rows]
        for table, rows in tables.items() if table != CREDENTIALS
    }
    # A scan writes a device's rows again, so their order means nothing.
    for rows in calm.values():
        rows.sort(key=lambda row: json.dumps(row, sort_keys=True))
    return hashlib.sha256(json.dumps(calm, sort_keys=True).encode()).hexdigest()


class BackupManager:
    def __init__(self, db: Database, settings: Settings, scans: ScanManager, bulk: BulkManager) -> None:
        self.db, self.settings, self.scans, self.bulk = db, settings, scans, bulk
        self.folder: Path = settings.data_dir / "backups"

    # --- export --------------------------------------------------------------------

    async def export(self, credentials: bool) -> dict[str, Any]:
        tables: Tables = {}
        # One transaction, so that a scan cannot change half of it meanwhile.
        async with self.db.transaction() as conn:
            for table in TABLES:
                if table == CREDENTIALS and not credentials:
                    continue
                cursor = await conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
                tables[table] = [dict(row) for row in await cursor.fetchall()]
        return {"format": FORMAT, "version": VERSION, "app_version": __version__, "created_at": now_iso(),
                "credentials": credentials, "tables": tables}

    async def save(self) -> str:
        """An automatic export, always without credentials. Returns the file's name."""
        data = await self.export(credentials=False)
        name = f"mesh-{datetime.now(timezone.utc):%Y%m%d-%H%M%S-%f}.json"
        await asyncio.to_thread(self._write, name, json.dumps(data, ensure_ascii=False).encode())
        log.info("wrote the backup %s", name)
        return name

    def _files(self) -> list[Path]:
        return sorted(self.folder.glob("mesh-*.json"))

    def _write(self, name: str, content: bytes) -> None:
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Never a half-written file under the real name.
        part = self.folder / f"{name}.part"
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
            file.write(content)
        part.replace(self.folder / name)
        for old in self._files()[:-KEPT]:
            old.unlink()

    async def save_if_due(self) -> str | None:
        """Once a day, when something changed since the last one."""
        latest = next(reversed(self._files()), None)
        if latest is not None:
            written = datetime.fromtimestamp(latest.stat().st_mtime, timezone.utc)
            if datetime.now(timezone.utc) - written < EVERY:
                return None
            now = (await self.export(credentials=False))["tables"]
            try:
                before = json.loads(await asyncio.to_thread(latest.read_bytes))["tables"]
                if _digest(before) == _digest(now):
                    return None
            except (ValueError, KeyError, TypeError, AttributeError):
                log.warning("the backup %s cannot be read; writing a new one", latest.name)
        elif await self.db.fetchone("SELECT 1 AS x FROM devices") is None:
            return None  # nothing worth keeping yet
        return await self.save()

    async def run_daily(self) -> None:
        while True:
            await asyncio.sleep(CHECK_EVERY_S)
            try:
                if not self.scans.running and not self.bulk.running:
                    await self.save_if_due()
            except Exception:  # a full disk must not end the loop
                log.exception("the automatic backup failed")

    # --- import --------------------------------------------------------------------

    def _refuse_while_busy(self) -> None:
        if self.scans.running:
            raise BulkError(409, "scan_running", "a scan is running; try again when it finishes")
        if self.bulk.running:
            raise BulkError(409, "job_running", "a configuration job is running; try again when it finishes")

    async def load(self, raw: bytes, mode: str) -> BackupImported:
        """Check the file, keep a copy of what is here, then replace it or fill the gaps."""
        self._refuse_while_busy()
        try:
            tables = await asyncio.to_thread(check, raw)
        except BadBackup as exc:
            raise BulkError(422, "bad_backup", f"{exc}. Nothing was changed.") from exc
        saved = await self.save()
        self._refuse_while_busy()
        self.bulk.plans.clear()  # made for what was here before
        before = await self._counts()
        async with self.db.transaction() as conn:
            await (self._replace if mode == "replace" else self._merge)(conn, tables)
            # The job was running in the app that made the file, not here.
            await conn.execute("UPDATE replacements SET state = 'failed' WHERE state = 'running'")
        await rebuild_edges(self.db)
        after = await self._counts()
        added = {table: after[table] - (0 if mode == "replace" else before[table]) for table in after}
        log.info("imported a backup (%s): %s", mode, added)
        # In the demo a scan would put the fixtures back.
        scan_id = None if self.settings.demo_mode else await self.scans.start()
        return BackupImported(mode=mode, devices=added["devices"], snapshots=added["config_snapshots"],
                              credentials=added[CREDENTIALS], saved=saved, scan_id=scan_id)

    async def _counts(self) -> dict[str, int]:
        return {
            table: (await self.db.fetchone(f"SELECT COUNT(*) AS n FROM {table}"))["n"]  # type: ignore[index]
            for table in ("devices", "config_snapshots", CREDENTIALS)
        }

    @staticmethod
    async def _replace(conn: Any, tables: Tables) -> None:
        kept: list[dict[str, Any]] = []
        if CREDENTIALS not in tables:
            # The file was made without passwords. Those of the same devices still hold.
            known = {row["id"] for row in tables["devices"]}
            cursor = await conn.execute(f"SELECT * FROM {CREDENTIALS}")
            kept = [dict(row) for row in await cursor.fetchall() if row["device_id"] in known]
        for table in reversed(TABLES):
            await conn.execute(f"DELETE FROM {table}")
        for table in TABLES:
            for row in tables.get(table, kept if table == CREDENTIALS else []):
                await conn.execute(*_insert(table, row))

    @staticmethod
    async def _merge(conn: Any, tables: Tables) -> None:
        """Add devices, snapshots and the rest that this app does not have; change nothing it has."""
        cursor = await conn.execute("SELECT id, ip FROM devices")
        here = {row["id"]: row["ip"] for row in await cursor.fetchall()}
        taken = set(here.values())
        for row in tables["devices"]:
            if row["id"] not in here:
                if row["ip"] in taken:  # somebody else lives there now
                    row = {**row, "ip": f"unassigned:{row['id']}", "online": 0}
                await conn.execute(*_insert("devices", row))
        new_slots = {row["id"] for row in tables["action_slots"] if row["device_id"] not in here}
        for table in TABLES[1:]:
            for row in tables.get(table, []):
                # The actions of a device that is here are the ones it has now.
                if table in ("channels", "action_slots") and row["device_id"] in here:
                    continue
                if table == "action_urls" and row["slot_id"] not in new_slots:
                    continue
                await conn.execute(*_insert(table, row, "INSERT OR IGNORE"))
