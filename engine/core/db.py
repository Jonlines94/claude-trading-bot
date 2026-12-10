"""Platform database: one SQLite file (WAL) with versioned, forward-only migrations.

SQLite is kept deliberately: the engine is a single private process on one machine, the existing
registry already uses it, and it needs no extra service. All access goes through `conn()` so a move
to PostgreSQL later only touches this module and the SQL dialect of the migrations.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .. import DATA_DIR

_LOCK = threading.RLock()


def db_path() -> Path:
    return Path(os.environ.get("PLATFORM_DB") or (DATA_DIR / "platform.db"))


MIGRATIONS: list[tuple[int, str, str]] = [
    (1, "events, agents, audit", """
    CREATE TABLE events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, type TEXT NOT NULL, source TEXT NOT NULL,
        mode TEXT, correlation_id TEXT, payload TEXT NOT NULL);
    CREATE INDEX ix_events_type ON events(type, id);
    CREATE INDEX ix_events_corr ON events(correlation_id);
    CREATE TABLE agent_state(
        agent TEXT PRIMARY KEY, department TEXT NOT NULL, state TEXT NOT NULL, task TEXT,
        correlation_id TEXT, since REAL NOT NULL, last_error TEXT, runs INTEGER DEFAULT 0, failures INTEGER DEFAULT 0);
    CREATE TABLE agent_runs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT NOT NULL, correlation_id TEXT, started REAL, finished REAL,
        status TEXT, inputs TEXT, outputs TEXT, error TEXT, confidence REAL, evidence TEXT);
    CREATE INDEX ix_runs_agent ON agent_runs(agent, id);
    CREATE TABLE audit(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
        target TEXT, detail TEXT, ip TEXT);
    """),
    (2, "users and sessions", """
    CREATE TABLE users(
        id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('admin','trader','viewer')), created REAL NOT NULL, disabled INTEGER DEFAULT 0);
    CREATE TABLE sessions(
        token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), csrf TEXT NOT NULL,
        created REAL NOT NULL, expires REAL NOT NULL, ip TEXT, ua TEXT);
    """),
    (3, "orders, fills, positions, equity", """
    CREATE TABLE orders(
        client_order_id TEXT PRIMARY KEY, broker_order_id TEXT, mode TEXT NOT NULL, symbol TEXT NOT NULL,
        side TEXT NOT NULL, qty REAL NOT NULL, type TEXT NOT NULL, tif TEXT NOT NULL, limit_price REAL, stop_price REAL,
        take_profit REAL, stop_loss REAL, status TEXT NOT NULL, filled_qty REAL DEFAULT 0, filled_avg_price REAL,
        decision_price REAL, proposal_id TEXT, strategy TEXT, purpose TEXT, created REAL NOT NULL, updated REAL NOT NULL,
        last_error TEXT, raw TEXT);
    CREATE INDEX ix_orders_status ON orders(mode, status);
    CREATE TABLE fills(
        id TEXT PRIMARY KEY, client_order_id TEXT NOT NULL, mode TEXT NOT NULL, symbol TEXT NOT NULL, side TEXT NOT NULL,
        qty REAL NOT NULL, price REAL NOT NULL, ts REAL NOT NULL, commission REAL DEFAULT 0, strategy TEXT, source TEXT NOT NULL);
    CREATE INDEX ix_fills_mode ON fills(mode, ts);
    CREATE TABLE positions(
        mode TEXT NOT NULL, symbol TEXT NOT NULL, qty REAL NOT NULL, avg_price REAL NOT NULL, market_price REAL,
        stop REAL, target REAL, strategy TEXT, opened REAL, updated REAL NOT NULL, PRIMARY KEY(mode, symbol));
    CREATE TABLE equity(
        mode TEXT NOT NULL, ts REAL NOT NULL, equity REAL NOT NULL, cash REAL, buying_power REAL, source TEXT,
        PRIMARY KEY(mode, ts));
    CREATE TABLE trades(
        id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT NOT NULL, symbol TEXT NOT NULL, strategy TEXT, qty REAL NOT NULL,
        entry_price REAL NOT NULL, exit_price REAL NOT NULL, opened REAL, closed REAL NOT NULL, pnl REAL NOT NULL,
        r_multiple REAL, reason TEXT, proposal_id TEXT);
    """),
    (4, "research, intel, alerts, strategies", """
    CREATE TABLE scans(
        id INTEGER PRIMARY KEY AUTOINCREMENT, started REAL, finished REAL, provider TEXT, freshness TEXT,
        symbols INTEGER, found INTEGER, criteria TEXT, status TEXT, error TEXT);
    CREATE TABLE opportunities(
        id TEXT PRIMARY KEY, scan_id INTEGER, ts REAL, symbol TEXT, company TEXT, setup TEXT, price REAL, change_pct REAL,
        volume REAL, entry REAL, stop REAL, targets TEXT, rr REAL, confidence REAL, confidence_n INTEGER,
        evidence TEXT, indicators TEXT, status TEXT, data_asof TEXT, provider TEXT);
    CREATE INDEX ix_opps_ts ON opportunities(ts);
    CREATE TABLE proposals(
        id TEXT PRIMARY KEY, ts REAL, opportunity_id TEXT, symbol TEXT, strategy TEXT, mode TEXT, side TEXT, qty REAL,
        entry REAL, stop REAL, target REAL, status TEXT, decision TEXT, reasons TEXT, steps TEXT);
    CREATE TABLE news(
        id TEXT PRIMARY KEY, provider TEXT, published REAL, headline TEXT, summary TEXT, url TEXT, source TEXT,
        tickers TEXT, sentiment TEXT, score REAL, kind TEXT, fetched REAL);
    CREATE INDEX ix_news_pub ON news(published);
    CREATE TABLE congress(
        id TEXT PRIMARY KEY, provider TEXT, chamber TEXT, member TEXT, ticker TEXT, asset TEXT, tx_type TEXT,
        amount_low REAL, amount_high REAL, tx_date TEXT, filed_date TEXT, delay_days INTEGER, url TEXT, fetched REAL);
    CREATE TABLE alert_rules(
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, symbol TEXT, params TEXT NOT NULL,
        channels TEXT NOT NULL DEFAULT '["app"]', enabled INTEGER DEFAULT 1, once INTEGER DEFAULT 1,
        created REAL, last_fired REAL, owner TEXT);
    CREATE TABLE alerts(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, rule_id INTEGER, level TEXT, symbol TEXT, message TEXT,
        data TEXT, delivered TEXT, acknowledged INTEGER DEFAULT 0);
    CREATE TABLE strategies(
        name TEXT NOT NULL, version INTEGER NOT NULL, params TEXT NOT NULL, status TEXT NOT NULL,
        created REAL, parent INTEGER, notes TEXT, metrics TEXT, approved_by TEXT, approved REAL,
        PRIMARY KEY(name, version));
    CREATE TABLE backtests(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, strategy TEXT, version INTEGER, params TEXT, period TEXT,
        metrics TEXT, equity TEXT, trades TEXT, oos TEXT, status TEXT);
    CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT, updated REAL);
    """),
]


def _connect() -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, timeout=30, check_same_thread=False, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=30000")
    return c


_MIGRATED: set[str] = set()


def migrate() -> list[int]:
    """Apply pending migrations; returns the versions applied. Idempotent."""
    applied = []
    with _LOCK:
        c = _connect()
        try:
            c.execute("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, name TEXT, applied REAL)")
            have = {r[0] for r in c.execute("SELECT version FROM schema_migrations")}
            for v, name, sql in MIGRATIONS:
                if v in have:
                    continue
                c.execute("BEGIN")
                try:
                    for stmt in [s for s in sql.split(";") if s.strip()]:
                        c.execute(stmt)
                    c.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (v, name, time.time()))
                    c.execute("COMMIT")
                except Exception:
                    c.execute("ROLLBACK")
                    raise
                applied.append(v)
        finally:
            c.close()
        _MIGRATED.add(str(db_path()))
    return applied


@contextmanager
def conn():
    if str(db_path()) not in _MIGRATED:
        migrate()
    c = _connect()
    try:
        yield c
    finally:
        c.close()


def q(sql: str, args=()) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(sql, args)]


def one(sql: str, args=()) -> dict | None:
    r = q(sql, args)
    return r[0] if r else None


def x(sql: str, args=()) -> int:
    with _LOCK, conn() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid


def j(v) -> str:
    return json.dumps(v, default=str, separators=(",", ":"))


def kv_get(key: str, default=None):
    r = one("SELECT value FROM kv WHERE key=?", (key,))
    return json.loads(r["value"]) if r else default


def kv_set(key: str, value) -> None:
    x("INSERT INTO kv(key,value,updated) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated=excluded.updated",
      (key, j(value), time.time()))


def audit(actor: str, action: str, target: str = "", detail=None, ip: str = "") -> None:
    x("INSERT INTO audit(ts,actor,action,target,detail,ip) VALUES(?,?,?,?,?,?)",
      (time.time(), actor, action, target, j(detail or {}), ip))
