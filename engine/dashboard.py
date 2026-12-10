"""Dashboard — FastAPI JSON API + single-page UI (static/index.html).

Read-mostly. The only actions exposed are: promote an APPROVED version to PAPER,
and the kill switch. Promotion to LIVE is CLI-only on purpose (lockbox + paper record checks).
"""
from __future__ import annotations
import hmac
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from . import load_config, registry
from .core import security

app = FastAPI(title="Loop Engine", docs_url=None, redoc_url=None, openapi_url=None)


PUBLIC = {"/healthz", "/login", "/api/auth/login", "/assets/auth.js", "/assets/login.css"}
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


@app.middleware("http")
async def access_control(request: Request, call_next):
    """Session login for every page and API route (health probe and login page are public).
    State-changing requests must carry the session's CSRF token in X-CSRF-Token."""
    path = request.url.path
    if path in PUBLIC:
        return await call_next(request)
    u = security.session_user(request.cookies.get(security.COOKIE))
    if not u:
        if path.startswith("/api/") or path.startswith("/ws"):
            return JSONResponse({"detail": "login required"}, status_code=401)
        return RedirectResponse(f"/login?next={path}", status_code=303)
    if request.method in UNSAFE and not hmac.compare_digest(request.headers.get("x-csrf-token", ""), u["csrf"]):
        return JSONResponse({"detail": "CSRF token missing or wrong"}, status_code=403)
    if not security.limiter.allow(("api", security.client_ip(request)), 900, 60):
        return JSONResponse({"detail": "too many requests"}, status_code=429)
    request.state.user = u
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    return response


@app.get("/healthz")
def healthz():
    return {"status": "ok"}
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
    """The control centre is the first screen; the 3D headquarters is one click away (/hq)."""
    return FileResponse(STATIC / "app.html")


@app.get("/office")
def office_page():
    """The earlier department office view (Firm HQ crypto/stock engines)."""
    return FileResponse(STATIC / "office.html")


@app.get("/dashboard")
def dashboard_page():
    """Original quantitative dashboard retained as a separate workspace."""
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


@app.get("/floor")
def floor_page():
    return FileResponse(STATIC / "office.html")


@app.get("/floor-legacy")
def floor_legacy_page():
    return FileResponse(STATIC / "floor.html")


@app.get("/firm")
def firm_page():
    return FileResponse(STATIC / "firm.html")


@app.get("/api/firm/full")
def firm_full(memo_limit: int = 3000, trade_limit: int = 5000):
    """Everything Firm HQ draws: memo trail, trades, book value history, open positions, settings."""
    from .firm.firm import memos
    memo_limit, trade_limit = max(0, min(memo_limit, 3000)), max(0, min(trade_limit, 5000))
    trades = [{"mode": t["mode"], **(t["record"] or {})} for t in registry.live_trades(trade_limit)] if trade_limit else []
    eq = {b: registry.get_state(f"equity_history_{b}", []) for b in ("crypto", "stocks")}
    pos = {"crypto": [], "stocks": []}
    for mode in ("paper", "testnet", "live"):
        for k, p in (registry.get_state(f"multi_positions_{mode}") or {}).items():
            s_, n = k.split("|")
            pos["crypto"].append({"symbol": s_, "strategy": n, "qty": p["qty"], "entry": p["entry"], "stop": p["stop"],
                                  "target": p.get("target"), "since": str(p.get("t0"))[:10], "last": p.get("last", p["entry"])})
    for mode in ("demo", "live"):
        for s_, p in (registry.get_state(f"stocks_{mode}") or {}).get("pos", {}).items():
            pos["stocks"].append({"symbol": s_, "strategy": CFG["stocks"].get("strategy"), "qty": p["qty"], "entry": p["entry"],
                                  "stop": p["stop"], "target": p.get("target"), "since": str(p.get("t0"))[:10],
                                  "last": p.get("last", p["entry"])})
    from .firm.firm import effective_settings
    return {"generated": registry.now()[:10], "start": (eq["crypto"] or eq["stocks"] or [[registry.now()[:10]]])[0][0],
            "memos": memos(memo_limit), "trades": trades, "equity": eq, "positions": pos, "config": effective_settings(CFG)}


@app.post("/api/firm/settings")
def firm_settings(patch: dict, user=Depends(security.need("admin"))):
    """Board-level overrides from Firm HQ (validated; stored in the registry, read by every department)."""
    allowed = {"ai_provider": lambda v: v in ("rules", "ollama", "anthropic"),
               "max_new": lambda v: isinstance(v, int) and 0 <= v <= 99,
               "blocked": lambda v: isinstance(v, list) and all(isinstance(x, str) and len(x) < 20 for x in v),
               "tiers_on": lambda v: isinstance(v, bool)}
    cur = registry.get_state("firm_overrides", {}) or {}
    for k, v in patch.items():
        if k not in allowed or not allowed[k](v):
            raise HTTPException(400, f"bad setting {k}")
        cur[k] = v
    registry.set_state("firm_overrides", cur)
    from .firm.firm import memo
    memo("board", "settings", "Board changed firm settings", "UPDATED", patch, to="all")
    return {"ok": True, "overrides": cur}


FIRM_DEPTS = {"research", "data_ops", "compliance", "risk", "cio", "ai_committee", "buy_desk",
              "sell_desk", "operations", "internal_audit", "reporting", "board"}


@app.post("/api/firm/note")
def firm_note(note: dict, user=Depends(security.need("trader"))):
    """A board note filed in the memo trail for a department. Record only: it never changes trading rules."""
    dept, text = note.get("dept"), str(note.get("text") or "").strip()
    if dept not in FIRM_DEPTS or not text or len(text) > 500:
        raise HTTPException(400, "need a known dept and 1-500 chars of text")
    from .firm.firm import memo
    memo("board", "note", text, "NOTED", {"dept": dept}, to=dept)
    return {"ok": True}


@app.get("/api/firm")
def firm():
    from .firm.backoffice import org_status
    from .firm.firm import memos
    return {"departments": org_status(CFG), "memos": memos(80)}


@app.get("/api/firm/runtime")
def firm_runtime():
    """Live operational state observed from actual engine tasks; read-only."""
    from .firm.telemetry import snapshot
    return snapshot()


@app.get("/api/version/{vid}")
def version(vid: str):
    v = registry.get_version(vid)
    if not v:
        raise HTTPException(404)
    parent = registry.get_version(v["parent"]) if v["parent"] else None
    v["parent_report"] = {k: (parent.get("report") or {}).get(k) for k in ("equity_oos", "fingerprint", "out_of_sample")} if parent else None
    return v


@app.post("/api/promote/{vid}")
def promote(vid: str, user=Depends(security.need("admin"))):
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
def kill(on: int, user=Depends(security.need("admin"))):
    p = Path(CFG["risk"]["kill_switch_path"])
    if on:
        p.touch()
    else:
        p.unlink(missing_ok=True)
        with registry.conn() as c:
            c.execute("UPDATE state SET value='0' WHERE key LIKE 'loss_streak%'")
    registry.event("warn" if on else "info", "dashboard", f"kill switch {'ON' if on else 'OFF'}")
    return {"kill_switch": bool(on)}


# ---------------------------------------------------------------- US equities platform (control centre, HQ, API)
from .api import platform as _platform  # noqa: E402

app.include_router(_platform.router)
_platform.mount_pages(app, STATIC)
