"""Measured signal confidence.

Confidence is not an LLM's opinion: it is the historical share of past signals of the same setup and
evidence bucket that closed with a profit, measured on point-in-time S&P 500 members (delisted names
included). The in-sample period produces the number used live; the out-of-sample period checks it.
The table records sample size, Wilson 95% lower bound and expectancy in R, so the UI can show the
evidence behind every confidence figure.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

import numpy as np
import pandas as pd

from .. import DATA_DIR
from . import indicators as ind
from . import setups as S

PATH = DATA_DIR / "calibration.json"


def wilson(k: int, n: int, z=1.96) -> float:
    if n == 0:
        return 0.0
    p = k / n
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def _stats(rs: list[float]) -> dict:
    n = len(rs)
    if not n:
        return {"n": 0}
    a = np.array(rs)
    k = int((a > 0).sum())
    win, loss = a[a > 0], a[a <= 0]
    return {"n": n, "win_rate": round(k / n, 4), "wilson_lo": round(wilson(k, n), 4), "avg_r": round(float(a.mean()), 3),
            "avg_win_r": round(float(win.mean()), 3) if len(win) else 0, "avg_loss_r": round(float(loss.mean()), 3) if len(loss) else 0,
            "profit_factor": round(float(win.sum() / -loss.sum()), 3) if len(loss) and loss.sum() < 0 else None}


def regime_series(uni: dict) -> pd.Series:
    spy = uni.get("SPY")
    if spy is None:
        return None
    return spy.close > ind.sma(spy.close, 200)


def build(start="2005-01-01", split="2019-01-01", symbols: list[str] | None = None, verbose=True) -> dict:
    from .. import stocks
    t0 = time.time()
    uni, masks = stocks.load(start=start)
    reg = regime_series(uni)
    bench = uni["SPY"].close if "SPY" in uni else None
    split_ts = pd.Timestamp(split, tz="UTC")
    rows = []
    names = symbols or [s for s in uni if s not in stocks.ETFS]
    for k, sym in enumerate(names):
        df = uni[sym]
        if len(df) < 260:
            continue
        f = ind.features(df, bench)
        mem = masks.get(sym)
        for setup in S.SETUPS:
            sig = S.signals(f, setup, reg).to_numpy().copy()
            if mem is not None:
                sig &= np.asarray(mem, dtype=bool)
            for i in np.flatnonzero(sig):
                row = f.iloc[i]
                pl = S.plan(row, setup)
                oc = S.outcome(df, i, pl)
                if oc:
                    rows.append((setup, S.score_bucket(row, setup), df.index[i] >= split_ts, oc["r"], oc["days"]))
        if verbose and k % 200 == 0:
            print(f"  calibration {k}/{len(names)} symbols, {len(rows)} signals")
    out = {"built": time.strftime("%Y-%m-%d %H:%M:%S"), "start": start, "split": split,
           "end": str(max(d.index[-1] for d in uni.values()).date()), "universe": "S&P 500 point-in-time members",
           "definition": "P(trade closes with R > 0) entering next open; stop/target/time exit per setup",
           "table": {}}
    d = pd.DataFrame(rows, columns=["setup", "bucket", "oos", "r", "days"])
    for (setup, bucket), g in d.groupby(["setup", "bucket"]):
        ins, oos = g[~g.oos], g[g.oos]
        e = {"in_sample": _stats(ins.r.tolist()), "out_of_sample": _stats(oos.r.tolist()),
             "avg_days": round(float(g.days.mean()), 1)}
        if e["in_sample"]["n"] and e["out_of_sample"]["n"]:
            e["calibration_gap"] = round(e["out_of_sample"]["win_rate"] - e["in_sample"]["win_rate"], 4)
        out["table"].setdefault(setup, {})[bucket] = e
    PATH.write_text(json.dumps(out, indent=1))
    if verbose:
        print(f"calibration built from {len(d)} signals in {time.time() - t0:.0f}s → {PATH}")
    return out


_cache = {"mtime": None, "data": None}


def load() -> dict | None:
    if not Path(PATH).exists():
        return None
    m = Path(PATH).stat().st_mtime
    if _cache["mtime"] != m:
        _cache.update(mtime=m, data=json.loads(Path(PATH).read_text()))
    return _cache["data"]


def confidence(setup: str, bucket: str) -> dict:
    t = load()
    if not t:
        return {"confidence": None, "n": 0, "note": "calibration not built (run: python cli.py calibrate)"}
    e = (t["table"].get(setup) or {}).get(bucket) or (t["table"].get(setup) or {}).get("normal")
    if not e or not e["in_sample"]["n"]:
        return {"confidence": None, "n": 0, "note": "no historical samples for this setup"}
    i, o = e["in_sample"], e["out_of_sample"]
    return {"confidence": i["win_rate"], "n": i["n"], "wilson_lo": i["wilson_lo"], "expectancy_r": i["avg_r"],
            "oos_win_rate": o.get("win_rate"), "oos_n": o.get("n", 0), "oos_expectancy_r": o.get("avg_r"),
            "period": f"{t['start']} → {t['split']} (checked {t['split']} → {t['end']})",
            "definition": t["definition"]}
