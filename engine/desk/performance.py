"""Performance analytics, computed only from recorded broker fills, broker positions and equity
snapshots — never from intentions. Every figure is reported per execution mode (simulated / paper /
live) and modes are never mixed."""
from __future__ import annotations

import time
from collections import defaultdict, deque

import numpy as np
import pandas as pd

from ..core import db
from ..core.events import E, publish


def rebuild_trades(mode: str) -> int:
    """Round trips from fills, FIFO per symbol. Deterministic: rerunning gives the same table."""
    fills = db.q("SELECT * FROM fills WHERE mode=? ORDER BY ts, id", (mode,))
    lots: dict[str, deque] = defaultdict(deque)
    trades = []
    for f in fills:
        if f["side"] == "buy":
            o = db.one("SELECT stop_loss, proposal_id FROM orders WHERE client_order_id=?", (f["client_order_id"],)) or {}
            lots[f["symbol"]].append([f["qty"], f["price"], f["ts"], f.get("strategy"), o.get("stop_loss"), o.get("proposal_id")])
            continue
        q = f["qty"]
        reason = (db.one("SELECT purpose FROM orders WHERE client_order_id=?", (f["client_order_id"],)) or {}).get("purpose") \
            or ("stop" if str(f["client_order_id"]).endswith("-sl") else "exit")
        while q > 1e-9 and lots[f["symbol"]]:
            lot = lots[f["symbol"]][0]
            take = min(q, lot[0])
            pnl = (f["price"] - lot[1]) * take - (f.get("commission") or 0) * take / f["qty"]
            r = (f["price"] - lot[1]) / (lot[1] - lot[4]) if lot[4] and lot[1] > lot[4] else None
            trades.append((mode, f["symbol"], lot[3], take, lot[1], f["price"], lot[2], f["ts"], pnl, r, reason, lot[5]))
            lot[0] -= take
            q -= take
            if lot[0] <= 1e-9:
                lots[f["symbol"]].popleft()
    db.x("DELETE FROM trades WHERE mode=?", (mode,))
    for t in trades:
        db.x("""INSERT INTO trades(mode,symbol,strategy,qty,entry_price,exit_price,opened,closed,pnl,r_multiple,reason,proposal_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", t)
    if trades:
        publish(E.TRADE_CLOSED, "performance", {"mode": mode, "trades": len(trades), "last": {"symbol": trades[-1][1], "pnl": round(trades[-1][8], 2)}}, mode=mode)
    return len(trades)


def _stats(df: pd.DataFrame) -> dict:
    if not len(df):
        return {"trades": 0}
    w, l = df[df.pnl > 0], df[df.pnl <= 0]
    ret = (df.exit_price / df.entry_price - 1)
    return {"trades": int(len(df)), "win_rate": round(len(w) / len(df), 4), "loss_rate": round(len(l) / len(df), 4),
            "realised_pnl": round(float(df.pnl.sum()), 2), "avg_return_pct": round(float(ret.mean() * 100), 3),
            "avg_win": round(float(w.pnl.mean()), 2) if len(w) else 0.0, "avg_loss": round(float(l.pnl.mean()), 2) if len(l) else 0.0,
            "profit_factor": round(float(w.pnl.sum() / -l.pnl.sum()), 3) if len(l) and l.pnl.sum() < 0 else None,
            "avg_r": round(float(df.r_multiple.dropna().mean()), 3) if df.r_multiple.notna().any() else None,
            "avg_days_held": round(float(((df.closed - df.opened) / 86400).mean()), 2)}


def metrics(mode: str) -> dict:
    t = pd.DataFrame(db.q("SELECT * FROM trades WHERE mode=?", (mode,)))
    pos = db.q("SELECT * FROM positions WHERE mode=?", (mode,))
    unreal = sum(((p["market_price"] or p["avg_price"]) - p["avg_price"]) * p["qty"] for p in pos)
    eq = pd.DataFrame(db.q("SELECT ts, equity FROM equity WHERE mode=? ORDER BY ts", (mode,)))
    out = {"mode": mode, "label": {"simulated": "Simulated (no broker)", "paper": "Paper account", "live": "LIVE account"}[mode],
           "unrealised_pnl": round(unreal, 2), "open_positions": len(pos), **_stats(t)}
    if len(eq):
        s = pd.Series(eq.equity.to_numpy(), index=pd.DatetimeIndex(pd.to_datetime(eq.ts, unit="s", utc=True)).tz_convert("America/New_York"))
        daily = s.resample("1D").last().dropna()
        out["equity"] = round(float(s.iloc[-1]), 2)
        out["total_return_pct"] = round(float(s.iloc[-1] / s.iloc[0] - 1) * 100, 3)
        out["max_drawdown_pct"] = round(float((1 - s / s.cummax()).max() * 100), 3)
        for k, rule in (("daily", "1D"), ("weekly", "W-FRI"), ("monthly", "ME")):
            r = s.resample(rule).last().dropna().pct_change().dropna()
            out[f"{k}_returns"] = [{"period": str(i.date()), "return_pct": round(float(v) * 100, 3)} for i, v in r.tail(60).items()]
        dr = daily.pct_change().dropna()
        out["sharpe"] = round(float(dr.mean() / dr.std() * np.sqrt(252)), 3) if len(dr) > 20 and dr.std() > 0 else None
        out["equity_curve"] = [{"t": str(i), "equity": round(float(v), 2)} for i, v in daily.tail(400).items()]
    out["by_strategy"] = {s: _stats(g) for s, g in t.groupby(t.strategy.fillna("manual"))} if len(t) else {}
    o = pd.DataFrame(db.q("SELECT side, decision_price, filled_avg_price, filled_qty FROM orders WHERE mode=? AND filled_qty>0 AND decision_price>0", (mode,)))
    if len(o):
        sgn = np.where(o.side == "buy", 1, -1)
        slip = sgn * (o.filled_avg_price / o.decision_price - 1) * 1e4
        out["execution_quality"] = {"orders": int(len(o)), "avg_slippage_bps": round(float(slip.mean()), 2),
                                    "worst_slippage_bps": round(float(slip.max()), 2)}
    ag = db.q("""SELECT agent, COUNT(*) AS runs, SUM(status='ok') AS ok, SUM(status!='ok') AS failed,
                 AVG(finished-started) AS avg_sec FROM agent_runs GROUP BY agent""")
    out["agents"] = [{**a, "avg_sec": round(a["avg_sec"] or 0, 3)} for a in ag]
    return out


def publish_update(mode: str) -> dict:
    m = metrics(mode)
    publish(E.STRATEGY_PERFORMANCE_UPDATED, "performance", {k: m.get(k) for k in ("trades", "win_rate", "realised_pnl",
                                                                                      "unrealised_pnl", "max_drawdown_pct", "by_strategy")}, mode=mode)
    return m
