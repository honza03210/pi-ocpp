"""SQLite storage: charging sessions (transaction ids) and a few persisted settings."""
from __future__ import annotations

import sqlite3

SCHEMA = """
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
"""


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

    # -- sessions -----------------------------------------------------------
    def start_session(self, charger_id: str, connector_id: int, id_tag: str,
                      start_ts: str, meter_start: int) -> int:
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
        return int(cur.lastrowid)

    def stop_session(self, tx_id: int, stop_ts: str, meter_stop: int, reason: str) -> None:
        self._db.execute(
            "UPDATE sessions SET stop_ts = ?, meter_stop = ?, stop_reason = ? WHERE id = ?",
            (stop_ts, meter_stop, reason, tx_id))
        self._db.commit()

    def close_session(self, tx_id: int, stop_ts: str, reason: str) -> None:
        """End a session whose StopTransaction never arrived (energy unknown)."""
        self._db.execute(
            "UPDATE sessions SET stop_ts = ?, stop_reason = ? WHERE id = ? AND stop_ts IS NULL",
            (stop_ts, reason, tx_id))
        self._db.commit()

    def open_sessions(self, charger_id: str) -> list[dict]:
        rows = self._db.execute(
            "SELECT * FROM sessions WHERE charger_id = ? AND stop_ts IS NULL", (charger_id,))
        return [dict(r) for r in rows]

    def recent_sessions(self, limit: int = 20) -> list[dict]:
        rows = self._db.execute("SELECT * FROM sessions ORDER BY id DESC LIMIT ?", (limit,))
        out = []
        for r in rows:
            d = dict(r)
            d["energy_wh"] = (d["meter_stop"] - d["meter_start"]) if d["meter_stop"] is not None else None
            out.append(d)
        return out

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
