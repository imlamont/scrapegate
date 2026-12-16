"""SQLite persistence: usage ledger, response cache, domain levels, request log, crawl jobs."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    provider TEXT NOT NULL,
    op TEXT NOT NULL,
    credits REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'final',   -- reserved | final | adjustment
    note TEXT
);
CREATE INDEX IF NOT EXISTS ix_ledger_provider_ts ON usage_ledger(provider, ts);

CREATE TABLE IF NOT EXISTS cache (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    expires REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS domain_level (
    domain TEXT PRIMARY KEY,
    level INTEGER NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS request_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    key_name TEXT,
    op TEXT NOT NULL,
    provider TEXT,
    ok INTEGER NOT NULL,
    cached INTEGER NOT NULL DEFAULT 0,
    credits REAL NOT NULL DEFAULT 0,
    latency_ms INTEGER,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS crawl_job (
    id TEXT PRIMARY KEY,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    data TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS remote_usage (
    provider TEXT PRIMARY KEY,
    ts REAL NOT NULL,
    data TEXT NOT NULL
);
"""


class DB:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.executescript(SCHEMA)
        # Reservations left behind by a crash are released on startup.
        await self.conn.execute("DELETE FROM usage_ledger WHERE status='reserved'")
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    @property
    def c(self) -> aiosqlite.Connection:
        assert self.conn is not None, "DB not connected"
        return self.conn

    # ---- usage ledger ----
    async def used_since(self, provider: str, since: float) -> float:
        cur = await self.c.execute(
            "SELECT COALESCE(SUM(credits),0) FROM usage_ledger WHERE provider=? AND ts>=?",
            (provider, since),
        )
        row = await cur.fetchone()
        return float(row[0])

    async def reserve(self, provider: str, op: str, credits: float) -> int:
        cur = await self.c.execute(
            "INSERT INTO usage_ledger(ts,provider,op,credits,status) VALUES(?,?,?,?, 'reserved')",
            (time.time(), provider, op, credits),
        )
        await self.c.commit()
        return int(cur.lastrowid)

    async def finalize(self, ledger_id: int, credits: float, note: str | None = None) -> None:
        await self.c.execute(
            "UPDATE usage_ledger SET credits=?, status='final', note=? WHERE id=?",
            (credits, note, ledger_id),
        )
        await self.c.commit()

    async def release(self, ledger_id: int) -> None:
        await self.c.execute("DELETE FROM usage_ledger WHERE id=?", (ledger_id,))
        await self.c.commit()

    async def adjust(self, provider: str, credits: float, note: str) -> None:
        await self.c.execute(
            "INSERT INTO usage_ledger(ts,provider,op,credits,status,note) VALUES(?,?,?,?,'adjustment',?)",
            (time.time(), provider, "reconcile", credits, note),
        )
        await self.c.commit()

    async def set_remote_usage(self, provider: str, data: dict[str, Any]) -> None:
        await self.c.execute(
            "INSERT OR REPLACE INTO remote_usage(provider,ts,data) VALUES(?,?,?)",
            (provider, time.time(), json.dumps(data)),
        )
        await self.c.commit()

    async def get_remote_usage(self) -> dict[str, dict[str, Any]]:
        cur = await self.c.execute("SELECT provider, ts, data FROM remote_usage")
        return {r["provider"]: {"checked_at": r["ts"], **json.loads(r["data"])} for r in await cur.fetchall()}

    # ---- cache ----
    async def cache_get(self, key: str) -> Any | None:
        cur = await self.c.execute("SELECT value, expires FROM cache WHERE key=?", (key,))
        row = await cur.fetchone()
        if not row:
            return None
        if row["expires"] < time.time():
            await self.c.execute("DELETE FROM cache WHERE key=?", (key,))
            await self.c.commit()
            return None
        return json.loads(row["value"])

    async def cache_set(self, key: str, value: Any, ttl: int) -> None:
        await self.c.execute(
            "INSERT OR REPLACE INTO cache(key,value,expires) VALUES(?,?,?)",
            (key, json.dumps(value), time.time() + ttl),
        )
        await self.c.commit()

    async def cache_purge(self) -> None:
        await self.c.execute("DELETE FROM cache WHERE expires<?", (time.time(),))
        await self.c.commit()

    # ---- domain rudeness level memory ----
    async def level_get(self, domain: str, max_age: float = 7 * 86400) -> int | None:
        cur = await self.c.execute("SELECT level, ts FROM domain_level WHERE domain=?", (domain,))
        row = await cur.fetchone()
        if row and row["ts"] > time.time() - max_age:
            return int(row["level"])
        return None

    async def level_set(self, domain: str, level: int) -> None:
        await self.c.execute(
            "INSERT OR REPLACE INTO domain_level(domain,level,ts) VALUES(?,?,?)",
            (domain, level, time.time()),
        )
        await self.c.commit()

    # ---- request log ----
    async def log_request(self, *, key_name: str | None, op: str, provider: str | None, ok: bool,
                          cached: bool, credits: float, latency_ms: int, detail: str | None = None) -> None:
        await self.c.execute(
            "INSERT INTO request_log(ts,key_name,op,provider,ok,cached,credits,latency_ms,detail)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (time.time(), key_name, op, provider, int(ok), int(cached), credits, latency_ms, detail),
        )
        await self.c.commit()

    # ---- crawl jobs ----
    async def crawl_save(self, job_id: str, data: dict[str, Any]) -> None:
        now = time.time()
        await self.c.execute(
            "INSERT INTO crawl_job(id,created,updated,data) VALUES(?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET updated=excluded.updated, data=excluded.data",
            (job_id, now, now, json.dumps(data)),
        )
        await self.c.commit()

    async def crawl_get(self, job_id: str) -> dict[str, Any] | None:
        cur = await self.c.execute("SELECT data FROM crawl_job WHERE id=?", (job_id,))
        row = await cur.fetchone()
        return json.loads(row["data"]) if row else None
