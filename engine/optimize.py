"""Optimizer agent: robust parameter sweep on IN-SAMPLE data only.

It doesn't pick the single best grid point (a "fragile peak"). Each point is scored by
how well its NEIGHBOURHOOD performs (the 25th percentile of its neighbours), so it lands on a
"robust plateau" (slide 4's parameter surface). The top plateaus are then sent through the
normal validation pipeline, which uses data the sweep never saw.
"""
from __future__ import annotations
import copy
import itertools
import math

import numpy as np

from . import backtest, evaluate
from .strategy import coerce, validate_spec

GRIDS = {
    "donchian": {"entry_period": [10, 15, 20, 30, 40, 55, 80],
                 "exit_period": [5, 8, 10, 15, 20, 30],
                 "trend_sma": [0, 100, 150, 200, 260, 350]},
    "bollinger": {"bb_period": [10, 15, 20, 30, 40],
                  "bb_std": [1.0, 1.5, 2.0, 2.5, 3.0],
                  "trend_sma": [0, 100, 200, 300]},
    "ema_trend": {"fast": [10, 15, 20, 30, 40],
                  "slow": [50, 75, 100, 150, 200],
                  "stop_atr": [1.5, 2.0, 2.5, 3.0]},
}


def score(m: dict, min_trades: int) -> float:
    """t-stat-like: edge per trade × √trades. Rewards edges that are both real and frequent."""
    if m["trades"] < min_trades:
        return -9.0
    return m["expectancy_r"] * math.sqrt(m["trades"])


def sweep(df, base: dict, cfg: dict, grid: dict | None = None, top: int = 5, verbose=True):
    grid = grid or GRIDS[base["family"]]
    keys = list(grid)
    end = cfg["validation"]["in_sample_end"]
    min_tr = cfg["validation"]["min_trades"]
    shape = [len(grid[k]) for k in keys]
    S = np.full(shape, np.nan)
    specs = {}
    for idx in itertools.product(*[range(n) for n in shape]):
        s = copy.deepcopy(base)
        for k, i in zip(keys, idx):
            s["params"][k] = grid[k][i]
        s = coerce(s)
        if validate_spec(s):
            continue
        m = evaluate.metrics(backtest.run(df, s, cfg, end=end))
        S[idx] = score(m, min_tr)
        specs[idx] = (s, m)
    # robust score = 25th percentile over the ±1-step neighbourhood
    R = np.full(shape, np.nan)
    for idx in specs:
        neigh = [S[tuple(min(max(i + d, 0), n - 1) for i, d, n in zip(idx, ds, shape))]
                 for ds in itertools.product(*[(-1, 0, 1)] * len(keys))]
        neigh = [x for x in neigh if not np.isnan(x)]
        R[idx] = np.percentile(neigh, 25) if neigh else np.nan
    order = sorted(specs, key=lambda i: -np.nan_to_num(R[i], nan=-99))[:top]
    out = []
    for i in order:
        s, m = specs[i]
        out.append({"spec": s, "robust_score": round(float(R[i]), 3), "peak_score": round(float(S[i]), 3),
                    "is_metrics": m, "point": {k: grid[k][j] for k, j in zip(keys, i)}})
        if verbose:
            print(f"  plateau {out[-1]['point']}  robust {R[i]:.2f}  peak {S[i]:.2f}  "
                  f"IS {m['trades']}tr {m['expectancy_r']:+.3f}R")
    return out
