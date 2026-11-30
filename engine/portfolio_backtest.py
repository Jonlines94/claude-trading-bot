"""Joint portfolio backtest: all sleeves trade bar-by-bar on ONE account.

pooling="shared"   each new trade is sized from (total portfolio equity × sleeve weight), so profits
                   from any strategy fund future trades in every strategy (= how the live engine runs).
pooling="separate" each sleeve only ever compounds its own money (fixed ⅓ silos).
compound=False     size from the starting capital forever (no reinvestment), for comparison.

Same fill rules as backtest.py: signal at close → fill next open, fees + slippage both
sides, stop before target, indicator exits at next open. Total exposure never exceeds 100%.
"""
from __future__ import annotations
import numpy as np
import pandas as pd

from .strategy import generate
from .backtest import _ts


def run(df: pd.DataFrame, specs: dict, weights: dict, cfg: dict, start=None, end=None,
        pooling="shared", compound=True, start_equity=None) -> dict:
    eq0 = float(start_equity or cfg["backtest"]["start_equity"])
    fee = cfg["costs"]["fee_rate"]
    slip = cfg["costs"]["slippage_bps"] / 10_000
    risk = cfg["backtest"]["risk_per_trade"]
    cap = cfg["risk"]["max_position_pct"]
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    idx = df.index
    n = len(df)
    lo_i = int(np.searchsorted(idx, _ts(start))) if start else 0
    hi_i = int(np.searchsorted(idx, _ts(end))) if end else n
    S = {}
    for vid, spec in specs.items():
        g = generate(df, spec)
        S[vid] = dict(sig=g.signal.to_numpy() == 1, xs=g.exit_signal.to_numpy().astype(bool),
                      sd=g.stop_dist.to_numpy(), p=spec["params"])
    cash = {v: eq0 * weights[v] for v in specs} if pooling == "separate" else {"pool": eq0}
    pos = {}
    trades, curve = [], []

    def acct(v):
        return v if pooling == "separate" else "pool"

    def equity_now(i, v=None):
        if pooling == "separate" and v is not None:
            return cash[v] + (pos[v]["qty"] * c[i] if v in pos else 0)
        return sum(cash.values()) + sum(p["qty"] * c[i] for p in pos.values())

    def close(v, i, px, why):
        p = pos.pop(v)
        fill = px * (1 - slip)
        cash[acct(v)] += p["qty"] * fill * (1 - fee)
        pnl = (fill * (1 - fee) - p["cost_per_unit"]) * p["qty"]
        trades.append({"sleeve": v, "entry_time": idx[p["i0"]], "exit_time": idx[i], "pnl": pnl,
                       "r": pnl / (p["qty"] * p["sd"]), "why": why})

    for i in range(max(lo_i, 1), hi_i):
        # 1) manage open positions on bar i
        for v in list(pos):
            p, P = pos[v], S[v]["p"]
            if i == p["i0"]:
                pass
            if l[i] <= p["stop"]:
                close(v, i, min(o[i], p["stop"]) if i > p["i0"] else p["stop"], "stop"); continue
            if h[i] >= p["target"]:
                close(v, i, max(o[i], p["target"]) if i > p["i0"] else p["target"], "target"); continue
            p["hi"] = max(p["hi"], h[i])
            if S[v]["xs"][i] and i + 1 < hi_i:
                p["exit_next"] = True
            tr = float(P.get("trail_r") or 0)
            if tr and p["hi"] - p["entry"] >= tr * p["sd"]:
                p["stop"] = max(p["stop"], p["hi"] - p["sd"])
            if i - p["i0"] + 1 >= int(P["max_hold_bars"]):
                close(v, i, c[i], "time")
        # 2) pending exits / entries fill at the NEXT bar's open → handled at i+1 start
        if i + 1 < hi_i:
            for v in list(pos):
                if pos[v].get("exit_next"):
                    close(v, i + 1, o[i + 1], "signal")
            for v, Sv in S.items():
                if v in pos or not Sv["sig"][i] or not np.isfinite(Sv["sd"][i]) or Sv["sd"][i] <= 0:
                    continue
                if any(t["sleeve"] == v and t["exit_time"] == idx[i + 1] for t in trades[-3:]):
                    continue  # just exited on this open
                sd = Sv["sd"][i]
                entry = o[i + 1] * (1 + slip)
                base = eq0 * weights[v] if not compound else (
                    equity_now(i, v) if pooling == "separate" else equity_now(i) * weights[v])
                qty = min(base * risk / sd, base * cap / entry)
                avail = cash[acct(v)]
                qty = min(qty, avail / (entry * (1 + fee)))
                if qty * entry < 5:          # Binance minimum notional
                    continue
                cash[acct(v)] -= qty * entry * (1 + fee)
                pos[v] = {"qty": qty, "entry": entry, "cost_per_unit": entry * (1 + fee), "sd": sd,
                          "stop": entry - sd, "target": entry + float(Sv["p"]["target_r"]) * sd,
                          "hi": entry, "i0": i + 1}
        curve.append((idx[i], equity_now(i)))
    eq = pd.Series(dict(curve))
    daily = eq.resample("1D").last().dropna()
    dd = float(((daily.cummax() - daily) / daily.cummax()).max() * 100)
    yrs = max((daily.index[-1] - daily.index[0]).days / 365, 1e-9)
    t = pd.DataFrame(trades)
    return {"final_equity": round(float(eq.iloc[-1]), 2), "return_pct": round((eq.iloc[-1] / eq0 - 1) * 100, 2),
            "cagr_pct": round(((eq.iloc[-1] / eq0) ** (1 / yrs) - 1) * 100, 2), "max_dd_pct": round(dd, 2),
            "trades": len(t), "win_rate": round(float((t.r > 0).mean()), 3) if len(t) else 0,
            "equity": daily, "trade_log": t}
