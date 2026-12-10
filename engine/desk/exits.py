"""Exit planner: for each open position, decide whether to raise the protective stop (ATR trail),
take partial profit, exit on a time stop, or exit because the trade thesis no longer holds. Every
resulting order goes through the order manager, i.e. through the same risk checks as a new order."""
from __future__ import annotations

import time

from ..broker.base import OrderIntent
from ..broker.oms import OrderManager, client_order_id
from ..core import db, settings
from ..core.agentstate import working
from ..core.events import E, publish
from ..market import data as md
from ..signals import indicators as ind


def plan_exits(oms: OrderManager, prov: md.Provider | None = None, act: bool = True) -> list[dict]:
    cfg = settings.load()["exits"]
    prov = prov or md.provider()
    out = []
    with working("exits", "TRADING", "Reviewing open positions"):
        positions = db.q("SELECT * FROM positions WHERE mode=? AND qty>0", (oms.mode,))
        if not positions:
            return []
        frames = prov.daily([p["symbol"] for p in positions], 260)
        for p in positions:
            fr = frames.get(p["symbol"])
            if fr is None or len(fr.df) < 120:
                continue
            df = fr.df
            f = ind.features(df)
            r = f.iloc[-1]
            entry = db.one("SELECT * FROM orders WHERE mode=? AND symbol=? AND side='buy' AND purpose='entry' AND filled_qty>0 "
                           "ORDER BY created DESC LIMIT 1", (oms.mode, p["symbol"])) or {}
            init_stop = entry.get("stop_loss") or p.get("stop")
            risk = (p["avg_price"] - init_stop) if init_stop else None
            opened = entry.get("created") or p.get("opened") or time.time()
            since = df[df.index >= __import__("pandas").Timestamp(opened, unit="s", tz="UTC").normalize()]
            hi = float(since.close.max()) if len(since) else float(r.close)
            trail = round(hi - cfg["trail_atr"] * float(r.atr14), 2)
            cur_stop = p.get("stop") or init_stop
            actions = []
            if cur_stop and trail > cur_stop * 1.002 and trail < r.close:
                actions.append({"action": "raise_stop", "from": cur_stop, "to": trail,
                                "why": f"{cfg['trail_atr']}×ATR trail below the highest close {hi:.2f}"})
            strat = entry.get("strategy") or p.get("strategy")
            if strat == "ema_trend" and r.ema20 < r.ema100:
                actions.append({"action": "exit", "why": "thesis invalid: EMA20 back below EMA100"})
            elif strat == "breakout" and r.close < r.ll10:
                actions.append({"action": "exit", "why": "thesis invalid: closed below the 10-day low"})
            elif strat == "pullback" and r.close > r.ema20:
                actions.append({"action": "exit", "why": "reversion complete: closed above EMA20"})
            days = (time.time() - opened) / 86400
            if days > cfg["time_stop_days"] * 1.45:          # calendar days ≈ trading days × 1.45
                actions.append({"action": "exit", "why": f"time stop after {cfg['time_stop_days']} sessions"})
            if risk and risk > 0 and (r.close - p["avg_price"]) / risk >= cfg["partial_at_r"] and not db.one(
                    "SELECT 1 FROM orders WHERE mode=? AND symbol=? AND purpose='reduce' AND status NOT IN ('rejected','risk_rejected','cancelled')",
                    (oms.mode, p["symbol"])):
                actions.append({"action": "partial", "qty": int(p["qty"] * cfg["partial_fraction"]),
                                "why": f"{cfg['partial_at_r']}R reached: take {cfg['partial_fraction']:.0%}"})
            for a in actions:
                publish(E.EXIT_PLANNED, "exits", {"symbol": p["symbol"], **a}, mode=oms.mode)
                if act:
                    a["result"] = _execute(oms, p, a, float(r.close))
            out.append({"symbol": p["symbol"], "qty": p["qty"], "close": float(r.close), "stop": cur_stop, "actions": actions,
                        "data": fr.meta()})
    return out


def _execute(oms: OrderManager, p: dict, a: dict, close: float) -> dict:
    day = time.strftime("%Y%m%d")
    if a["action"] == "raise_stop":
        for o in oms.broker.open_orders():                    # replace the protective stop: cancel, then place the higher one
            if o.symbol == p["symbol"] and o.side == "sell" and o.type == "stop":
                try:
                    oms.broker.cancel(o.broker_order_id)
                except Exception as e:                         # keep the old stop; report; do not place a second one
                    oms._cancel_failed({"client_order_id": o.client_order_id, "symbol": o.symbol}, e, "exits")
                    return {"status": "cancel_failed", "reasons": [str(e)[:200]]}
        it = OrderIntent(symbol=p["symbol"], side="sell", qty=int(p["qty"]), type="stop", tif="gtc", stop_price=a["to"],
                         client_order_id=client_order_id(oms.mode, f"{p['symbol']}-{day}-{a['to']}", "stop"), purpose="stop",
                         strategy=p.get("strategy") or "manual", decision_price=close)
        r = oms.place(it, "exits")
        if r["status"] in ("accepted", "submitted"):
            db.x("UPDATE positions SET stop=? WHERE mode=? AND symbol=?", (a["to"], oms.mode, p["symbol"]))
        return {"status": r["status"], "reasons": r.get("reasons")}
    qty = int(p["qty"]) if a["action"] == "exit" else int(a["qty"])
    if qty < 1:
        return {"status": "skipped"}
    if a["action"] == "exit":
        for o in oms.broker.open_orders():
            if o.symbol == p["symbol"] and o.side == "sell":
                try:
                    oms.broker.cancel(o.broker_order_id)
                except Exception as e:
                    oms._cancel_failed({"client_order_id": o.client_order_id, "symbol": o.symbol}, e, "exits")
                    return {"status": "cancel_failed", "reasons": [str(e)[:200]]}
    it = OrderIntent(symbol=p["symbol"], side="sell", qty=qty, type="limit", tif="day",
                     limit_price=round(close * 0.995, 2), client_order_id=client_order_id(oms.mode, f"{p['symbol']}-{day}-{a['action']}", "exit"),
                     purpose="exit" if a["action"] == "exit" else "reduce", strategy=p.get("strategy") or "manual", decision_price=close)
    r = oms.place(it, "exits")
    return {"status": r["status"], "reasons": r.get("reasons")}
