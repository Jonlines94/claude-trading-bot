import numpy as np
import pandas as pd

from engine.market import calendar as cal
from engine.market import data as md


def series(n=320, start=100.0, drift=0.002, end_shape=None, seed=1):
    """Daily bars ending on the last completed session (so they count as fresh)."""
    rng = np.random.default_rng(seed)
    days, d = [], cal.last_completed_session()
    while len(days) < n:
        days.append(d)
        d = cal.prev_trading_day(d)
    idx = pd.DatetimeIndex(sorted(pd.Timestamp(x) for x in days)).tz_localize("UTC")
    r = drift + rng.normal(0, 0.004, n)
    if end_shape == "pullback":
        r[-3:] = [-0.025, -0.03, -0.028]
    c = start * np.exp(np.cumsum(r))
    o = np.r_[c[0], c[:-1]]
    df = pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.004, "low": np.minimum(o, c) * 0.996, "close": c,
                       "volume": np.full(n, 2_000_000.0)}, index=idx)
    return df


class FakeProvider(md.Provider):
    name = "fake"

    def __init__(self, frames):
        self.frames = frames

    def daily(self, symbols, days=400):
        return {s: md.Frame(s, self.frames[s].iloc[-days:], "fake", "test", "1Day") for s in symbols if s in self.frames}

    def latest(self, symbols):
        return {s: {"price": float(self.frames[s].close.iloc[-1]), "freshness": "fresh"} for s in symbols if s in self.frames}
