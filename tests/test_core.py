from datetime import date, datetime

import numpy as np
import pandas as pd
import pytest

from engine.market import calendar as cal
from engine.signals import indicators as ind


def test_nyse_calendar():
    h = cal.holidays(2026)
    assert date(2026, 4, 3) in h and date(2026, 7, 3) in h and date(2026, 11, 26) in h and date(2026, 6, 19) in h
    assert date(2026, 11, 27) in cal.early_closes(2026) and date(2026, 12, 24) in cal.early_closes(2026)
    assert date(2027, 12, 24) in cal.holidays(2027)                    # Christmas on Saturday → Friday
    assert cal.session(datetime(2026, 12, 10, 9, 0, tzinfo=cal.NY))["state"] == "pre"
    assert cal.session(datetime(2026, 12, 10, 10, 0, tzinfo=cal.NY))["state"] == "regular"
    assert cal.session(datetime(2026, 11, 27, 13, 30, tzinfo=cal.NY))["state"] == "post"       # early close
    assert cal.session(datetime(2026, 12, 12, 11, 0, tzinfo=cal.NY))["state"] == "closed"      # Saturday


def test_indicators_known_values():
    s = pd.Series([44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84, 46.08, 45.89, 46.03, 45.61, 46.28, 46.28,
                   46.00, 46.03, 46.41, 46.22, 45.64])
    r = ind.rsi(s, 14)
    assert r.iloc[14] == pytest.approx(70.5, abs=0.1)        # Wilder worked example (70.53 with unrounded prices)
    assert ind.sma(s, 5).iloc[4] == pytest.approx(s.iloc[:5].mean())
    up = pd.Series(np.arange(1, 60, dtype=float))
    assert ind.rsi(up, 14).iloc[-1] == 100
    m = ind.macd(up)
    assert m["macd"].iloc[-1] > 0 and np.isfinite(m["hist"].iloc[-1])
    u = up.to_numpy()
    df = pd.DataFrame({"open": u, "high": u + 1, "low": u - 1, "close": u, "volume": 1000.0},
                      index=pd.date_range("2024-01-01", periods=len(up), tz="UTC"))
    assert ind.atr(df).iloc[-1] == pytest.approx(2.0, abs=0.05)
    assert ind.vwap(df, 20).iloc[-1] == pytest.approx(df.close.iloc[-20:].mean(), rel=1e-6)
    b = ind.bollinger(up)
    bb = b.dropna()
    assert len(bb) and (bb["upper"] >= bb["lower"]).all()


def test_no_lookahead_in_features():
    from tests.fakes import series
    df = series(300)
    full = ind.features(df)
    cut = ind.features(df.iloc[:250])
    cols = ["ema20", "rsi14", "macd", "atr14", "hh55", "vol_z", "vwap20"]
    pd.testing.assert_frame_equal(full[cols].iloc[:250], cut[cols], check_exact=False, rtol=1e-9)


def test_backtest_outcome_stop_first():
    from engine.signals.setups import outcome
    df = pd.DataFrame({"open": [100, 100, 100], "high": [101, 112, 100], "low": [99, 94, 99], "close": [100, 100, 100]},
                      index=pd.date_range("2024-01-01", periods=3, tz="UTC"))
    r = outcome(df, 0, {"risk_per_share": 5, "rr": 2, "max_days": 2})
    assert r["exit"] == "stop" and r["r"] == pytest.approx(-1.0)        # both hit in one bar → stop assumed


def test_freshness_rules():
    from engine.market import data as md
    from tests.fakes import series
    f = md.Frame("X", series(30), "t", "t", "1Day")
    assert md.freshness(f) == "fresh"
    old = md.Frame("X", series(30).iloc[:-3], "t", "t", "1Day")
    assert md.freshness(old) == "stale" and md.tradeable(old)[0] is False
    assert md.freshness(None) == "missing"


def test_timemachine_exit_modes_change_outcomes(monkeypatch):
    """Exit settings must reach the simulated positions (regression: they were silently ignored)."""
    import numpy as np
    from engine.desk import timemachine as tm
    from tests.fakes import series
    uni = {"SPY": series(900, drift=0.001, seed=6)}
    for k in range(8):
        uni[f"S{k}"] = series(900, drift=0.0015, seed=20 + k)
    masks = {k: np.ones(len(v), bool) for k, v in uni.items()}
    monkeypatch.setattr("engine.stocks.load", lambda start=None: (uni, masks))
    monkeypatch.setattr("engine.stocks.ETFS", {"SPY"})
    trail = {"setups": {s: {"exit": "trail", "trail_atr": 3.0, "max_days": 500} for s in ("ema_trend", "breakout", "pullback")}}
    tm._CACHE.clear()
    a = tm.run(start="2000-01-01", record=False)
    tm._CACHE.clear()
    b = tm.run(start="2000-01-01", record=False, params=trail)
    tm._CACHE.clear()
    assert a["trades"] and b["trades"]
    assert a["exit_reasons"]["target"] > 0          # fixed targets are hit in the default mode
    assert b["exit_reasons"]["target"] == 0         # trailing mode has no fixed target
