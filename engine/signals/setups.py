"""Setup definitions shared by the live scanner, the confidence calibration and the backtester, so
all three judge a chart identically. A setup fires on the close of bar t; entries are planned for the
next session's open (no look-ahead)."""
from __future__ import annotations

import numpy as np
import pandas as pd

SETUPS = {
    "ema_trend": {"label": "Trend change: EMA20 crosses above EMA100", "stop_atr": None, "stop_pct": 0.15,
                  "target_r": 3.0, "max_days": 120, "family": "trend"},
    "breakout": {"label": "55-day high breakout on volume", "stop_atr": 2.0, "stop_pct": None,
                 "target_r": 3.0, "max_days": 40, "family": "breakout"},
    "pullback": {"label": "Oversold pullback in an uptrend (RSI2 < 10 above SMA200)", "stop_atr": 2.5, "stop_pct": None,
                 "target_r": 1.5, "max_days": 10, "family": "mean_reversion"},
}


def signals(f: pd.DataFrame, setup: str, regime: pd.Series | None = None) -> pd.Series:
    """Boolean series: setup fired at the close of each bar."""
    reg = regime.reindex(f.index).fillna(False).astype(bool) if regime is not None else pd.Series(True, index=f.index)
    liquid = (f.close >= 5) & (f.dollar_vol20 >= 20e6)
    if setup == "ema_trend":
        cross = (f.ema20 > f.ema100) & (f.ema20.shift() <= f.ema100.shift())
        s = cross & (f.close > f.ema20) & reg
    elif setup == "breakout":
        s = (f.close > f.hh55) & (f.vol_z > 1.0) & (f.adx14 > 20) & (f.close > f.sma200) & reg
    elif setup == "pullback":
        s = (f.rsi2 < 10) & (f.close > f.sma200) & (f.ema50 > f.sma200) & reg
    else:
        raise KeyError(setup)
    return (s & liquid).fillna(False)


def plan(row: pd.Series, setup: str) -> dict:
    """Entry/stop/targets from the signal bar (entry reference = signal close; live entry uses a trigger)."""
    p = SETUPS[setup]
    entry = float(row.close)
    if p["stop_atr"]:
        stop = entry - p["stop_atr"] * float(row.atr14)
    else:
        stop = entry * (1 - p["stop_pct"])
    risk = entry - stop
    targets = [round(entry + k * risk, 2) for k in (1.0, 2.0, p["target_r"]) if k <= p["target_r"]]
    return {"entry": round(entry, 2), "stop": round(stop, 2), "risk_per_share": round(risk, 4),
            "targets": sorted(set(targets)), "rr": p["target_r"], "max_days": p["max_days"]}


def score_bucket(row: pd.Series, setup: str) -> str:
    """Coarse evidence bucket used for calibration (kept coarse so every bucket has enough samples)."""
    if setup == "breakout":
        return "strong" if (row.vol_z > 2 and row.adx14 > 30) else "normal"
    if setup == "pullback":
        return "deep" if row.rsi2 < 3 else "normal"
    if setup == "ema_trend":
        return "strong" if row.adx14 > 25 else "normal"
    return "normal"


def outcome(df: pd.DataFrame, i: int, pl: dict) -> dict | None:
    """Simulate a planned trade from bar i (signal) with entry at the next open. Stop first if both
    stop and target fall inside the same bar (conservative). Returns R multiple and days held."""
    if i + 1 >= len(df):
        return None
    o, h, l, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    e = o[i + 1]
    risk = pl["risk_per_share"]
    if not np.isfinite(e) or risk <= 0:
        return None
    stop = e - risk
    tgt = e + pl["rr"] * risk
    end = min(len(df) - 1, i + pl["max_days"])
    for j in range(i + 1, end + 1):
        if l[j] <= stop:
            px = min(o[j], stop) if j > i + 1 else stop
            return {"r": (px - e) / risk, "days": j - i, "exit": "stop"}
        if h[j] >= tgt:
            px = max(o[j], tgt) if j > i + 1 else tgt
            return {"r": (px - e) / risk, "days": j - i, "exit": "target"}
    if end < i + pl["max_days"]:
        return None                       # still open at the end of the data: not a completed sample
    return {"r": (c[end] - e) / risk, "days": end - i, "exit": "time"}
