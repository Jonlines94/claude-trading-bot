"""Dashboard — FastAPI JSON API + single-page UI (static/index.html).

Read-mostly. The only actions exposed are: promote an APPROVED version to PAPER,
and the kill switch. Promotion to LIVE is CLI-only on purpose (lockbox + paper record checks).
"""
from __future__ import annotations
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from . import load_config, registry

app = FastAPI(title="Loop Engine")
CFG = load_config()
STATIC = Path(__file__).parent / "static"


def _slim(v):
    rep = v.get("report") or {}
    return {"id": v["id"], "line": v["line"], "n": v["n"], "parent": v["parent"], "status": v["status"],
            "change_note": v["change_note"], "hypothesis": v["hypothesis"], "created": v["created"],
            "verdict": rep.get("status"), "oos": rep.get("out_of_sample"), "is": rep.get("in_sample"),
            "passed": sum(c["passed"] for c in rep.get("checks", [])), "checks": len(rep.get("checks", []))}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/overview")
def overview():
    kill = Path(CFG["risk"]["kill_switch_path"]).exists()
    return {
        "symbol": CFG["market"]["symbol"], "interval": CFG["market"]["interval"],
        "testnet": CFG["exchange"]["testnet"], "provider": CFG["research"]["provider"],
        "versions": [_slim(v) for v in registry.versions()],
        "deployed": [_slim(v) for v in registry.deployed()],
        "heartbeat": {m: registry.get_state(f"heartbeat_{m}") for m in ("paper", "testnet", "live")},
        "positions": {f"{m}:{v['id']}": registry.get_state(f"position_{m}_{v['id']}")
                      for v in registry.deployed() for m in ("paper", "testnet", "live")},
        "sleeves": {f"{m}:{v['id']}": registry.get_state(f"sleeve_{m}_{v['id']}")
                    for v in registry.deployed() for m in ("paper", "testnet", "live")
                    if registry.get_state(f"sleeve_{m}_{v['id']}")},
        "allocations": registry.get_state("allocations_paper"),
        "portfolio_account": registry.get_state("paper_account_portfolio"),
        "loss_streak": max([registry.get_state(f"loss_streak_{v['id']}", 0) for v in registry.deployed()] or [0]),
        "kill_switch": kill,
        "tickets": registry.tickets(30),
        "trades": registry.live_trades(200),
        "events": registry.events(60),
    }


@app.get("/api/firm")
def firm():
    from .firm.backoffice import org_status
    from .firm.firm import memos
    return {"departments": org_status(CFG), "memos": memos(80)}


@app.get("/api/version/{vid}")
def version(vid: str):
    v = registry.get_version(vid)
    if not v:
        raise HTTPException(404)
    parent = registry.get_version(v["parent"]) if v["parent"] else None
    v["parent_report"] = {k: (parent.get("report") or {}).get(k) for k in ("equity_oos", "fingerprint", "out_of_sample")} if parent else None
    return v


@app.post("/api/promote/{vid}")
def promote(vid: str):
    v = registry.get_version(vid)
    if not v or (v.get("report") or {}).get("status") != "APPROVED":
        raise HTTPException(400, "Only APPROVED versions can be deployed.")
    for d in registry.deployed():
        if d["status"] == "deployed_paper":
            registry.set_status(d["id"], "approved")
    registry.set_status(vid, "deployed_paper")
    registry.set_state("allocations_paper", {vid: 1.0})
    registry.event("info", "dashboard", f"{vid} → deployed_paper")
    return {"ok": True}


@app.post("/api/kill/{on}")
def kill(on: int):
    p = Path(CFG["risk"]["kill_switch_path"])
    if on:
        p.touch()
    else:
        p.unlink(missing_ok=True)
        with registry.conn() as c:
            c.execute("UPDATE state SET value='0' WHERE key LIKE 'loss_streak%'")
    registry.event("warn" if on else "info", "dashboard", f"kill switch {'ON' if on else 'OFF'}")
    return {"kill_switch": bool(on)}
