#!/usr/bin/env python3
"""Download multi-coin 4h history into data/universe/4h/.

  python tools/import_universe.py binance [N]   # straight from Binance (preferred, top-N USDT pairs
                                                #   by 24h volume, full history since listing)
  python tools/import_universe.py mirror        # GitHub mirror of Binance data
                                                #   (sungholee0221-ops/crypto-market-data, top ~200 pairs)

Both only cover coins listed TODAY, so coins that were delisted (LUNA, FTT …) are missing:
backtests on this data are optimistic (survivorship bias).
"""
import sys
import time
from pathlib import Path

import pandas as pd
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OUT = ROOT / "data" / "universe" / "4h"
OUT.mkdir(parents=True, exist_ok=True)


def from_mirror():
    R = "https://raw.githubusercontent.com/sungholee0221-ops/crypto-market-data/data"
    syms = pd.read_csv(f"{R}/universe.csv").symbol.tolist()
    for i, s in enumerate(syms, 1):
        try:
            d = pd.read_parquet(f"{R}/4h/{s}.parquet")
            d = d.set_index(pd.to_datetime(d.open_time, utc=True)).drop(columns=["open_time"])
            d.index.name = "time"
            d[["open", "high", "low", "close", "volume", "quote_volume"]].astype(float).to_parquet(OUT / f"{s}.parquet")
            print(f"[{i}/{len(syms)}] {s}")
        except Exception as e:
            print(f"[{i}/{len(syms)}] {s} failed: {e}")


def from_binance(n=150):
    from engine.multi_live import top_symbols, _klines
    base = "https://api.binance.com"
    syms = top_symbols(base, n)
    for i, s in enumerate(syms, 1):
        path = OUT / f"{s}.parquet"
        old = pd.read_parquet(path) if path.exists() else None
        start = int(old.index[-1].timestamp() * 1000) + 1 if old is not None else 1500000000000
        frames = []
        while True:
            r = requests.get(f"{base}/api/v3/klines", params={"symbol": s, "interval": "4h",
                                                               "startTime": start, "limit": 1000}, timeout=20)
            rows = r.json()
            if not rows:
                break
            df = pd.DataFrame(rows).iloc[:, [0, 1, 2, 3, 4, 5, 7]]
            df.columns = ["t", "open", "high", "low", "close", "volume", "quote_volume"]
            df.index = pd.to_datetime(df.pop("t"), unit="ms", utc=True); df.index.name = "time"
            frames.append(df.astype(float))
            start = rows[-1][0] + 1
            if len(rows) < 1000:
                break
            time.sleep(0.1)
        if frames:
            new = pd.concat(frames)
            d = pd.concat([old, new]) if old is not None else new
            d = d[~d.index.duplicated(keep="last")].sort_index()
            d = d[d.index + pd.Timedelta(hours=4) <= pd.Timestamp.now(tz="UTC")]
            d.to_parquet(path)
        print(f"[{i}/{len(syms)}] {s}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "mirror":
        from_mirror()
    else:
        from_binance(int(sys.argv[2]) if len(sys.argv) > 2 else 150)
