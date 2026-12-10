"""Agent state registry. A state changes only when code is actually doing that work:
`with working("scanner", "ANALYSING", "Scanning 503 symbols"):` sets the state for the duration of the
block and puts it back to IDLE (or ERROR) afterwards. The 3D headquarters reads these states; nothing
here is animated on a timer.
"""
from __future__ import annotations

import time
from contextlib import contextmanager

from . import db
from .events import E, publish

STATES = {"IDLE", "ANALYSING", "RESEARCHING", "TRADING", "RISK_ALERT", "OFFLINE", "ERROR", "DISABLED"}

# agent → (department, floor, responsibility)
AGENTS: dict[str, tuple[str, int, str]] = {
    "operations":   ("Executive Operations", 1, "Runs the daily cycle and reports company status"),
    "market":       ("Market Intelligence", 2, "Market regime: trend, breadth and volatility of the US market"),
    "news":         ("Market Intelligence", 2, "Collects news and SEC filings and links them to tickers"),
    "congress":     ("Market Intelligence", 2, "Collects public congressional trade disclosures"),
    "scanner":      ("Market Intelligence", 2, "Scans NYSE/NASDAQ equities for technical setups"),
    "technical":    ("Trading Floor", 3, "Evaluates each setup's indicators and evidence"),
    "planner":      ("Trading Floor", 3, "Plans entry, stop, targets and size"),
    "entry_timer":  ("Trading Floor", 3, "Watches planned entries for their trigger conditions"),
    "execution":    ("Trading Floor", 3, "Sends approved, validated orders to the broker and tracks them"),
    "exits":        ("Trading Floor", 3, "Manages stops, targets and trailing exits on open trades"),
    "strategy":     ("Quantitative Research", 4, "Checks setups against tested strategy versions"),
    "timemachine":  ("Quantitative Research", 4, "Backtests strategies with walk-forward validation"),
    "performance":  ("Quantitative Research", 4, "Reviews closed trades and strategy health"),
    "risk":         ("Risk and Control", 5, "Independent, rule-based veto on every order"),
    "capital":      ("Risk and Control", 5, "Allocates capital and prevents over-allocation"),
    "alerts":       ("Risk and Control", 5, "Evaluates alert rules and sends notifications"),
    "monitor":      ("Technology and Infrastructure", 6, "Health of data, broker, AI provider, database and jobs"),
    "reconciler":   ("Technology and Infrastructure", 6, "Reconciles local orders and positions with the broker"),
}


def set_state(agent: str, state: str, task: str | None = None, correlation_id: str | None = None,
              error: str | None = None) -> None:
    assert state in STATES, state
    dept = AGENTS.get(agent, ("Unassigned", 0, ""))[0]
    now = time.time()
    db.x("""INSERT INTO agent_state(agent,department,state,task,correlation_id,since,last_error) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(agent) DO UPDATE SET state=excluded.state, task=excluded.task, correlation_id=excluded.correlation_id,
            since=excluded.since, last_error=COALESCE(excluded.last_error, agent_state.last_error)""",
         (agent, dept, state, task, correlation_id, now, error))
    publish(E.AGENT_STATE, agent, {"agent": agent, "department": dept, "floor": AGENTS.get(agent, ("", 0))[1],
                                   "state": state, "task": task, "error": error}, correlation_id=correlation_id)


@contextmanager
def working(agent: str, state: str, task: str, correlation_id: str | None = None):
    set_state(agent, state, task, correlation_id)
    try:
        yield
    except Exception as e:
        db.x("UPDATE agent_state SET failures=failures+1, runs=runs+1 WHERE agent=?", (agent,))
        set_state(agent, "ERROR", task, correlation_id, error=f"{type(e).__name__}: {e}"[:300])
        raise
    else:
        db.x("UPDATE agent_state SET runs=runs+1 WHERE agent=?", (agent,))
        set_state(agent, "IDLE", None, correlation_id)


def snapshot() -> list[dict]:
    have = {r["agent"]: r for r in db.q("SELECT * FROM agent_state")}
    out = []
    for a, (dept, floor, resp) in AGENTS.items():
        r = have.get(a) or {"agent": a, "department": dept, "state": "IDLE", "task": None, "since": None,
                            "last_error": None, "runs": 0, "failures": 0}
        out.append({**r, "floor": floor, "responsibility": resp})
    return out
