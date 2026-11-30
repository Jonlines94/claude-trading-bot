#!/usr/bin/env python3
"""Alternative data source: build BTCUSDT bars from the public Bitstamp BTC/USD 1-minute
dataset on GitHub (ff137/bitstamp-btcusd-minute-data). Used for the original backtest
because Binance wasn't reachable from the build machine. On your own machine prefer:
    python cli.py fetch       (real Binance klines)
"""
import sys
from pathlib import Path
import pandas as pd

BASE = "https://raw.githubusercontent.com/ff137/bitstamp-btcusd-minute-data/main/data"
out = Path(__file__).resolve().parent.parent / "data"
iv = sys.argv[1] if len(sys.argv) > 1 else "4h"
rule = {"15m": "15min", "1h": "1h", "4h": "4h", "1d": "1D"}[iv]

h = pd.read_csv(f"{BASE}/historical/btcusd_bitstamp_1min_2012-2025.csv.gz")
l = pd.read_csv(f"{BASE}/updates/btcusd_bitstamp_1min_latest.csv")
df = pd.concat([h, l]).drop_duplicates("timestamp").sort_values("timestamp")
df.index = pd.to_datetime(df.timestamp, unit="s", utc=True)
df = df[df.index >= "2020-10-01"].drop(columns="timestamp")
bars = df.resample(rule).agg({"open": "first", "high": "max", "low": "min",
                              "close": "last", "volume": "sum"}).dropna()
bars.index.name = "time"
bars.to_parquet(out / f"BTCUSDT_{iv}.parquet")
print(f"{len(bars):,} {iv} bars → data/BTCUSDT_{iv}.parquet")
