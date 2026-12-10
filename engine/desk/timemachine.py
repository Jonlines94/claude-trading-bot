"""Time Machine: portfolio backtests of the same setups the live scanner uses, on point-in-time S&P 500
members (delisted names included, so no survivorship bias). Signals on the close of day t, orders at
the open of t+1 (no look-ahead), stop-first when stop and target share a bar, commission and slippage
on every fill, and the live risk limits for sizing (risk per trade, position cap, max positions,
sector cap). Results are split into in-sample and out-of-sample periods and into yearly walk-forward
segments."""
from __future__ import annotations

import json
import math
import threading
import time

import numpy as np
import pandas as pd

from ..core import db, settings
from ..core.agentstate import working
from ..core.events import E, publish
from ..market import data as md
from ..signals import indicators as ind
from ..signals import setups as S

_CACHE: dict = {}
_LOCK = threading.Lock()


def _prepare(start: str):
    with _LOCK:
        if _CACHE.get("start") == start:
            return _CACHE
        from .. import stocks
        uni, masks = stocks.load(start=start)
        spy = uni["SPY"]
        reg = spy.close > ind.sma(spy.close, 200)
        feats, sigs = {}, {}
        for s, df in uni.items():
            if s in stocks.ETFS or len(df) < 260:
                continue
            f = ind.features(df, spy.close)
            feats[s] = f
            m = np.asarray(masks.get(s, np.ones(len(df), bool)), dtype=bool)
            sigs[s] = {k: (S.signals(f, k, reg).to_numpy() & m) for k in S.SETUPS}
        dpos = {s: dict(zip(df.index, range(len(df)))) for s, df in uni.items()}
        by_date: dict = {}
        for s, sg in sigs.items():
            for k, arr in sg.items():
                for i in np.flatnonzero(arr):
                    by_date.setdefault(uni[s].index[i], []).append((s, int(i), k))
        _CACHE.clear()
        vol20 = spy.close.pct_change().rolling(20).std() * np.sqrt(252)
        _CACHE.update(start=start, uni=uni, feats=feats, sigs=sigs, dates=spy.index, dpos=dpos, by_date=by_date, ff={},
                      spy_reg=reg, spy_vol=vol20)
        return _CACHE


def run(setups: list[str] | None = None, start="2005-01-01", end: str | None = None, split="2019-01-01",
        capital=100_000.0, params: dict | None = None, commission_per_share=0.005, slippage_bps=5.0,
        record=True, name: str | None = None) -> dict:
    cfg = settings.load()
    risk = {**cfg["risk"], **(params or {}).get("risk", {})}
    setups = setups or list(S.SETUPS)
    overrides = (params or {}).get("setups", {})
    with working("timemachine", "RESEARCHING", f"Backtesting {', '.join(setups)} {start}→{end or 'now'}"):
        C = _prepare(start)
        uni, feats, sigs = C["uni"], C["feats"], C["sigs"]
        dates = C["dates"]
        if end:
            dates = dates[dates <= pd.Timestamp(end, tz="UTC")]
        dpos, by_date, ff = C["dpos"], C["by_date"], C["ff"]

        def close_at(sym, d):
            if sym not in ff:
                ff[sym] = uni[sym].close.reindex(C["dates"]).ffill()
            return float(ff[sym].get(d, np.nan))
        cash, pos, trades, curve = capital, {}, [], []
        pending = []          # signals waiting for next open
        for d in dates:
            # 1) fill pending entries at today's open
            for p in pending:
                s = p["symbol"]
                if s in pos or len(pos) >= risk["max_positions"]:
                    continue
                i = dpos[s].get(d, -1)
                if i < 0:
                    continue
                o = float(uni[s].open.iloc[i])
                stop = o - p["risk_ps"]
                if not (o > 0 and stop > 0):
                    continue
                eq = cash + sum(v["qty"] * close_at(k, d) for k, v in pos.items())
                sec_val = sum(v["qty"] * v["entry"] for k, v in pos.items() if md.sector(k) == md.sector(s))
                q = min(math.floor(eq * risk["risk_per_trade_pct"] / 100 / p["risk_ps"]),
                        math.floor(eq * risk["max_position_pct"] / 100 / o),
                        math.floor(max(0, eq * risk["max_sector_pct"] / 100 - sec_val) / o),
                        math.floor(cash / (o * (1 + slippage_bps / 1e4))))
                if q < 1:
                    continue
                px = o * (1 + slippage_bps / 1e4)
                cash -= q * px + q * commission_per_share
                ex = p.get("exit", "target")
                pos[s] = {"qty": q, "entry": px, "stop": stop, "target": o + p["rr"] * p["risk_ps"] if ex == "target" else float("inf"),
                          "i0": i, "max_days": p["max_days"], "setup": p["setup"], "risk_ps": p["risk_ps"], "date": d,
                          "exit": ex, "trail_atr": p.get("trail_atr", 3.0), "hc": o, "exit_next": False,
                          "regime": "bull" if bool(C["spy_reg"].get(d, False)) else "bear",
                          "vol": "high" if float(C["spy_vol"].get(d, 0) or 0) > 0.20 else "low", "sector": md.sector(s)}
            pending = []
            # 2) manage exits intraday (stop first)
            for s in list(pos):
                v = pos[s]
                i = dpos[s].get(d, -1)
                if i < 0:
                    continue
                bar = uni[s].iloc[i]
                px = None
                if v["exit_next"]:
                    px, why = bar.open * (1 - slippage_bps / 1e4), "signal"
                elif bar.low <= v["stop"]:
                    px, why = min(bar.open, v["stop"]) * (1 - slippage_bps / 1e4), "stop"
                elif bar.high >= v["target"]:
                    px, why = max(bar.open, v["target"]) * (1 - slippage_bps / 1e4), "target"
                elif i - v["i0"] >= v["max_days"]:
                    px, why = bar.close * (1 - slippage_bps / 1e4), "time"
                if px is not None:
                    cash += v["qty"] * px - v["qty"] * commission_per_share
                    pnl = (px - v["entry"]) * v["qty"] - 2 * v["qty"] * commission_per_share
                    trades.append({"symbol": s, "setup": v["setup"], "entry_date": str(v["date"].date()), "exit_date": str(d.date()),
                                   "entry": round(v["entry"], 2), "exit": round(px, 2), "qty": v["qty"], "pnl": round(pnl, 2),
                                   "r": round((px - v["entry"]) / v["risk_ps"], 3), "days": int(i - v["i0"]), "exit_reason": why,
                                   "regime": v["regime"], "vol": v["vol"], "sector": v["sector"]})
                    del pos[s]
                    continue
                # end of day: trailing stop / exit signal, acted on from the next session (no look-ahead)
                fr = feats[s].iloc[i]
                if v["exit"] in ("trail", "signal"):
                    v["hc"] = max(v["hc"], float(bar.close))
                    if v["exit"] == "trail" and np.isfinite(fr.atr14):
                        v["stop"] = max(v["stop"], v["hc"] - v["trail_atr"] * float(fr.atr14))
                if v["exit"] == "signal":
                    if (v["setup"] == "ema_trend" and fr.ema20 < fr.ema100) or (v["setup"] == "breakout" and fr.close < fr.ll10) \
                            or (v["setup"] == "pullback" and fr.close > fr.ema20):
                        v["exit_next"] = True
            # 3) today's close: new signals for tomorrow's open
            seen = set()
            for s, i, k in by_date.get(d, []):
                if s in pos or s in seen or k not in setups:
                    continue
                seen.add(s)
                p = {**S.SETUPS[k], **overrides.get(k, {})}
                row = feats[s].iloc[i]
                rps = p["stop_atr"] * float(row.atr14) if p.get("stop_atr") else float(row.close) * p["stop_pct"]
                if rps > 0 and np.isfinite(rps):
                    pending.append({"symbol": s, "setup": k, "risk_ps": rps, "rr": p["target_r"], "max_days": p["max_days"],
                                    "exit": p.get("exit", "target"), "trail_atr": p.get("trail_atr", 3.0),
                                    "score": float(row.rs63) if np.isfinite(row.rs63) else 0})
            pending.sort(key=lambda p: -p["score"])
            mv = sum(v["qty"] * close_at(k, d) for k, v in pos.items())
            curve.append((d, cash + mv))
        eq = pd.Series([v for _, v in curve], index=[d for d, _ in curve])
        res = _metrics(eq, trades, capital)
        sp = pd.Timestamp(split, tz="UTC")
        res["in_sample"] = _metrics(eq[eq.index < sp], [t for t in trades if t["exit_date"] < split], None)
        res["oos"] = _metrics(eq[eq.index >= sp], [t for t in trades if t["exit_date"] >= split], None)
        res["walk_forward"] = [{"year": int(y), **{k: v for k, v in _metrics(g, [t for t in trades if t["exit_date"][:4] == str(y)], None).items()
                                                   if k in ("total_return_pct", "max_drawdown_pct", "trades", "win_rate", "expectancy_r")}}
                               for y, g in eq.groupby(eq.index.year) if len(g) > 50]
        res["by_setup"] = {k: _trade_stats([t for t in trades if t["setup"] == k]) for k in setups}
        res["by_regime"] = {k: _trade_stats([t for t in trades if t["regime"] == k]) for k in ("bull", "bear")}
        res["by_volatility"] = {k: _trade_stats([t for t in trades if t["vol"] == k]) for k in ("low", "high")}
        secs = sorted({t["sector"] for t in trades})
        res["by_sector"] = {k: _trade_stats([t for t in trades if t["sector"] == k]) for k in secs}
        res["exit_reasons"] = {k: sum(t["exit_reason"] == k for t in trades) for k in ("stop", "target", "time", "signal")}
        res["assumptions"] = {"universe": "S&P 500 point-in-time members incl. delisted", "entry": "next open", "fills": "stop-first on shared bars",
                              "commission_per_share": commission_per_share, "slippage_bps": slippage_bps, "risk": {k: risk[k] for k in
                              ("risk_per_trade_pct", "max_position_pct", "max_positions", "max_sector_pct")}, "split": split}
        res["equity"] = [{"t": str(i.date()), "equity": round(float(v), 2)} for i, v in eq.resample("W").last().dropna().items()]
        res["trades_sample"] = trades[-200:]
        if record:
            bid = db.x("INSERT INTO backtests(ts,strategy,version,params,period,metrics,equity,trades,oos,status) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (time.time(), name or "+".join(setups), None, db.j(params or {}), f"{start}→{end or str(dates[-1].date())}",
                        db.j({k: res[k] for k in res if k not in ("equity", "trades_sample")}), db.j(res["equity"]),
                        db.j(res["trades_sample"]), db.j(res["oos"]), "done"))
            res["id"] = bid
            publish(E.BACKTEST_COMPLETED, "timemachine", {"id": bid, "setups": setups, "total_return_pct": res["total_return_pct"],
                                                          "oos_return_pct": res["oos"].get("cagr_pct"), "trades": res["trades"]})
        return res


def _trade_stats(trades: list[dict]) -> dict:
    if not trades:
        return {"trades": 0}
    p = np.array([t["pnl"] for t in trades])
    r = np.array([t["r"] for t in trades])
    w, l = p[p > 0], p[p <= 0]
    return {"trades": len(trades), "win_rate": round(float((p > 0).mean()), 4), "avg_win": round(float(w.mean()), 2) if len(w) else 0,
            "avg_loss": round(float(l.mean()), 2) if len(l) else 0, "profit_factor": round(float(w.sum() / -l.sum()), 3) if l.sum() < 0 else None,
            "expectancy_r": round(float(r.mean()), 3), "avg_days": round(float(np.mean([t["days"] for t in trades])), 1)}


def _metrics(eq: pd.Series, trades: list[dict], capital) -> dict:
    if len(eq) < 2:
        return {"trades": len(trades)}
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    rets = eq.pct_change().dropna()
    out = {"start": str(eq.index[0].date()), "end": str(eq.index[-1].date()), "start_equity": round(float(eq.iloc[0]), 2),
           "end_equity": round(float(eq.iloc[-1]), 2), "total_return_pct": round(float(eq.iloc[-1] / eq.iloc[0] - 1) * 100, 2),
           "cagr_pct": round(float((eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1) * 100, 2) if yrs > 0.5 else None,
           "max_drawdown_pct": round(float((1 - eq / eq.cummax()).max() * 100), 2),
           "sharpe": round(float(rets.mean() / rets.std() * np.sqrt(252)), 3) if rets.std() > 0 else None}
    out.update(_trade_stats(trades))
    return out


def history(limit=20) -> list[dict]:
    rows = db.q("SELECT id, ts, strategy, period, metrics, status FROM backtests ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["metrics"] = json.loads(r["metrics"])
    return rows


def get(bid: int) -> dict | None:
    r = db.one("SELECT * FROM backtests WHERE id=?", (bid,))
    if r:
        for k in ("metrics", "equity", "trades", "oos", "params"):
            r[k] = json.loads(r[k]) if r[k] else None
    return r
