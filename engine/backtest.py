"""Layer 03 — Backtest engine (costs · slippage · fills) and the trade record.

Rules that keep it honest:
  * signal on bar t's CLOSE → fill at bar t+1's OPEN (no look-ahead)
  * fees + slippage charged on both sides
  * if stop and target are both touched in one bar, assume the STOP hit first
  * one position at a time, spot (long-only, no leverage)
"""
from __future__ import annotations
from dataclasses import dataclass, asdict, field
import numpy as np
import pandas as pd

from .strategy import generate


@dataclass
class Trade:
    id: str
    symbol: str
    strategy: str
    entry_time: str
    exit_time: str
    session: str
    regime: str
    entry_reason: str
    entry: float
    exit: float
    qty: float
    stop_dist: float
    exit_reason: str
    bars_held: int
    fees: float
    slippage_cost: float
    pnl: float
    r: float
    mae_r: float
    mfe_r: float


@dataclass
class Result:
    trades: list[Trade]
    equity: pd.Series                  # equity after each closed trade (time-indexed)
    start_equity: float
    skipped: int = 0                   # signals blocked by filters (logged, not traded)
    meta: dict = field(default_factory=dict)

    def frame(self) -> pd.DataFrame:
        return pd.DataFrame([asdict(t) for t in self.trades])


def _ts(x):
    t = pd.Timestamp(x)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def run(df: pd.DataFrame, spec: dict, cfg: dict, *, name="strategy",
        cost_mult: float = 1.0, start=None, end=None) -> Result:
    """Backtest `spec` on df. Signals are computed on the full df (warm-up) then
    only trades whose ENTRY is inside [start, end) are taken."""
    sig = generate(df, spec)
    p = spec["params"]
    fee = cfg["costs"]["fee_rate"] * cost_mult
    slip = cfg["costs"]["slippage_bps"] / 10_000 * cost_mult
    risk = cfg["backtest"]["risk_per_trade"]
    eq0 = float(cfg["backtest"]["start_equity"])
    target_r, max_hold = float(p["target_r"]), int(p["max_hold_bars"])
    trail_r = float(p.get("trail_r", 0) or 0)

    o, h, l, c = (sig[k].to_numpy() for k in ("open", "high", "low", "close"))
    sd_arr = sig.stop_dist.to_numpy()
    xs = sig.exit_signal.to_numpy().astype(bool)
    idx = sig.index
    s_mask = sig.signal.to_numpy() == 1
    if start is not None:
        s_mask &= idx >= _ts(start)
    if end is not None:
        s_mask &= idx < _ts(end)
    sig_idx = np.flatnonzero(s_mask)

    equity = eq0
    trades, eq_t, eq_v = [], [], []
    busy_until = -1
    n = len(sig)
    for i in sig_idx:
        if i <= busy_until or i + 1 >= n or not np.isfinite(sd_arr[i]) or sd_arr[i] <= 0:
            continue
        j0 = i + 1
        sd = sd_arr[i]
        entry = o[j0] * (1 + slip)
        qty = min(equity * risk / sd, equity * cfg["risk"]["max_position_pct"] / entry)  # same cap as live
        stop = entry - sd
        target = entry + target_r * sd
        hi_water, lo_water = entry, entry
        exit_px, why, j = None, "time", j0
        for j in range(j0, min(j0 + max_hold, n)):
            if l[j] <= stop:
                exit_px, why = min(o[j], stop) if j > j0 else stop, "stop" if stop < entry else "trail"
                lo_water = min(lo_water, l[j])
                break
            if h[j] >= target:
                exit_px, why = max(o[j], target) if j > j0 else target, "target"
                hi_water = max(hi_water, h[j])
                break
            hi_water, lo_water = max(hi_water, h[j]), min(lo_water, l[j])
            if xs[j] and j + 1 < n:                      # indicator exit → next bar open
                j += 1
                exit_px, why = o[j], "signal"
                break
            if trail_r > 0 and hi_water - entry >= trail_r * sd:
                stop = max(stop, hi_water - sd)
        if exit_px is None:
            exit_px = c[j]
        exit_fill = exit_px * (1 - slip)
        fees = (entry + exit_fill) * qty * fee
        slip_cost = (entry - o[j0] + exit_px - exit_fill) * qty
        pnl = (exit_fill - entry) * qty - fees
        equity += pnl
        r_unit = qty * sd
        trades.append(Trade(
            id=f"T-{len(trades)+1:05d}", symbol=cfg["market"]["symbol"], strategy=name,
            entry_time=str(idx[j0]), exit_time=str(idx[j]),
            session=str(sig.session.iat[i]), regime=str(sig.regime.iat[i]),
            entry_reason=str(sig.reason.iat[i]), entry=round(entry, 6), exit=round(exit_fill, 6),
            qty=qty, stop_dist=sd, exit_reason=why, bars_held=j - j0 + 1,
            fees=round(fees, 4), slippage_cost=round(slip_cost, 4), pnl=round(pnl, 4),
            r=round(pnl / r_unit, 4), mae_r=round((lo_water - entry) / sd, 4),
            mfe_r=round((hi_water - entry) / sd, 4)))
        eq_t.append(idx[j]); eq_v.append(equity)
        busy_until = j
        if equity <= 0:
            break
    eq = pd.Series(eq_v, index=pd.DatetimeIndex(eq_t), dtype=float)
    return Result(trades, eq, eq0, skipped=int(sig.skipped.sum()))
