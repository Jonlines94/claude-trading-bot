"""Strategy versions. A version is a frozen set of parameters with a status:
candidate → (backtested) → approved → retired. Only approved versions trade. A candidate can only be
approved by an admin after a walk-forward backtest shows it at least matching its parent out of
sample — nothing changes live parameters automatically."""
from __future__ import annotations

import json
import time

from ..core import db
from ..core.events import E, publish
from ..signals.setups import SETUPS


def seed() -> None:
    for name, p in SETUPS.items():
        if not db.one("SELECT 1 FROM strategies WHERE name=?", (name,)):
            db.x("INSERT INTO strategies(name,version,params,status,created,notes,approved_by,approved) VALUES(?,?,?,?,?,?,?,?)",
                 (name, 1, db.j(p), "approved", time.time(),
                  "Initial version: rules as measured in the confidence calibration (2005–2018 in-sample, 2019+ out-of-sample)",
                  "seed", time.time()))


def _row(r):
    if r:
        r = dict(r)
        r["params"] = json.loads(r["params"])
        r["metrics"] = json.loads(r["metrics"]) if r.get("metrics") else None
    return r


def active(name: str) -> dict | None:
    seed()
    return _row(db.one("SELECT * FROM strategies WHERE name=? AND status='approved' ORDER BY version DESC LIMIT 1", (name,)))


def all_versions() -> list[dict]:
    seed()
    return [_row(r) for r in db.q("SELECT * FROM strategies ORDER BY name, version")]


def propose(name: str, params: dict, notes: str, actor: str) -> dict:
    parent = active(name)
    if not parent:
        raise ValueError("unknown strategy")
    allowed = set(parent["params"])
    bad = set(params) - allowed
    if bad:
        raise ValueError(f"unknown parameters: {sorted(bad)}")
    v = db.one("SELECT MAX(version) v FROM strategies WHERE name=?", (name,))["v"] + 1
    db.x("INSERT INTO strategies(name,version,params,status,created,parent,notes) VALUES(?,?,?,?,?,?,?)",
         (name, v, db.j({**parent["params"], **params}), "candidate", time.time(), parent["version"], notes))
    db.audit(actor, "strategy_propose", f"{name} v{v}", params)
    publish(E.STRATEGY_CANDIDATE, "strategy", {"name": name, "version": v, "changes": params, "notes": notes})
    return _row(db.one("SELECT * FROM strategies WHERE name=? AND version=?", (name, v)))


def record_test(name: str, version: int, metrics: dict) -> None:
    db.x("UPDATE strategies SET metrics=?, status=CASE WHEN status='candidate' THEN 'tested' ELSE status END WHERE name=? AND version=?",
         (db.j(metrics), name, version))


def approve(name: str, version: int, actor: str) -> dict:
    r = _row(db.one("SELECT * FROM strategies WHERE name=? AND version=?", (name, version)))
    if not r or r["status"] != "tested":
        raise ValueError("only a backtested candidate can be approved")
    parent = active(name)
    m, pm = r["metrics"] or {}, (parent or {}).get("metrics") or {}
    if pm and (m.get("oos", {}).get("expectancy_r") or -9) < (pm.get("oos", {}).get("expectancy_r") or -9):
        raise ValueError("candidate is worse than the current version out of sample")
    db.x("UPDATE strategies SET status='retired' WHERE name=? AND status='approved'", (name,))
    db.x("UPDATE strategies SET status='approved', approved_by=?, approved=? WHERE name=? AND version=?", (actor, time.time(), name, version))
    db.audit(actor, "strategy_approve", f"{name} v{version}", m)
    return active(name)
