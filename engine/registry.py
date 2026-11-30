"""Trade & model registry — versions, validation reports, research tickets, live trades, events.

SQLite file in data/ (swap for PostgreSQL later if you want; the schema is plain SQL).
"""
from __future__ import annotations
import json
import sqlite3
from datetime import datetime, timezone

from . import DATA_DIR

DB = DATA_DIR / "registry.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS versions(
  id TEXT PRIMARY KEY, line TEXT, n INTEGER, parent TEXT, spec TEXT, status TEXT,
  change_note TEXT, hypothesis TEXT, report TEXT, created TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS tickets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, version TEXT, issue TEXT, hypothesis TEXT,
  implementation TEXT, candidate TEXT, status TEXT, agent_log TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS live_trades(
  id INTEGER PRIMARY KEY AUTOINCREMENT, version TEXT, mode TEXT, record TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, level TEXT, source TEXT, message TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    return c


def _row(r):
    if r is None:
        return None
    d = dict(r)
    for k in ("spec", "report", "agent_log", "record", "candidate"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except (TypeError, json.JSONDecodeError):
                pass
    return d


# ---------------------------------------------------------------- versions
def add_version(line: str, spec: dict, parent: str | None, status="candidate",
                change_note="", hypothesis="") -> str:
    with conn() as c:
        n = (c.execute("SELECT MAX(n) FROM versions WHERE line=?", (line,)).fetchone()[0] or 0) + 1
        vid = f"{line}_v{n}"
        c.execute("INSERT INTO versions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                  (vid, line, n, parent, json.dumps(spec), status, change_note, hypothesis,
                   None, now(), now()))
    return vid


def get_version(vid: str):
    with conn() as c:
        return _row(c.execute("SELECT * FROM versions WHERE id=?", (vid,)).fetchone())


def versions(line: str | None = None):
    with conn() as c:
        q = "SELECT * FROM versions" + (" WHERE line=?" if line else "") + " ORDER BY line, n"
        return [_row(r) for r in c.execute(q, (line,) if line else ())]


def set_status(vid: str, status: str):
    with conn() as c:
        c.execute("UPDATE versions SET status=?, updated=? WHERE id=?", (status, now(), vid))


def set_report(vid: str, report: dict):
    with conn() as c:
        c.execute("UPDATE versions SET report=?, status=?, updated=? WHERE id=?",
                  (json.dumps(report, default=str),
                   "approved" if report["status"] == "APPROVED" else "rejected", now(), vid))


def champion(line: str):
    """The best approved (or currently deployed) version in a line."""
    with conn() as c:
        r = c.execute("""SELECT * FROM versions WHERE line=? AND status IN
                      ('deployed_live','deployed_paper','approved','champion','frontier')
                      ORDER BY n DESC LIMIT 1""", (line,)).fetchone()
        return _row(r)


def deployed():
    with conn() as c:
        return [_row(r) for r in c.execute(
            "SELECT * FROM versions WHERE status IN ('deployed_paper','deployed_live')")]


# ---------------------------------------------------------------- tickets
def add_ticket(version, issue, hypothesis, implementation, candidate, status, agent_log):
    with conn() as c:
        cur = c.execute("INSERT INTO tickets(version,issue,hypothesis,implementation,candidate,"
                        "status,agent_log,created) VALUES(?,?,?,?,?,?,?,?)",
                        (version, issue, hypothesis, implementation, json.dumps(candidate, default=str), status,
                         json.dumps(agent_log, default=str), now()))
        return cur.lastrowid


def update_ticket(tid, **kw):
    with conn() as c:
        for k, v in kw.items():
            c.execute(f"UPDATE tickets SET {k}=? WHERE id=?",
                      (json.dumps(v, default=str) if isinstance(v, (dict, list)) else v, tid))


def tickets(limit=50):
    with conn() as c:
        return [_row(r) for r in c.execute("SELECT * FROM tickets ORDER BY id DESC LIMIT ?", (limit,))]


# ---------------------------------------------------------------- live/paper trades + events
def log_trade(version, mode, record: dict):
    with conn() as c:
        c.execute("INSERT INTO live_trades(version,mode,record,created) VALUES(?,?,?,?)",
                  (version, mode, json.dumps(record, default=str), now()))


def live_trades(limit=200):
    with conn() as c:
        return [_row(r) for r in c.execute("SELECT * FROM live_trades ORDER BY id DESC LIMIT ?", (limit,))]


def event(level, source, message):
    print(f"[{level}] {source}: {message}")
    with conn() as c:
        c.execute("INSERT INTO events(level,source,message,created) VALUES(?,?,?,?)",
                  (level, source, message, now()))


def events(limit=100):
    with conn() as c:
        return [_row(r) for r in c.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))]


def get_state(key, default=None):
    with conn() as c:
        r = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default


def set_state(key, value):
    with conn() as c:
        c.execute("INSERT INTO state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value, default=str)))
