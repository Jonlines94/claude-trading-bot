"""Private API for the control centre and the 3D headquarters. Every route needs a session (enforced
by the dashboard middleware, which also checks CSRF on writes); role checks are per route. Nothing
here returns credentials, and broker account ids are masked."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

from ..core import agentstate, db, events, security, settings
from ..market import calendar as cal
from ..market import data as md

router = APIRouter()
viewer, trader, admin = security.need("viewer"), security.need("trader"), security.need("admin")
JOBS: dict[str, dict] = {}


def svc():
    from ..desk import service
    return service.get()


def _job(kind: str, fn, *a, **kw) -> dict:
    jid = uuid.uuid4().hex[:10]
    JOBS[jid] = {"id": jid, "kind": kind, "status": "running", "started": time.time()}

    def run():
        try:
            JOBS[jid].update(status="done", result=fn(*a, **kw), finished=time.time())
        except Exception as e:
            JOBS[jid].update(status="error", error=f"{type(e).__name__}: {e}"[:400], finished=time.time())
    threading.Thread(target=run, daemon=True, name=f"job-{kind}").start()
    for k in [k for k, v in JOBS.items() if time.time() - v["started"] > 6 * 3600]:
        JOBS.pop(k, None)
    return JOBS[jid]


def _safe(fn, default=None):
    try:
        return fn()
    except Exception as e:
        return {"unavailable": True, "error": str(e)[:200]} if default is None else default


# ---------------------------------------------------------------- auth
@router.post("/api/auth/login")
def login(request: Request, response: Response, body: dict = Body(...)):
    ip = security.client_ip(request)
    if not security.limiter.allow(("login", ip), 10, 300):
        raise HTTPException(429, "too many login attempts; wait five minutes")
    r = security.login(str(body.get("username", ""))[:64], str(body.get("password", ""))[:256], ip, request.headers.get("user-agent", ""))
    if not r:
        raise HTTPException(401, "wrong username or password")
    token, info = r
    secure = os.environ.get("COOKIE_SECURE", "1") == "1" and request.url.scheme == "https"
    response.set_cookie(security.COOKIE, token, httponly=True, samesite="strict", secure=secure, max_age=int(security.SESSION_HOURS * 3600))
    response.set_cookie("hq_csrf", info["csrf"], httponly=False, samesite="strict", secure=secure, max_age=int(security.SESSION_HOURS * 3600))
    return {"username": info["username"], "role": info["role"]}


@router.post("/api/auth/logout")
def logout(request: Request, response: Response):
    security.logout(request.cookies.get(security.COOKIE))
    response.delete_cookie(security.COOKIE)
    response.delete_cookie("hq_csrf")
    return {"ok": True}


@router.get("/api/auth/me")
def me(u=Depends(viewer)):
    return {"username": u["username"], "role": u["role"]}


@router.post("/api/auth/users")
def create_user(body: dict = Body(...), u=Depends(admin)):
    try:
        uid = security.create_user(body["username"], body["password"], body.get("role", "viewer"))
    except (ValueError, KeyError) as e:
        raise HTTPException(400, str(e))
    db.audit(u["username"], "create_user", body["username"], {"role": body.get("role", "viewer")})
    return {"id": uid}


@router.get("/api/auth/users")
def list_users(u=Depends(admin)):
    return db.q("SELECT id, username, role, created, disabled FROM users")


# ---------------------------------------------------------------- overview & state
def _account():
    a = svc().oms.broker.account()
    return {"account": "…" + a.account_id[-4:], "equity": round(a.equity, 2), "cash": round(a.cash, 2),
            "buying_power": round(a.buying_power, 2), "last_equity": a.last_equity, "currency": a.currency,
            "daily_pnl": round(a.equity - a.last_equity, 2) if a.last_equity else None, "trading_blocked": a.trading_blocked}


def _positions():
    s = svc()
    out = []
    for p in s.oms.broker.positions():
        local = db.one("SELECT stop, strategy FROM positions WHERE mode=? AND symbol=?", (s.mode, p.symbol)) or {}
        mp = p.market_price or p.avg_entry_price
        out.append({"symbol": p.symbol, "company": md.company(p.symbol), "sector": md.sector(p.symbol), "qty": p.qty,
                    "avg_price": round(p.avg_entry_price, 2), "market_price": round(mp, 2), "value": round(mp * p.qty, 2),
                    "unrealised_pnl": round((mp - p.avg_entry_price) * p.qty, 2), "stop": local.get("stop"), "strategy": local.get("strategy")})
    return out


@router.get("/api/hq/overview")
def overview(u=Depends(viewer)):
    from ..desk import monitor
    from ..intel import alerts
    from ..risk import capital
    s = svc()
    acct = _safe(_account)
    pos = _safe(_positions, [])
    pend = db.q("SELECT side, qty-filled_qty AS qty, limit_price, stop_loss, strategy, decision_price FROM orders WHERE mode=? "
                "AND status IN ('submitted','accepted','partially_filled','uncertain')", (s.mode,))
    cap = capital.summary(acct["equity"], acct["cash"], acct["buying_power"], pos, pend, s.cfg) if "equity" in acct else None
    return {"health": monitor.check(s), "market": cal.session(), "execution": s.oms.status(), "account": acct, "positions": pos,
            "capital": cap, "opportunities": _opps(12), "departments": agentstate.snapshot(),
            "recent_orders": db.q("SELECT client_order_id, symbol, side, qty, status, filled_qty, filled_avg_price, created, strategy "
                                  "FROM orders WHERE mode=? ORDER BY created DESC LIMIT 15", (s.mode,)),
            "alerts": alerts.recent(10), "user": {"username": u["username"], "role": u["role"]}}


@router.get("/api/hq/state")
def hq_state(u=Depends(viewer)):
    """What the 3D headquarters renders: each floor's agents with their real states and tasks."""
    from ..desk import monitor
    s = svc()
    h = monitor.check(s)
    floors = {1: "Executive Operations", 2: "Market Intelligence", 3: "Trading Floor", 4: "Quantitative Research",
              5: "Risk and Control", 6: "Technology and Infrastructure"}
    comp_floor = {"backend": 6, "database": 6, "market_data": 6, "broker": 6, "ai_provider": 6, "websocket": 6, "event_queue": 6,
                  "background_jobs": 6, "scanner": 2, "agents": 1, "order_processing": 3}
    ag = agentstate.snapshot()
    out = []
    for f, name in floors.items():
        st = [c["status"] for k, c in h["components"].items() if comp_floor.get(k) == f]
        out.append({"floor": f, "name": name, "health": max(st, key=monitor.ORDER.get) if st else "healthy",
                    "agents": [a for a in ag if a["floor"] == f]})
    last = events.recent(40)
    return {"floors": out, "overall": h["overall"], "execution": s.oms.status(), "market": cal.session(), "recent_events": last,
            "last_event_id": last[-1]["id"] if last else 0, "screens": _screens(s, h)}


def _screens(s, h) -> dict:
    """Real figures for the building's video walls (same sources as the control centre)."""
    acct = _safe(_account)
    pos = _safe(_positions, [])
    opps = _opps(6)
    orders = db.q("SELECT symbol, side, qty, status FROM orders WHERE mode=? ORDER BY created DESC LIMIT 6", (s.mode,))
    rej = db.one("SELECT COUNT(*) n FROM orders WHERE mode=? AND status IN ('risk_rejected','capital_rejected') AND created>?",
                 (s.mode, time.time() - 86400))["n"]
    bt = db.one("SELECT strategy, metrics FROM backtests ORDER BY id DESC LIMIT 1")
    return {"mode": s.mode,
            "account": {k: acct.get(k) for k in ("equity", "buying_power", "daily_pnl", "cash")} if "equity" in acct else None,
            "positions": [{k: p[k] for k in ("symbol", "qty", "unrealised_pnl")} for p in pos[:6]],
            "opportunities": [{"symbol": o["symbol"], "setup": o["setup"], "confidence": o["confidence"], "price": o["price"]} for o in opps],
            "orders": orders, "risk": {"kill_switch": s.oms.kill_switch, "broker_state": s.oms.broker_state, "rejections_24h": rej,
                                       "live_armed": s.oms.status()["live_armed"]},
            "health": {k: v["status"] for k, v in h["components"].items()},
            "research": {"last_backtest": bt["strategy"] if bt else None,
                         "cagr_pct": json.loads(bt["metrics"]).get("cagr_pct") if bt else None,
                         "live_eligible": bool(db.kv_get("live_eligibility", {}))}}


@router.get("/api/health")
def health(u=Depends(viewer)):
    from ..desk import monitor
    return monitor.check(svc())


@router.post("/api/health/maintenance")
def maintenance(body: dict = Body(...), u=Depends(admin)):
    db.kv_set("maintenance", bool(body.get("on")))
    db.audit(u["username"], "maintenance", str(bool(body.get("on"))))
    return {"maintenance": bool(body.get("on"))}


@router.get("/api/events")
def get_events(since: int = 0, limit: int = 200, types: str | None = None, u=Depends(viewer)):
    return events.recent(limit, since, types.split(",") if types else None)


@router.get("/api/market/session")
def market_session(u=Depends(viewer)):
    return {**cal.session(), "holidays": {str(k): v for k, v in sorted(cal.holidays(int(cal.session()["date"][:4])).items())}}


# ---------------------------------------------------------------- scanner & intelligence
def _opps(limit=50):
    from ..signals import scanner
    return scanner.latest(limit)


@router.get("/api/scanner/opportunities")
def opportunities(limit: int = 50, u=Depends(viewer)):
    return _opps(min(limit, 200))


@router.get("/api/scanner/scans")
def scans(u=Depends(viewer)):
    return db.q("SELECT * FROM scans ORDER BY id DESC LIMIT 20")


@router.post("/api/scanner/run")
def run_scan(body: dict = Body(default={}), u=Depends(trader)):
    from ..signals import scanner
    crit = {k: v for k, v in (body.get("criteria") or {}).items() if k in ("setups", "min_price", "min_avg_dollar_volume", "max_results",
                                                                             "regime_filter", "filters")}
    db.audit(u["username"], "scan", detail=crit)
    return _job("scan", scanner.run, crit)


@router.get("/api/jobs/{jid}")
def job(jid: str, u=Depends(viewer)):
    j = JOBS.get(jid)
    if not j:
        raise HTTPException(404, "unknown job")
    return json.loads(json.dumps(j, default=str))


@router.get("/api/intel/news")
def news(symbol: str | None = None, u=Depends(viewer)):
    from ..intel import news as n
    return n.latest(symbol.upper() if symbol else None)


@router.post("/api/intel/news/refresh")
def news_refresh(u=Depends(trader)):
    return _job("news", svc()._news)


@router.get("/api/intel/congress")
def congress(ticker: str | None = None, u=Depends(viewer)):
    from ..intel import congress as c
    return {"note": c.NOTE, "records": c.latest(ticker.upper() if ticker else None)}


@router.post("/api/intel/congress/refresh")
def congress_refresh(u=Depends(trader)):
    return _job("congress", svc()._congress)


@router.get("/api/intel/agents")
def agents_view(u=Depends(viewer)):
    runs = db.q("SELECT id, agent, correlation_id, started, finished, status, outputs, error, confidence FROM agent_runs ORDER BY id DESC LIMIT 100")
    for r in runs:
        r["outputs"] = json.loads(r["outputs"]) if r["outputs"] else None
    return {"agents": agentstate.snapshot(), "runs": runs}


# ---------------------------------------------------------------- trading
@router.get("/api/trading/proposals")
def proposals(u=Depends(viewer)):
    rows = db.q("SELECT * FROM proposals WHERE mode=? ORDER BY ts DESC LIMIT 100", (svc().mode,))
    for r in rows:
        r["steps"], r["reasons"] = json.loads(r["steps"] or "[]"), json.loads(r["reasons"] or "[]")
    return rows


@router.get("/api/trading/orders")
def orders(u=Depends(viewer)):
    return db.q("SELECT client_order_id, broker_order_id, mode, symbol, side, qty, type, tif, limit_price, stop_price, take_profit, stop_loss, "
                "status, filled_qty, filled_avg_price, decision_price, strategy, purpose, created, updated, last_error FROM orders "
                "WHERE mode=? ORDER BY created DESC LIMIT 300", (svc().mode,))


@router.get("/api/trading/fills")
def fills(u=Depends(viewer)):
    return db.q("SELECT * FROM fills WHERE mode=? ORDER BY ts DESC LIMIT 300", (svc().mode,))


@router.post("/api/trading/orders/{cid}/cancel")
def cancel(cid: str, u=Depends(trader)):
    try:
        return svc().oms.cancel(cid, u["username"])
    except Exception as e:
        raise HTTPException(400, str(e))


@router.post("/api/trading/cycle")
def cycle(body: dict = Body(default={}), u=Depends(trader)):
    from ..desk import pipeline
    db.audit(u["username"], "run_cycle", detail=body)
    return _job("cycle", pipeline.run_cycle, svc().oms, place_orders=bool(body.get("place_orders", True)))


@router.post("/api/trading/entries")
def entries(u=Depends(trader)):
    from ..desk import pipeline
    return _job("entries", pipeline.check_entries, svc().oms)


@router.post("/api/trading/exits")
def exits(body: dict = Body(default={}), u=Depends(trader)):
    from ..desk import exits as ex
    return _job("exits", ex.plan_exits, svc().oms, None, bool(body.get("act", False)))


@router.get("/api/portfolio")
def portfolio(u=Depends(viewer)):
    from ..risk import capital
    s = svc()
    acct = _safe(_account)
    pos = _safe(_positions, [])
    pend = db.q("SELECT side, qty-filled_qty AS qty, limit_price, stop_loss, strategy, decision_price FROM orders WHERE mode=? "
                "AND status IN ('submitted','accepted','partially_filled','uncertain')", (s.mode,))
    return {"mode": s.mode, "account": acct, "positions": pos,
            "capital": capital.summary(acct["equity"], acct["cash"], acct["buying_power"], pos, pend, s.cfg) if "equity" in acct else None}


# ---------------------------------------------------------------- strategies & backtests
@router.get("/api/strategies")
def strategies(u=Depends(viewer)):
    from ..desk import strategies as st
    from ..signals import calibrate
    return {"versions": st.all_versions(), "calibration": calibrate.load()}


@router.post("/api/strategies/{name}/propose")
def propose(name: str, body: dict = Body(...), u=Depends(trader)):
    from ..desk import strategies as st
    try:
        return st.propose(name, body.get("params") or {}, str(body.get("notes", ""))[:500], u["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/strategies/{name}/{version}/test")
def test_version(name: str, version: int, u=Depends(trader)):
    from ..desk import strategies as st
    from ..desk import timemachine as tm
    r = db.one("SELECT params FROM strategies WHERE name=? AND version=?", (name, version))
    if not r:
        raise HTTPException(404, "unknown version")
    params = json.loads(r["params"])

    def go():
        res = tm.run([name], params={"setups": {name: params}}, name=f"{name} v{version}")
        st.record_test(name, version, {"oos": {**res["oos"], "expectancy_r": res["oos"].get("expectancy_r")}, "all": {k: res.get(k) for k in
                       ("cagr_pct", "max_drawdown_pct", "trades", "expectancy_r", "profit_factor")}, "backtest_id": res.get("id")})
        return {"backtest_id": res.get("id")}
    return _job("strategy_test", go)


@router.post("/api/strategies/{name}/{version}/approve")
def approve(name: str, version: int, u=Depends(admin)):
    from ..desk import strategies as st
    try:
        return st.approve(name, version, u["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/backtest/run")
def backtest(body: dict = Body(default={}), u=Depends(trader)):
    from ..desk import timemachine as tm
    from ..signals.setups import SETUPS
    setups = [s for s in (body.get("setups") or list(SETUPS)) if s in SETUPS]
    kw = {"setups": setups, "start": str(body.get("start", "2005-01-01"))[:10], "end": (str(body["end"])[:10] if body.get("end") else None),
          "split": str(body.get("split", "2019-01-01"))[:10], "commission_per_share": float(body.get("commission_per_share", 0.005)),
          "slippage_bps": float(body.get("slippage_bps", 5))}
    return _job("backtest", tm.run, **kw)


@router.get("/api/backtest/history")
def bt_history(u=Depends(viewer)):
    from ..desk import timemachine as tm
    return tm.history()


@router.get("/api/backtest/{bid}")
def bt_get(bid: int, u=Depends(viewer)):
    from ..desk import timemachine as tm
    r = tm.get(bid)
    if not r:
        raise HTTPException(404, "unknown backtest")
    return r


# ---------------------------------------------------------------- risk & execution
@router.get("/api/risk")
def risk(u=Depends(viewer)):
    s = svc()
    rej = db.q("SELECT client_order_id, symbol, side, qty, status, last_error, created FROM orders WHERE mode=? "
               "AND status IN ('risk_rejected','capital_rejected') ORDER BY created DESC LIMIT 50", (s.mode,))
    eq = db.q("SELECT equity FROM equity WHERE mode=? ORDER BY ts", (s.mode,))
    peak = max([r["equity"] for r in eq], default=None)
    cur = eq[-1]["equity"] if eq else None
    return {"limits": settings.load()["risk"], "execution": s.oms.status(), "rejections": rej,
            "drawdown_pct": round((1 - cur / peak) * 100, 2) if peak and cur else None}


@router.post("/api/risk/limits")
def set_limit(body: dict = Body(...), u=Depends(admin)):
    path, val = str(body.get("path", "")), body.get("value")
    if not path.startswith(("risk.", "capital.", "exits.")):
        raise HTTPException(400, "only risk, capital and exits limits here")
    if not isinstance(val, (int, float, dict)) or (isinstance(val, (int, float)) and val < 0):
        raise HTTPException(400, "value must be a non-negative number")
    try:
        cfg = settings.set_override(path, val, u["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    svc().oms.cfg = cfg
    svc().cfg = cfg
    return cfg["risk"]


@router.post("/api/risk/kill")
def kill(body: dict = Body(...), u=Depends(admin)):
    res = svc().oms.set_kill(bool(body.get("on")), u["username"], str(body.get("reason", ""))[:200])
    return {**svc().oms.status(), "result": res}


@router.get("/api/execution")
def execution(u=Depends(viewer)):
    s = svc()
    acct = _safe(_account)
    return {**s.oms.status(), "account": acct.get("account") if isinstance(acct, dict) else None,
            "credentials": settings.credentials_present(),
            "data_provider": md.provider(s.cfg).name, "data_feed": s.cfg["data"]["alpaca_feed"],
            "live_capital_limit": s.cfg["risk"]["live_capital_limit"], "modes": {
                "simulated": "Local simulated broker. No real orders.",
                "paper": "Alpaca paper account (separate keys). No real money.",
                "live": "Alpaca live account (separate keys). Real money. Starts disarmed."}}


@router.post("/api/execution/mode")
def set_mode(body: dict = Body(...), u=Depends(admin)):
    try:
        return svc().switch_mode(str(body.get("mode")), u["username"])
    except Exception as e:
        raise HTTPException(400, str(e))


@router.post("/api/execution/arm")
def arm(body: dict = Body(...), u=Depends(admin)):
    try:
        return svc().oms.arm_live(u["username"], str(body.get("confirmation", "")))
    except PermissionError as e:
        raise HTTPException(400, str(e))


@router.post("/api/execution/disarm")
def disarm(u=Depends(trader)):
    svc().oms.disarm(u["username"], "operator")
    return svc().oms.status()


@router.post("/api/execution/reconcile")
def reconcile(u=Depends(trader)):
    return svc().oms.reconcile(u["username"])


# ---------------------------------------------------------------- accounts: value and profit/loss
@router.get("/api/accounts")
def accounts_summary(u=Depends(viewer)):
    from .. import accounts
    return accounts.summary()


@router.post("/api/accounts/{acc_id}/capital")
def accounts_capital(acc_id: str, body: dict = Body(...), u=Depends(admin)):
    from .. import accounts
    try:
        amount = float(body.get("amount"))
    except (TypeError, ValueError):
        raise HTTPException(400, "amount must be a number")
    if not acc_id.replace("-", "").isalnum() or len(acc_id) > 40:
        raise HTTPException(400, "bad account id")
    try:
        return accounts.set_capital(acc_id, amount, u["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))


# ---------------------------------------------------------------- performance, alerts, settings
@router.get("/api/performance")
def perf(mode: str | None = None, u=Depends(viewer)):
    from ..desk import performance
    m = mode or svc().mode
    if m not in ("simulated", "paper", "live"):
        raise HTTPException(400, "bad mode")
    performance.rebuild_trades(m)
    return performance.metrics(m)


@router.get("/api/alerts")
def alerts_list(u=Depends(viewer)):
    from ..intel import alerts
    return {"alerts": alerts.recent(), "rules": alerts.rules(False)}


@router.post("/api/alerts/rules")
def alerts_add(body: dict = Body(...), u=Depends(trader)):
    from ..intel import alerts
    try:
        rid = alerts.add_rule(str(body.get("kind")), body.get("symbol"), body.get("params") or {}, body.get("channels") or ["app"],
                              u["username"], bool(body.get("once", True)))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"id": rid}


@router.delete("/api/alerts/rules/{rid}")
def alerts_del(rid: int, u=Depends(trader)):
    db.x("UPDATE alert_rules SET enabled=0 WHERE id=?", (rid,))
    return {"ok": True}


@router.post("/api/alerts/{aid}/ack")
def alerts_ack(aid: int, u=Depends(trader)):
    db.x("UPDATE alerts SET acknowledged=1 WHERE id=?", (aid,))
    return {"ok": True}


@router.get("/api/settings")
def get_settings(u=Depends(viewer)):
    return {"settings": security.redact(settings.load()), "credentials": settings.credentials_present()}


@router.post("/api/settings")
def set_settings(body: dict = Body(...), u=Depends(admin)):
    try:
        cfg = settings.set_override(str(body.get("path", "")), body.get("value"), u["username"])
    except ValueError as e:
        raise HTTPException(400, str(e))
    svc().cfg = cfg
    svc().oms.cfg = cfg
    return security.redact(cfg)


@router.get("/api/audit")
def audit(u=Depends(admin)):
    return db.q("SELECT * FROM audit ORDER BY id DESC LIMIT 300")


# ---------------------------------------------------------------- live events
@router.websocket("/ws/events")
async def ws_events(ws: WebSocket):
    u = security.ws_user(ws)
    if not u:
        await ws.close(code=4401)
        return
    await ws.accept()
    qu, close = events.async_queue(asyncio.get_running_loop())
    try:
        await ws.send_json({"type": "HELLO", "payload": {"user": u["username"], "last_event_id": (events.recent(1) or [{"id": 0}])[-1]["id"]}})
        while True:
            ev = await qu.get()
            await ws.send_text(json.dumps(ev, default=str))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        close()


# ---------------------------------------------------------------- pages
def mount_pages(app, static):
    @app.on_event("startup")
    def _start_service():
        """Start the departments' background jobs with the web server (HQ_JOBS=0 to run the API only)."""
        if os.environ.get("HQ_JOBS", "1") == "1":
            svc()

    @app.get("/login")
    def login_page():
        return FileResponse(static / "login.html")

    @app.get("/accounts")
    def accounts_page():
        return FileResponse(static / "accounts.html")

    @app.get("/hq")
    def hq_page():
        return FileResponse(static / "hq.html")

    from fastapi.staticfiles import StaticFiles
    app.mount("/assets/models", StaticFiles(directory=static / "assets" / "models"), name="models")

    @app.get("/assets/auth.js")
    def auth_js():
        return FileResponse(static / "auth.js", media_type="application/javascript")

    @app.get("/assets/hq-scene.js")
    def hq_scene():
        return FileResponse(static / "hq-scene.js", media_type="application/javascript")

    @app.get("/assets/hq-live.js")
    def hq_live():
        return FileResponse(static / "hq-live.js", media_type="application/javascript")
