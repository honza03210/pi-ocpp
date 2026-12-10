"""SQLite storage: charging sessions (transaction ids) and a few persisted settings."""
from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor

# MIGRATIONS[i] brings the database from schema version i to i + 1
# (PRAGMA user_version). Only ever append to this list.
MIGRATIONS = [
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id           INTEGER PRIMARY KEY AUTOINCREMENT,  -- doubles as the OCPP transactionId
        charger_id   TEXT    NOT NULL,
        connector_id INTEGER NOT NULL,
        id_tag       TEXT,
        start_ts     TEXT    NOT NULL,
        meter_start  INTEGER NOT NULL,                   -- Wh
        stop_ts      TEXT,
        meter_stop   INTEGER,                            -- Wh
        stop_reason  TEXT
    );
    CREATE TABLE IF NOT EXISTS settings (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    # The energy of a session in the cheap and the expensive hours, and what it cost.
    """
    ALTER TABLE sessions ADD COLUMN energy_low_wh  REAL;
    ALTER TABLE sessions ADD COLUMN energy_high_wh REAL;
    ALTER TABLE sessions ADD COLUMN cost           REAL;
    ALTER TABLE sessions ADD COLUMN currency       TEXT;
    """,
    # Web accounts, power samples of sessions, the charger's connection history,
    # and who changed what in the web app.
    """
    CREATE TABLE IF NOT EXISTS users (
        name       TEXT PRIMARY KEY,
        salt       BLOB NOT NULL,
        hash       BLOB NOT NULL,
        iterations INTEGER NOT NULL,
        created    TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS samples (
        tx_id     INTEGER NOT NULL,
        ts        TEXT    NOT NULL,                     -- UTC, ISO
        power_w   REAL,
        energy_wh REAL,                                 -- session energy so far
        PRIMARY KEY (tx_id, ts)
    );
    CREATE TABLE IF NOT EXISTS connections (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        charger_id TEXT NOT NULL,
        ts         TEXT NOT NULL,
        event      TEXT NOT NULL                        -- "up" or "down"
    );
    CREATE INDEX IF NOT EXISTS connections_by_charger ON connections (charger_id, ts);
    CREATE TABLE IF NOT EXISTS activity (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         TEXT NOT NULL,
        user       TEXT,
        charger_id TEXT,
        action     TEXT NOT NULL,
        detail     TEXT
    );
    """,
    # 3 -> 4: session times from chargers that send no time zone (the e-Vision) are UTC;
    # without "+00:00" a browser read them as local time.
    """
    UPDATE sessions SET start_ts = start_ts || '+00:00'
     WHERE start_ts LIKE '____-__-__T%' AND start_ts NOT LIKE '%Z'
       AND start_ts NOT LIKE '%+__:__' AND start_ts NOT LIKE '%T%-__:__';
    UPDATE sessions SET stop_ts = stop_ts || '+00:00'
     WHERE stop_ts LIKE '____-__-__T%' AND stop_ts NOT LIKE '%Z'
       AND stop_ts NOT LIKE '%+__:__' AND stop_ts NOT LIKE '%T%-__:__';
    """,
]

# How long the extra history is kept (days).
KEEP_SAMPLES_DAYS = 2 * 366
KEEP_CONNECTIONS_DAYS = 90
KEEP_ACTIVITY_DAYS = 366


class Store:
    """Synchronous access. The server uses it through AsyncStore."""

    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        # WAL: fewer fsyncs (kinder to an SD card) and a crash can't corrupt the file.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    def _migrate(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        fresh = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sessions'").fetchone() is None
        if version == 0 and not fresh:
            version = 1   # made before the schema had a version number
            self._db.execute("PRAGMA user_version = 1")
        for v in range(version, len(MIGRATIONS)):
            self._db.executescript(MIGRATIONS[v])
            self._db.execute(f"PRAGMA user_version = {v + 1}")
        if fresh:
            # Start transaction ids at a time-based number (minutes since 1970, about
            # 29 million now) instead of 1: a charger may still hold ids from an
            # earlier database, and a new session must never get one of them.
            self._db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('sessions', ?)",
                             (int(time.time() // 60),))
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    # -- sessions -----------------------------------------------------------
    def start_session(self, charger_id: str, connector_id: int, id_tag: str,
                      start_ts: str, meter_start: int) -> tuple[int, bool]:
        """Returns (transaction id, True if this StartTransaction was a repeat)."""
        # A charger that didn't get our answer sends the same StartTransaction again:
        # give it the same id instead of making a second session.
        dup = self._db.execute(
            "SELECT id FROM sessions WHERE charger_id = ? AND connector_id = ? "
            "AND start_ts = ? AND meter_start = ? ORDER BY id DESC LIMIT 1",
            (charger_id, connector_id, start_ts, meter_start)).fetchone()
        if dup is not None:
            return int(dup["id"]), True
        # A new session on a connector means any session we still think is open
        # there has ended (e.g. its StopTransaction never reached us).
        self._db.execute(
            "UPDATE sessions SET stop_ts = ?, stop_reason = 'Superseded' "
            "WHERE charger_id = ? AND connector_id = ? AND stop_ts IS NULL",
            (start_ts, charger_id, connector_id))
        cur = self._db.execute(
            "INSERT INTO sessions (charger_id, connector_id, id_tag, start_ts, meter_start) "
            "VALUES (?, ?, ?, ?, ?)",
            (charger_id, connector_id, id_tag, start_ts, meter_start))
        self._db.commit()
        return int(cur.lastrowid), False

    def stop_session(self, charger_id: str, tx_id: int, stop_ts: str, meter_stop: int,
                     reason: str) -> bool:
        """False if this charger has no session with that id."""
        cur = self._db.execute(
            "UPDATE sessions SET stop_ts = ?, meter_stop = ?, stop_reason = ? "
            "WHERE id = ? AND charger_id = ?",
            (stop_ts, meter_stop, reason, tx_id, charger_id))
        self._db.commit()
        return cur.rowcount > 0

    def close_session(self, charger_id: str, tx_id: int, stop_ts: str, reason: str) -> None:
        """End a session whose StopTransaction never arrived (energy unknown)."""
        self._db.execute(
            "UPDATE sessions SET stop_ts = ?, stop_reason = ? "
            "WHERE id = ? AND charger_id = ? AND stop_ts IS NULL",
            (stop_ts, reason, tx_id, charger_id))
        self._db.commit()

    def delete_session(self, charger_id: str, tx_id: int) -> None:
        """Forget a session (one the Pi opened only to keep power available, that stayed empty)."""
        self._db.execute("DELETE FROM samples WHERE tx_id = ?", (tx_id,))
        self._db.execute("DELETE FROM sessions WHERE id = ? AND charger_id = ?", (tx_id, charger_id))
        self._db.commit()

    def save_split(self, tx_id: int, wh_low: float, wh_high: float,
                   cost: float | None = None, currency: str | None = None) -> None:
        """A session's energy in the cheap and the expensive hours (and, at its end, its cost)."""
        self._db.execute(
            "UPDATE sessions SET energy_low_wh = ?, energy_high_wh = ?, cost = ?, currency = ? WHERE id = ?",
            (wh_low, wh_high, cost, currency, tx_id))
        self._db.commit()

    def open_sessions(self, charger_id: str) -> list[dict]:
        rows = self._db.execute(
            "SELECT * FROM sessions WHERE charger_id = ? AND stop_ts IS NULL", (charger_id,))
        return [dict(r) for r in rows]

    def get_session(self, tx_id: int) -> dict | None:
        row = self._db.execute("SELECT * FROM sessions WHERE id = ?", (tx_id,)).fetchone()
        return dict(row) if row else None

    def recent_sessions(self, limit: int = 20) -> list[dict]:
        rows = self._db.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,))
        out = []
        for r in rows:
            d = dict(r)
            energy = d["meter_stop"] - d["meter_start"] if d["meter_stop"] is not None else None
            # Negative = the meter was reset or replaced mid-session: unknown.
            d["energy_wh"] = energy if energy is not None and energy >= 0 else None
            out.append(d)
        return out

    def all_sessions(self) -> list[dict]:
        """Every session, oldest first, with its energy (for statistics and the export)."""
        rows = self._db.execute("SELECT * FROM sessions ORDER BY id")
        out = []
        for r in rows:
            d = dict(r)
            energy = d["meter_stop"] - d["meter_start"] if d["meter_stop"] is not None else None
            d["energy_wh"] = energy if energy is not None and energy >= 0 else None
            out.append(d)
        return out

    # -- samples: a session's power over time ----------------------------------
    def add_sample(self, tx_id: int, ts: str, power_w: float | None, energy_wh: float | None) -> None:
        self._db.execute("INSERT OR REPLACE INTO samples (tx_id, ts, power_w, energy_wh) VALUES (?, ?, ?, ?)",
                         (tx_id, ts, power_w, energy_wh))
        self._db.commit()

    def samples(self, tx_id: int) -> list[tuple[str, float | None, float | None]]:
        rows = self._db.execute("SELECT ts, power_w, energy_wh FROM samples WHERE tx_id = ? ORDER BY ts", (tx_id,))
        return [(r["ts"], r["power_w"], r["energy_wh"]) for r in rows]

    # -- the charger's connection history ----------------------------------------
    def add_connection(self, charger_id: str, ts: str, event: str) -> None:
        self._db.execute("INSERT INTO connections (charger_id, ts, event) VALUES (?, ?, ?)", (charger_id, ts, event))
        self._db.commit()

    def connections(self, charger_id: str, since: str) -> list[tuple[str, str]]:
        """(ts, event) from `since` on, plus the last one before it (the state at `since`)."""
        before = self._db.execute(
            "SELECT ts, event FROM connections WHERE charger_id = ? AND ts < ? ORDER BY ts DESC, id DESC LIMIT 1",
            (charger_id, since)).fetchall()
        rows = self._db.execute(
            "SELECT ts, event FROM connections WHERE charger_id = ? AND ts >= ? ORDER BY ts, id", (charger_id, since))
        return [(r["ts"], r["event"]) for r in before] + [(r["ts"], r["event"]) for r in rows]

    # -- who changed what --------------------------------------------------------
    def add_activity(self, ts: str, user: str | None, charger_id: str | None, action: str, detail: str | None) -> None:
        self._db.execute("INSERT INTO activity (ts, user, charger_id, action, detail) VALUES (?, ?, ?, ?, ?)",
                         (ts, user, charger_id, action, detail))
        self._db.commit()

    def activity(self, limit: int = 100) -> list[dict]:
        # config/probe only reads the charger (it was logged before 2026-12-06): not a change
        rows = self._db.execute("SELECT ts, user, charger_id, action, detail FROM activity "
                                "WHERE action != 'config/probe' ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    # -- accounts -------------------------------------------------------------------
    def get_user(self, name: str) -> dict | None:
        row = self._db.execute("SELECT * FROM users WHERE name = ?", (name,)).fetchone()
        return dict(row) if row else None

    def users(self) -> list[dict]:
        return [{"name": r["name"], "created": r["created"]}
                for r in self._db.execute("SELECT name, created FROM users ORDER BY name")]

    def set_user(self, name: str, salt: bytes, hash_: bytes, iterations: int, created: str) -> None:
        self._db.execute(
            "INSERT INTO users (name, salt, hash, iterations, created) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET salt = excluded.salt, hash = excluded.hash, "
            "iterations = excluded.iterations", (name, salt, hash_, iterations, created))
        self._db.commit()

    def delete_user(self, name: str) -> bool:
        cur = self._db.execute("DELETE FROM users WHERE name = ?", (name,))
        self._db.commit()
        return cur.rowcount > 0

    # -- upkeep and backup ------------------------------------------------------------
    def prune(self, now: "datetime") -> None:
        """Drop history older than the KEEP_* limits."""
        for table, days in (("samples", KEEP_SAMPLES_DAYS), ("connections", KEEP_CONNECTIONS_DAYS),
                            ("activity", KEEP_ACTIVITY_DAYS)):
            cutoff = (now - timedelta(days=days)).isoformat(timespec="seconds")
            self._db.execute(f"DELETE FROM {table} WHERE ts < ?", (cutoff,))   # table: from the list above
        self._db.commit()

    def backup(self) -> bytes:
        """A consistent copy of the whole database, as the bytes of an SQLite file."""
        copy = sqlite3.connect(":memory:")
        try:
            self._db.backup(copy)
            data = bytearray(copy.serialize())
            # The header still says WAL (bytes 18-19 = 2), which a copy opened from
            # memory or on another computer without its -wal file can trip over:
            # mark it as an ordinary rollback-journal database.
            data[18:20] = b"\x01\x01"
            return bytes(data)
        finally:
            copy.close()

    # -- settings -----------------------------------------------------------
    def get_setting(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        self._db.commit()

    def delete_setting(self, key: str) -> None:
        self._db.execute("DELETE FROM settings WHERE key = ?", (key,))
        self._db.commit()

    # What the server keeps per charger, as "<name>:<charger id>".
    CHARGER_SETTINGS = ("limit_a", "watts_per_amp", "resume_a", "pause_until", "pause_reason",
                        "goal", "goal_last", "tariff_handled")

    def forget_charger(self, charger_id: str, stop_ts: str) -> None:
        """A removed charger: its settings go, the history stays (open sessions are closed)."""
        self._db.executemany("DELETE FROM settings WHERE key = ?",
                             [(f"{name}:{charger_id}",) for name in self.CHARGER_SETTINGS])
        self._db.execute("UPDATE sessions SET stop_ts = ?, stop_reason = 'Other' "
                         "WHERE charger_id = ? AND stop_ts IS NULL", (stop_ts, charger_id))
        self._db.commit()


class AsyncStore:
    """The Store, run on one worker thread: a commit waits for the SD card, and the
    event loop (websocket pings, the web UI, other chargers) must not wait with it.
    One thread also means the calls never overlap."""

    def __init__(self, store: Store):
        self.sync = store
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db")

    async def _run(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._pool, fn, *args)

    async def start_session(self, *args) -> tuple[int, bool]:
        return await self._run(self.sync.start_session, *args)

    async def stop_session(self, *args) -> bool:
        return await self._run(self.sync.stop_session, *args)

    async def close_session(self, *args) -> None:
        await self._run(self.sync.close_session, *args)

    async def delete_session(self, *args) -> None:
        await self._run(self.sync.delete_session, *args)

    async def save_split(self, *args) -> None:
        await self._run(self.sync.save_split, *args)

    async def open_sessions(self, charger_id: str) -> list[dict]:
        return await self._run(self.sync.open_sessions, charger_id)

    async def get_session(self, tx_id: int) -> dict | None:
        return await self._run(self.sync.get_session, tx_id)

    async def recent_sessions(self, limit: int = 20) -> list[dict]:
        return await self._run(self.sync.recent_sessions, limit)

    def __getattr__(self, name):
        """Every other Store method, run on the worker thread."""
        fn = getattr(self.sync, name)
        if not callable(fn) or name.startswith("_"):
            raise AttributeError(name)

        async def call(*args):
            return await self._run(fn, *args)
        return call

    async def get_setting(self, key: str) -> str | None:
        return await self._run(self.sync.get_setting, key)

    async def set_setting(self, key: str, value: str) -> None:
        await self._run(self.sync.set_setting, key, value)

    async def delete_setting(self, key: str) -> None:
        await self._run(self.sync.delete_setting, key)

    def close(self) -> None:
        self._pool.shutdown(wait=True)
        self.sync.close()
