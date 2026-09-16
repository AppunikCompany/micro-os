"""Spawn registry and shared space.

The central idea of the whole system: a spawn is a *record*, not a process.
200 of them cost ~60 KB of RAM each here and a few hundred KB on disk. Nothing
runs until a spawn leases a worker.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

DATA = Path(__file__).parent.parent / "data"
PROFILES = DATA / "profiles"

SCHEMA = """
CREATE TABLE IF NOT EXISTS spawns (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    url         TEXT DEFAULT 'about:blank',
    title       TEXT DEFAULT '',
    status      TEXT DEFAULT 'idle',     -- idle | leased | running | error
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    storage     TEXT DEFAULT '',         -- Playwright storage_state JSON (cookies)
    namespace   BLOB,                    -- cloudpickled REPL variables
    history     TEXT DEFAULT '[]',       -- recent REPL entries
    last_frame  BLOB,                    -- last screencast JPEG, for the grid
    agent_on    INTEGER DEFAULT 0,
    agent_task  TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS shared (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    spawn   TEXT NOT NULL,
    ts      REAL NOT NULL,
    kind    TEXT NOT NULL,
    text    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_spawn ON events(spawn, id DESC);
"""


class Registry:
    def __init__(self, path: Path | None = None) -> None:
        DATA.mkdir(exist_ok=True)
        PROFILES.mkdir(exist_ok=True)
        self.path = path or (DATA / "microos.db")
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        # WAL lets the pooled workers read while the service writes.
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    # ---- spawns -------------------------------------------------------
    def create(self, name: str = "") -> str:
        sid = uuid.uuid4().hex[:8]
        now = time.time()
        self.db.execute(
            "INSERT INTO spawns (id,name,created_at,updated_at) VALUES (?,?,?,?)",
            (sid, name or f"spawn-{sid}", now, now),
        )
        self.db.commit()
        return sid

    def get(self, sid: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM spawns WHERE id=?", (sid,)).fetchone()

    def list(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM spawns ORDER BY created_at").fetchall()

    def update(self, sid: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ",".join(f"{k}=?" for k in fields)
        self.db.execute(
            f"UPDATE spawns SET {cols} WHERE id=?", (*fields.values(), sid)
        )
        self.db.commit()

    def delete(self, sid: str) -> None:
        self.db.execute("DELETE FROM spawns WHERE id=?", (sid,))
        self.db.execute("DELETE FROM events WHERE spawn=?", (sid,))
        self.db.commit()
        prof = PROFILES / sid
        if prof.exists():
            for f in prof.rglob("*"):
                if f.is_file():
                    f.unlink()

    def bulk_create(self, count: int, prefix: str = "box") -> list[str]:
        """Create many spawns at once -- this is the 200-box path."""
        now = time.time()
        rows, ids = [], []
        for i in range(count):
            sid = uuid.uuid4().hex[:8]
            ids.append(sid)
            rows.append((sid, f"{prefix}-{i + 1:03d}", now, now))
        self.db.executemany(
            "INSERT INTO spawns (id,name,created_at,updated_at) VALUES (?,?,?,?)", rows
        )
        self.db.commit()
        return ids

    # ---- events -------------------------------------------------------
    def log(self, sid: str, kind: str, text: str) -> None:
        self.db.execute(
            "INSERT INTO events (spawn,ts,kind,text) VALUES (?,?,?,?)",
            (sid, time.time(), kind, text[:4000]),
        )
        self.db.commit()

    def events(self, sid: str, limit: int = 50) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM events WHERE spawn=? ORDER BY id DESC LIMIT ?", (sid, limit)
        ).fetchall()

    # ---- shared space -------------------------------------------------
    def shared_get(self, key: str) -> Any:
        row = self.db.execute("SELECT value FROM shared WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def shared_set(self, key: str, value: Any) -> None:
        self.db.execute(
            "INSERT INTO shared (key,value,updated) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
            (key, json.dumps(value, default=str), time.time()),
        )
        self.db.commit()

    def shared_all(self) -> dict[str, Any]:
        return {
            r["key"]: json.loads(r["value"])
            for r in self.db.execute("SELECT key,value FROM shared")
        }

    def shared_del(self, key: str) -> None:
        self.db.execute("DELETE FROM shared WHERE key=?", (key,))
        self.db.commit()


class SharedSpace:
    """Dict-like view of the shared table, handed to REPL code as `shared`.

    Private by default, shared only when you type `shared` -- implicit
    cross-spawn mutable state across 200 boxes is a footgun.
    """

    def __init__(self, reg: Registry) -> None:
        self._reg = reg

    def __getitem__(self, k: str) -> Any:
        v = self._reg.shared_get(k)
        if v is None:
            raise KeyError(k)
        return v

    def __setitem__(self, k: str, v: Any) -> None:
        self._reg.shared_set(k, v)

    def __delitem__(self, k: str) -> None:
        self._reg.shared_del(k)

    def __contains__(self, k: str) -> bool:
        return self._reg.shared_get(k) is not None

    def get(self, k: str, default: Any = None) -> Any:
        v = self._reg.shared_get(k)
        return default if v is None else v

    def keys(self) -> list[str]:
        return list(self._reg.shared_all())

    def all(self) -> dict[str, Any]:
        return self._reg.shared_all()

    def __repr__(self) -> str:
        return f"<shared {self.keys()}>"
