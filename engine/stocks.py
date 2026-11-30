"""Stocks universe: S&P 500 (point-in-time membership, incl. delisted names) + major ETFs, daily bars.

Data: data/stocks/prices.parquet + data/stocks/membership_intervals.parquet
      (from github.com/Johnbrick123/sp500-data — survivorship-bias-free; `tools/import_stocks.py`).
Prices are split- and dividend-adjusted (open/high/low scaled by adj_close/close), so
returns include dividends, as they would in an accumulating ISA.
"""
from __future__ import annotations
from pathlib import Path

import numpy as np
import pandas as pd

from . import DATA_DIR

STOCK_DIR = DATA_DIR / "stocks"
ETFS = ["SPY", "QQQ", "IWM", "EFA", "TLT", "IEF", "GLD", "VTI"]


def load(start="1997-01-01", include_etfs=True, members_only=True) -> tuple[dict, dict]:
    """Returns (universe: ticker → OHLCV DataFrame, member_masks: ticker → bool array)."""
    p = pd.read_parquet(STOCK_DIR / "prices.parquet",
                        columns=["date", "ticker", "open", "high", "low", "close", "volume", "adj_close"])
    p = p[p.date >= start]
    m = pd.read_parquet(STOCK_DIR / "membership_intervals.parquet")
    m["end"] = m["end"].fillna(pd.Timestamp("2100-01-01"))
    keep = set(m[m.end >= start].ticker) | (set(ETFS) if include_etfs else set())
    p = p[p.ticker.isin(keep)]
    uni, masks = {}, {}
    for t, d in p.groupby("ticker", sort=False):
        d = d.sort_values("date").drop_duplicates("date")
        f = (d.adj_close / d.close).replace([np.inf, -np.inf], np.nan).ffill().fillna(1.0)
        idx = pd.DatetimeIndex(pd.to_datetime(d.date.to_numpy())).tz_localize("UTC")
        df = pd.DataFrame({"open": (d.open * f).to_numpy(), "high": (d.high * f).to_numpy(),
                           "low": (d.low * f).to_numpy(), "close": d.adj_close.to_numpy(),
                           "volume": d.volume.to_numpy()}, index=idx)
        df["quote_volume"] = d.close.to_numpy() * d.volume.to_numpy()       # $ turnover (as traded)
        df = df.dropna()
        df = df[(df.close > 0) & (df.high >= df.low)]
        if len(df) < 260:
            continue
        uni[t] = df
        if t in ETFS:
            # UK retail can't buy US-listed ETFs (PRIIPs/KID rules) → data only (SPY drives the
            # market switch); never traded.
            masks[t] = np.zeros(len(df), dtype=bool)
        elif members_only:
            mm = np.zeros(len(df), dtype=bool)
            for _, r in m[m.ticker == t].iterrows():
                mm |= (df.index >= pd.Timestamp(r.start, tz="UTC")) & (df.index < pd.Timestamp(r.end, tz="UTC"))
            masks[t] = mm
    return uni, masks


def stock_cfg(cfg: dict) -> dict:
    """Overlay the `stocks:` section of config onto a copy of cfg for the multi engine."""
    import copy
    c = copy.deepcopy(cfg)
    S = cfg.get("stocks", {})
    c["costs"] = {"fee_rate": S.get("fee_rate", 0.0015), "slippage_bps": S.get("slippage_bps", 3.0)}
    c["multi"] = dict(cfg["multi"])
    c["multi"].update(S.get("multi", {}))
    c["validation"] = dict(cfg["validation"]); c["validation"].update(S.get("validation", {}))
    if "risk_per_trade" in S:
        c["backtest"]["risk_per_trade"] = S["risk_per_trade"]
    return c
