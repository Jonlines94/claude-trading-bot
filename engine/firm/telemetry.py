"""Runtime telemetry for the virtual firm office.

This module observes real engine work. It never initiates or authorises trades.
"""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from .. import registry

DEPARTMENTS = (
    ("board", "Board", "Executive oversight"),
    ("research", "Research", "Signals and strategy research"),
    ("data_ops", "Data Operations", "Market data quality"),
    ("compliance", "Compliance", "Hard-rule checks"),
    ("risk", "Risk", "Exposure and position sizing"),
    ("cio", "CIO Office", "Portfolio allocation"),
    ("ai_committee", "Investment Committee", "AI review and veto"),
    ("buy_desk", "Buy Desk", "Approved entries"),
    ("sell_desk", "Sell Desk", "Exits and protective orders"),
    ("operations", "Operations", "Broker reconciliation"),
    ("internal_audit", "Internal Audit", "Live versus expected performance"),
    ("reporting", "Reporting", "Firm reporting"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS firm_agent_runtime (
  dept TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'monitoring',
  task_id TEXT,
  task TEXT,
  started TEXT,
  updated TEXT NOT NULL,
  completed TEXT,
  last_event TEXT,
  last_decision TEXT,
  last_error TEXT,
  metadata TEXT NOT NULL DEFAULT '{}'
)
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure():
    with registry.conn() as conn:
        conn.execute(SCHEMA)


def _write(dept: str, **fields):
    """Best-effort: a telemetry failure (e.g. a locked database) must never block a trade or a sale."""
    try:
        _write_unsafe(dept, **fields)
    except Exception as exc:                          # noqa: BLE001
        import logging
        logging.getLogger("telemetry").warning("telemetry write skipped for %s: %s", dept, exc)


def _write_unsafe(dept: str, **fields):
    _ensure()
    allowed = {
        "status", "task_id", "task", "started", "updated", "completed",
        "last_event", "last_decision", "last_error", "metadata",
    }
    fields = {k: v for k, v in fields.items() if k in allowed}
    fields["updated"] = _now()
    with registry.conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO firm_agent_runtime(dept, updated) VALUES(?, ?)",
            (dept, fields["updated"]),
        )
        if fields:
            assignments = ", ".join(f"{k}=?" for k in fields)
            conn.execute(
                f"UPDATE firm_agent_runtime SET {assignments} WHERE dept=?",
                (*fields.values(), dept),
            )


def record_memo(dept: str, kind: str, subject: str, decision: str = "",
                body: dict | None = None, book: str = ""):
    """Record an observed engine event without implying that the department is busy."""
    if dept not in {d[0] for d in DEPARTMENTS}:
        return
    payload = {"kind": kind, "subject": subject, "book": book}
    _write(
        dept,
        status="attention" if kind == "escalation" or decision in ("error", "breaks", "decay") else "monitoring",
        task=subject[:240],
        last_event=f"{kind}: {subject}"[:300],
        last_decision=str(decision or "")[:120],
        last_error=str((body or {}).get("error", ""))[:500],
        metadata=json.dumps(payload, default=str),
    )


@contextmanager
def agent_task(dept: str, task: str, metadata: dict | None = None):
    """Mark a genuine synchronous engine operation as running for its duration."""
    task_id = f"{dept}-{time.time_ns()}"
    _write(
        dept, status="working", task_id=task_id, task=str(task)[:240],
        started=_now(), last_error="", metadata=json.dumps(metadata or {}, default=str),
    )
    try:
        yield task_id
    except Exception as exc:
        _write(dept, status="error", task_id=task_id, task=str(task)[:240],
               completed=_now(), last_error=f"{type(exc).__name__}: {exc}"[:500])
        raise
    else:
        _write(dept, status="completed", task_id=task_id, task=str(task)[:240],
               completed=_now())


def snapshot():
    """Return runtime state and a short, truthful description of each department."""
    _ensure()
    with registry.conn() as conn:
        rows = {r["dept"]: dict(r) for r in conn.execute("SELECT * FROM firm_agent_runtime").fetchall()}
    now = datetime.now(timezone.utc)
    departments = []
    for key, name, role in DEPARTMENTS:
        row = rows.get(key, {})
        status = row.get("status", "monitoring")
        updated = row.get("updated")
        age = None
        if updated:
            try:
                age = max(0, int((now - datetime.fromisoformat(updated)).total_seconds()))
            except (TypeError, ValueError):
                pass
        # A persisted 'working' state can only be trusted while its heartbeat is fresh.
        if status == "working" and (age is None or age > 90):
            status = "stale"
        try:
            metadata = json.loads(row.get("metadata") or "{}")
        except (TypeError, ValueError):
            metadata = {}
        departments.append({
            "id": key, "name": name, "role": role, "status": status,
            "current_task": row.get("task") or "Awaiting next scheduled task",
            "task_id": row.get("task_id"), "started": row.get("started"),
            "completed": row.get("completed"), "updated": updated,
            "seconds_since_update": age, "last_event": row.get("last_event"),
            "last_decision": row.get("last_decision"), "last_error": row.get("last_error"),
            "metadata": metadata,
        })
    return {"generated_at": _now(), "departments": departments}
