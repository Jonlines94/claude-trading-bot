"""Technical indicators on OHLCV DataFrames (columns open/high/low/close/volume). Pure functions,
no look-ahead: every value at bar t uses bars ≤ t only."""
from __future__ import annotations

import numpy as np
import pandas as pd


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def rsi(s: pd.Series, n: int = 14) -> pd.Series:
    """Wilder's RSI: averages seeded with the simple mean of the first n changes, then smoothed by 1/n."""
    d = s.diff()
    g, l = d.clip(lower=0), -d.clip(upper=0)
    out = pd.Series(np.nan, index=s.index)
    if len(s) <= n:
        return out

    def wilder(x):
        seed = x.iloc[1:n + 1].mean()
        y = x.iloc[n:].copy()
        y.iloc[0] = seed
        return y.ewm(alpha=1 / n, adjust=False).mean()
    ag, al = wilder(g), wilder(l)
    rs = ag / al.replace(0, np.nan)
    r = 100 - 100 / (1 + rs)
    r = r.where(al != 0, 100.0).where((ag != 0) | (al != 0), 50.0)
    out.loc[r.index] = r
    return out


def macd(s: pd.Series, fast=12, slow=26, sig=9) -> pd.DataFrame:
    m = ema(s, fast) - ema(s, slow)
    sg = m.ewm(span=sig, adjust=False, min_periods=sig).mean()
    return pd.DataFrame({"macd": m, "signal": sg, "hist": m - sg})


def bollinger(s: pd.Series, n=20, k=2.0) -> pd.DataFrame:
    m, sd = sma(s, n), s.rolling(n, min_periods=n).std(ddof=0)
    up, lo = m + k * sd, m - k * sd
    return pd.DataFrame({"mid": m, "upper": up, "lower": lo, "width": (up - lo) / m, "pctb": (s - lo) / (up - lo)})


def atr(df: pd.DataFrame, n=14) -> pd.Series:
    pc = df.close.shift()
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def vwap(df: pd.DataFrame, n: int | None = 20) -> pd.Series:
    """Rolling n-bar VWAP on daily bars (typical price × volume); n=None → session-anchored for intraday."""
    tp = (df.high + df.low + df.close) / 3
    pv = tp * df.volume
    if n is None:
        day = df.index.tz_convert("America/New_York").date
        return pv.groupby(day).cumsum() / df.volume.groupby(day).cumsum()
    return pv.rolling(n, min_periods=n).sum() / df.volume.rolling(n, min_periods=n).sum()


def volume_z(df: pd.DataFrame, n=50) -> pd.Series:
    lv = np.log1p(df.volume)
    return (lv - lv.rolling(n, min_periods=n).mean().shift()) / lv.rolling(n, min_periods=n).std().shift()


def rel_strength(close: pd.Series, bench: pd.Series, n=63) -> pd.Series:
    b = bench.reindex(close.index).ffill()
    return close.pct_change(n) - b.pct_change(n)


def adx(df: pd.DataFrame, n=14) -> pd.Series:
    up, dn = df.high.diff(), -df.low.diff()
    pdm = up.where((up > dn) & (up > 0), 0.0)
    ndm = dn.where((dn > up) & (dn > 0), 0.0)
    a = atr(df, n)
    pdi = 100 * pdm.ewm(alpha=1 / n, adjust=False).mean() / a
    ndi = 100 * ndm.ewm(alpha=1 / n, adjust=False).mean() / a
    dx = 100 * (pdi - ndi).abs() / (pdi + ndi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def support_resistance(df: pd.DataFrame, lookback=120, win=5, tol=0.015) -> dict:
    """Swing-pivot levels clustered within `tol`; returns nearest support below / resistance above the last close."""
    d = df.iloc[-lookback:]
    h, l = d.high.to_numpy(), d.low.to_numpy()
    piv = []
    for i in range(win, len(d) - win):
        if h[i] == h[i - win:i + win + 1].max():
            piv.append(h[i])
        if l[i] == l[i - win:i + win + 1].min():
            piv.append(l[i])
    piv.sort()
    levels = []
    for p in piv:
        if levels and abs(p / levels[-1][0] - 1) < tol:
            n = levels[-1][1] + 1
            levels[-1] = ((levels[-1][0] * levels[-1][1] + p) / n, n)
        else:
            levels.append((p, 1))
    c = float(df.close.iloc[-1])
    sup = [lv for lv in levels if lv[0] < c]
    res = [lv for lv in levels if lv[0] > c]
    return {"support": round(max(sup)[0], 4) if sup else None, "support_touches": max(sup)[1] if sup else 0,
            "resistance": round(min(res)[0], 4) if res else None, "resistance_touches": min(res)[1] if res else 0,
            "levels": [round(v, 2) for v, _ in levels[-12:]]}


def candles(df: pd.DataFrame) -> list[str]:
    """Candlestick patterns on the last bar (and the one before)."""
    if len(df) < 3:
        return []
    o, h, l, c = (df[k].iloc[-1] for k in ("open", "high", "low", "close"))
    po, pc_, ph, pl = df.open.iloc[-2], df.close.iloc[-2], df.high.iloc[-2], df.low.iloc[-2]
    rng = max(h - l, 1e-9)
    body = abs(c - o)
    out = []
    if body / rng < 0.1:
        out.append("doji")
    if c > o and pc_ < po and c >= po and o <= pc_:
        out.append("bullish_engulfing")
    if c < o and pc_ > po and o >= pc_ and c <= po:
        out.append("bearish_engulfing")
    lower, upper = min(o, c) - l, h - max(o, c)
    if lower > 2 * body and upper < body and body / rng > 0.05:
        out.append("hammer")
    if upper > 2 * body and lower < body and body / rng > 0.05:
        out.append("shooting_star")
    if h < ph and l > pl:
        out.append("inside_bar")
    return out


def features(df: pd.DataFrame, bench: pd.Series | None = None) -> pd.DataFrame:
    """All indicator columns at once (used by the scanner, the calibration and the backtester)."""
    f = pd.DataFrame(index=df.index)
    c = df.close
    f["close"] = c
    f["ema20"], f["ema50"], f["ema100"], f["sma200"] = ema(c, 20), ema(c, 50), ema(c, 100), sma(c, 200)
    f["rsi14"], f["rsi2"] = rsi(c, 14), rsi(c, 2)
    m = macd(c)
    f["macd"], f["macd_signal"], f["macd_hist"] = m["macd"], m["signal"], m["hist"]
    b = bollinger(c)
    f["bb_upper"], f["bb_lower"], f["bb_width"], f["bb_pctb"] = b["upper"], b["lower"], b["width"], b["pctb"]
    f["atr14"] = atr(df)
    f["atr_pct"] = f.atr14 / c
    f["vwap20"] = vwap(df, 20)
    f["vol_z"] = volume_z(df)
    f["adx14"] = adx(df)
    f["hh20"] = df.high.rolling(20).max().shift()
    f["hh55"] = df.high.rolling(55).max().shift()
    f["ll10"] = df.low.rolling(10).min().shift()
    f["ret1"] = c.pct_change()
    f["ret63"] = c.pct_change(63)
    f["dollar_vol20"] = (c * df.volume).rolling(20).mean()
    f["rs63"] = rel_strength(c, bench) if bench is not None else np.nan
    return f
