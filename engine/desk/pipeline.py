"""The decision workflow, one correlation id per cycle so every step is traceable:

 1 market data arrives         → MarketAnalysisAgent reads the regime
 2 scanner finds setups         → scanner.run
 3 technical analysis           → TechnicalAnalysisAgent
 4 news intelligence            → NewsResearchAgent
 5 strategy engine              → StrategyEvaluationAgent (approved versions + measured history)
 6 entry planner                → TradePlanningAgent (entry timer, stop, target)
 7 risk manager                 → OrderManager.place → RiskManager (independent veto, sizing)
 8 capital manager              → OrderManager.place → capital.check
 9 execution                    → OrderManager → broker adapter
10 broker confirmation          → OrderManager.sync (fills only from the broker)
11 performance                  → performance.rebuild_trades / metrics
12 research review              → PerformanceReviewAgent
"""
from __future__ import annotations

import time
import uuid

from ..broker.base import OrderIntent
from ..broker.oms import OrderManager, client_order_id
from ..core import db, settings
from ..core.agentstate import working
from ..core.events import E, publish
from ..market import data as md
from ..signals import scanner
from . import agents as A
from . import performance


def run_cycle(oms: OrderManager, prov: md.Provider | None = None, symbols: list[str] | None = None,
              max_candidates: int = 10, place_orders: bool = True, quotes=None) -> dict:
    cfg = settings.load()
    corr = "cyc-" + uuid.uuid4().hex[:12]
    prov = prov or md.provider(cfg)
    steps: list[dict] = []
    with working("operations", "ANALYSING", "Running the daily decision cycle", corr):
        res = scanner.run(symbols=symbols, prov=prov, correlation_id=corr)
        publish(E.MARKET_DATA_UPDATED, "market", {"provider": res["provider"], "freshness": res["freshness"]}, correlation_id=corr)
        frames = prov.daily(["SPY"] + [o["symbol"] for o in res["opportunities"][:50]], 260)
        regime = A.MarketAnalysisAgent().run(corr, frames=frames)
        steps.append({"step": "market", "summary": regime.summary})
        acct = oms.broker.account()
        proposals = []
        for opp in res["opportunities"][:max_candidates]:
            pid = f"{opp['id']}-{oms.mode}"
            trail = []
            tech = A.TechnicalAnalysisAgent().run(corr, task=f"Checking {opp['symbol']} chart", opp=opp)
            trail.append(("technical", tech.ok, tech.summary))
            news = A.NewsResearchAgent().run(corr, task=f"News for {opp['symbol']}", symbol=opp["symbol"])
            trail.append(("news", news.ok, news.summary))
            strat = A.StrategyEvaluationAgent().run(corr, task=f"Strategy check {opp['symbol']}", opp=opp,
                                                    regime=regime.model_dump(), technical=tech.model_dump(), news=news.model_dump())
            trail.append(("strategy", strat.ok, strat.summary))
            status, decision, plan = "skipped", strat.summary, None
            if strat.ok:
                q = (quotes or {}).get(opp["symbol"]) if quotes is not None else oms.price_source(opp["symbol"])
                plan = A.TradePlanningAgent().run(corr, task=f"Planning {opp['symbol']}", opp=opp, quote=q,
                                                  equity=acct.equity, cfg=cfg)
                trail.append(("planner", plan.ok, plan.summary))
                status, decision = ("planned" if plan.ok else "waiting"), plan.summary
            db.x("""INSERT OR REPLACE INTO proposals(id,ts,opportunity_id,symbol,strategy,mode,side,qty,entry,stop,target,status,decision,reasons,steps)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (pid, time.time(), opp["id"], opp["symbol"], opp["setup"], oms.mode, "buy",
                  plan.evidence.get("qty") if plan and plan.ok else None,
                  plan.evidence.get("limit_price") if plan and plan.ok else opp["entry"],
                  plan.evidence.get("stop_loss") if plan and plan.ok else opp["stop"],
                  plan.evidence.get("take_profit") if plan and plan.ok else (opp["targets"] or [None])[-1],
                  status, decision, db.j([t for t in trail if not t[1]]), db.j(trail)))
            if status == "planned":
                publish(E.TRADE_PROPOSED, "planner", {"proposal_id": pid, "symbol": opp["symbol"], "setup": opp["setup"],
                                                      **{k: plan.evidence[k] for k in ("qty", "limit_price", "stop_loss", "take_profit")},
                                                      "confidence": opp.get("confidence")}, mode=oms.mode, correlation_id=corr)
                if place_orders:
                    it = OrderIntent(symbol=opp["symbol"], side="buy", qty=max(1, plan.evidence["qty"]), type="limit",
                                     tif=cfg["execution"]["tif"], limit_price=plan.evidence["limit_price"],
                                     stop_loss=plan.evidence["stop_loss"], take_profit=plan.evidence["take_profit"],
                                     client_order_id=client_order_id(oms.mode, pid), strategy=opp["setup"], proposal_id=pid,
                                     purpose="entry", decision_price=plan.evidence["entry"]["entry"])
                    r = oms.place(it, "pipeline", corr)
                    status = r["status"]
                    db.x("UPDATE proposals SET status=?, decision=? WHERE id=?",
                         (status, "; ".join(r.get("reasons") or []) or r.get("error") or decision, pid))
            proposals.append({"id": pid, "symbol": opp["symbol"], "setup": opp["setup"], "status": status, "decision": decision})
        try:
            oms.sync()
        except Exception as e:
            steps.append({"step": "sync", "summary": f"broker sync failed: {e}"})
        performance.rebuild_trades(oms.mode)
        perf = performance.publish_update(oms.mode)
        review = A.PerformanceReviewAgent().run(corr, mode=oms.mode)
        steps.append({"step": "review", "summary": review.summary})
    return {"correlation_id": corr, "scan": {k: res[k] for k in ("scan_id", "found", "freshness", "provider", "regime_on")},
            "regime": regime.evidence, "proposals": proposals, "performance": {k: perf.get(k) for k in ("trades", "realised_pnl", "win_rate")},
            "steps": steps}


def check_entries(oms: OrderManager, quotes: dict | None = None, max_age_sessions: int = 3) -> list[dict]:
    """During the session: re-test waiting proposals with a fresh quote; place those whose entry triggers."""
    cfg = settings.load()
    out = []
    rows = db.q("SELECT * FROM proposals WHERE mode=? AND status='waiting' AND ts>?", (oms.mode, time.time() - 6 * 86400))
    if not rows:
        return out
    acct = oms.broker.account()
    corr = "ent-" + uuid.uuid4().hex[:12]
    for p in rows:
        opp = db.one("SELECT * FROM opportunities WHERE id=?", (p["opportunity_id"],))
        for k in ("targets", "evidence", "indicators"):
            opp[k] = __import__("json").loads(opp[k] or "null")
        ev = opp["evidence"] or {}
        opp["trigger"] = ev.get("trigger") or opp.get("entry")
        q = (quotes or {}).get(p["symbol"]) if quotes is not None else oms.price_source(p["symbol"])
        plan = A.TradePlanningAgent().run(corr, task=f"Entry check {p['symbol']}", opp=opp, quote=q, equity=acct.equity, cfg=cfg)
        state = plan.evidence.get("entry", {}).get("state")
        if state == "INVALIDATED":
            db.x("UPDATE proposals SET status='invalidated', decision=? WHERE id=?", (plan.summary, p["id"]))
            publish(E.SETUP_INVALIDATED, "entry_timer", {"proposal_id": p["id"], "symbol": p["symbol"], "why": plan.summary},
                    mode=oms.mode, correlation_id=corr)
        elif plan.ok:
            publish(E.ENTRY_TRIGGERED, "entry_timer", {"proposal_id": p["id"], "symbol": p["symbol"]}, mode=oms.mode, correlation_id=corr)
            it = OrderIntent(symbol=p["symbol"], side="buy", qty=max(1, plan.evidence["qty"]), type="limit", tif=cfg["execution"]["tif"],
                             limit_price=plan.evidence["limit_price"], stop_loss=plan.evidence["stop_loss"],
                             take_profit=plan.evidence["take_profit"], client_order_id=client_order_id(oms.mode, p["id"]),
                             strategy=p["strategy"], proposal_id=p["id"], purpose="entry", decision_price=plan.evidence["entry"]["entry"])
            r = oms.place(it, "entry_timer", corr)
            db.x("UPDATE proposals SET status=?, decision=? WHERE id=?",
                 (r["status"], "; ".join(r.get("reasons") or []) or r.get("error") or plan.summary, p["id"]))
            out.append({"proposal_id": p["id"], "symbol": p["symbol"], "status": r["status"]})
    return out
