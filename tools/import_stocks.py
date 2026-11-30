#!/usr/bin/env python3
"""Download the S&P 500 + ETF daily dataset (survivorship-bias-free, back to 1995) into data/stocks/.

Source: github.com/Johnbrick123/sp500-data (prices.parquet ≈ 235 MB + membership_intervals.parquet).
Note: some failed companies (e.g. Lehman, Bear Stearns) are missing from the free data, so stock
backtests are still slightly optimistic.
"""
from pathlib import Path
import requests

OUT = Path(__file__).resolve().parent.parent / "data" / "stocks"
OUT.mkdir(parents=True, exist_ok=True)
BASE = "https://github.com/Johnbrick123/sp500-data/releases/download/data"

for name in ("prices.parquet", "membership_intervals.parquet"):
    print(f"downloading {name} …")
    with requests.get(f"{BASE}/{name}", stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(OUT / name, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
print("done →", OUT)
