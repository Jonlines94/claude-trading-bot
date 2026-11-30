"""Layer 01 — Data. Binance OHLCV download + local Parquet cache.

Public kline endpoint, no API key needed. Bars are stored in UTC.
"""
from __future__ import annotations
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from . import DATA_DIR

INTERVAL_MS = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000,
}
COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time",
        "quote_volume", "trades", "taker_base", "taker_quote", "ignore"]


def cache_path(symbol: str, interval: str) -> Path:
    return DATA_DIR / f"{symbol}_{interval}.parquet"


def _fetch_chunk(base_url: str, symbol: str, interval: str, start_ms: int) -> list:
    r = requests.get(f"{base_url}/api/v3/klines", params={
        "symbol": symbol, "interval": interval, "startTime": start_ms, "limit": 1000,
    }, timeout=20)
    r.raise_for_status()
    return r.json()


def download(cfg: dict, verbose: bool = True) -> pd.DataFrame:
    """Incrementally download klines into the Parquet cache. Always from mainnet
    (testnet history is thin) — data is public and read-only."""
    sym, iv = cfg["market"]["symbol"], cfg["market"]["interval"]
    base = cfg["exchange"]["base_url"]
    path = cache_path(sym, iv)
    df = pd.read_parquet(path) if path.exists() else pd.DataFrame()
    if len(df):
        start_ms = int(df.index[-1].timestamp() * 1000) + INTERVAL_MS[iv]
    else:
        start_ms = int(pd.Timestamp(cfg["market"]["history_start"], tz="UTC").timestamp() * 1000)

    rows = []
    now_ms = int(time.time() * 1000)
    while start_ms < now_ms:
        chunk = _fetch_chunk(base, sym, iv, start_ms)
        if not chunk:
            break
        rows.extend(chunk)
        start_ms = chunk[-1][0] + INTERVAL_MS[iv]
        if verbose and len(rows) % 20000 < 1000:
            print(f"  {sym} {iv}: {len(rows):,} new bars…")
        time.sleep(0.15)  # stay well under rate limits

    if rows:
        new = _to_frame(rows)
        df = pd.concat([df, new]) if len(df) else new
        df = df[~df.index.duplicated(keep="last")].sort_index()
    # Drop the still-forming bar: only CLOSED bars are ever used (no look-ahead).
    df = df[df.index + pd.Timedelta(milliseconds=INTERVAL_MS[iv]) <= pd.Timestamp.now(tz="UTC")]
    df.to_parquet(path)
    if verbose:
        print(f"  cached {len(df):,} bars → {path.name}")
    return df


def _to_frame(rows: list) -> pd.DataFrame:
    raw = pd.DataFrame(rows, columns=COLS)
    df = pd.DataFrame({
        "open": raw.open.astype(float), "high": raw.high.astype(float),
        "low": raw.low.astype(float), "close": raw.close.astype(float),
        "volume": raw.volume.astype(float),
    })
    df.index = pd.to_datetime(raw.open_time, unit="ms", utc=True)
    df.index.name = "time"
    return df


def recent(cfg: dict, bars: int = 500) -> pd.DataFrame:
    """Latest closed bars straight from the exchange (used by the live runner)."""
    sym, iv = cfg["market"]["symbol"], cfg["market"]["interval"]
    start = int(time.time() * 1000) - INTERVAL_MS[iv] * (bars + 1)
    df = _to_frame(_fetch_chunk(cfg["exchange"]["base_url"], sym, iv, start))
    return df[df.index + pd.Timedelta(milliseconds=INTERVAL_MS[iv]) <= pd.Timestamp.now(tz="UTC")]


def load(cfg: dict) -> pd.DataFrame:
    path = cache_path(cfg["market"]["symbol"], cfg["market"]["interval"])
    if not path.exists():
        raise FileNotFoundError(f"No data cached yet — run:  python cli.py fetch")
    return pd.read_parquet(path)


def synthetic(start="2021-01-01", end="2026-06-01", freq="15min", seed=7) -> pd.DataFrame:
    """Regime-switching random walk with a London-open volatility bump.
    For offline tests only — it has no real edge to find."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, end, freq=freq, tz="UTC")
    n = len(idx)
    regime = np.repeat(rng.choice([0.6, 1.0, 1.8], size=n // 2000 + 1), 2000)[:n]
    hour = idx.hour.values
    session_boost = np.where((hour >= 7) & (hour < 10), 1.6, 1.0)
    vol = 0.0022 * regime * session_boost
    drift = np.where((hour >= 8) & (hour < 9), 0.00012, 0.0)  # small, real-ish effect
    ret = rng.standard_normal(n) * vol + drift
    close = 30000 * np.exp(np.cumsum(ret))
    open_ = np.concatenate([[close[0]], close[:-1]])
    wick = np.abs(rng.standard_normal((n, 2))) * vol[:, None] * close[:, None] * 0.6
    high = np.maximum(open_, close) + wick[:, 0]
    low = np.minimum(open_, close) - wick[:, 1]
    volume = rng.gamma(2.0, 50, n) * regime * session_boost
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close,
                         "volume": volume}, index=pd.Index(idx, name="time"))
