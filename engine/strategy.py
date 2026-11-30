"""Layer 02 — Strategy engine.

A strategy version is plain JSON:  {family, params, filters}.
The research agents can ONLY change values inside SEARCH_SPACE (bounded numbers,
on/off filters). They never write free-form code that gets executed — that keeps
every change reviewable, reproducible and safe to run unattended.

All features use CLOSED bars only. A signal on bar t is filled at bar t+1's open.
"""
from __future__ import annotations
import copy
import numpy as np
import pandas as pd

# ---------------------------------------------------------------- search space
SEARCH_SPACE = {
    "orb": {
        "session_open_hour": {"type": "int", "min": 0, "max": 23, "desc": "UTC hour the session range starts"},
        "range_bars": {"type": "int", "min": 2, "max": 16, "desc": "bars that form the opening range"},
        "entry_window_bars": {"type": "int", "min": 2, "max": 32, "desc": "bars after the range in which a breakout may trigger"},
        "atr_period": {"type": "int", "min": 7, "max": 50},
        "stop_atr": {"type": "float", "min": 0.5, "max": 4.0, "desc": "stop distance in ATRs (= 1R)"},
        "target_r": {"type": "float", "min": 0.8, "max": 6.0, "desc": "take-profit in R"},
        "max_hold_bars": {"type": "int", "min": 4, "max": 192},
        "trail_r": {"type": "float", "min": 0.0, "max": 4.0, "desc": "trail stop once +trail_r R (0 = off)"},
    },
    "ema_trend": {
        "fast": {"type": "int", "min": 5, "max": 60},
        "slow": {"type": "int", "min": 20, "max": 300},
        "atr_period": {"type": "int", "min": 7, "max": 50},
        "stop_atr": {"type": "float", "min": 0.5, "max": 5.0},
        "target_r": {"type": "float", "min": 0.8, "max": 8.0},
        "max_hold_bars": {"type": "int", "min": 8, "max": 400},
        "trail_r": {"type": "float", "min": 0.0, "max": 4.0},
    },
}

# --- families re-implemented from public open-source bots (logic only, our own code) ---
#   donchian    Jesse example-strategies "Donchian" / "TurtleRules" (MIT)   — channel breakout, exit on lower channel
#   supertrend  freqtrade-strategies "Supertrend" (GPL-3, idea only)         — 3 supertrends agree up / down
#   rsi2        Jesse "RSI2" (Larry Connors)                                 — buy oversold dips in an uptrend
#   bollinger   Jesse "SimpleBollinger"                                       — upper-band breakout in uptrend, exit mid-band
#   trend_rider freqtrade "TrendRiderStrategy" (GPL-3, idea only)            — EMA pullback in a bull regime, RSI exit
_COMMON = {
    "atr_period": {"type": "int", "min": 7, "max": 50},
    "stop_atr": {"type": "float", "min": 1.0, "max": 8.0, "desc": "catastrophe stop in ATRs (= 1R)"},
    "target_r": {"type": "float", "min": 1.0, "max": 50.0, "desc": "take-profit in R (high = let the exit signal decide)"},
    "max_hold_bars": {"type": "int", "min": 10, "max": 2000},
    "trail_r": {"type": "float", "min": 0.0, "max": 6.0},
}
SEARCH_SPACE.update({
    "donchian": {"entry_period": {"type": "int", "min": 10, "max": 120},
                 "exit_period": {"type": "int", "min": 5, "max": 80},
                 "trend_sma": {"type": "int", "min": 0, "max": 400, "desc": "only long above SMA (0 = off)"}, **_COMMON},
    "supertrend": {"p1": {"type": "int", "min": 7, "max": 30}, "m1": {"type": "float", "min": 1.0, "max": 7.0},
                   "p2": {"type": "int", "min": 7, "max": 30}, "m2": {"type": "float", "min": 1.0, "max": 7.0},
                   "p3": {"type": "int", "min": 7, "max": 30}, "m3": {"type": "float", "min": 1.0, "max": 7.0}, **_COMMON},
    "rsi2": {"rsi_period": {"type": "int", "min": 2, "max": 6}, "rsi_buy": {"type": "float", "min": 3, "max": 30},
             "trend_sma": {"type": "int", "min": 50, "max": 400}, "exit_sma": {"type": "int", "min": 3, "max": 20}, **_COMMON},
    "bollinger": {"bb_period": {"type": "int", "min": 10, "max": 60}, "bb_std": {"type": "float", "min": 1.0, "max": 3.5},
                  "trend_sma": {"type": "int", "min": 0, "max": 400}, **_COMMON},
    "trend_rider": {"ema_fast": {"type": "int", "min": 5, "max": 20}, "ema_slow": {"type": "int", "min": 15, "max": 60},
                    "rsi_exit": {"type": "float", "min": 65, "max": 90}, "adx_min": {"type": "float", "min": 10, "max": 40},
                    **_COMMON},
})

FILTERS = {
    "quiet_atr": {"desc": "skip when ATR is below its rolling median × k (quiet, choppy market)",
                  "params": {"lookback": {"type": "int", "min": 20, "max": 500},
                             "k": {"type": "float", "min": 0.5, "max": 1.5}}},
    "hot_atr": {"desc": "skip when ATR is above its rolling median × k (chaotic market)",
                "params": {"lookback": {"type": "int", "min": 20, "max": 500},
                           "k": {"type": "float", "min": 1.2, "max": 4.0}}},
    "volume": {"desc": "require signal-bar volume ≥ rolling median × k",
               "params": {"lookback": {"type": "int", "min": 20, "max": 500},
                          "k": {"type": "float", "min": 0.5, "max": 3.0}}},
    "trend_ema": {"desc": "only go long when close is above the EMA(period)",
                  "params": {"period": {"type": "int", "min": 20, "max": 400}}},
    "skip_weekend": {"desc": "no new entries Saturday/Sunday UTC", "params": {}},
    "range_width": {"desc": "require opening-range width between lo×ATR and hi×ATR (orb only)",
                    "params": {"lo": {"type": "float", "min": 0.0, "max": 3.0},
                               "hi": {"type": "float", "min": 0.5, "max": 10.0}}},
}

SEED_STRATEGIES = {
    "orb_btc": {
        "family": "orb",
        "params": {"session_open_hour": 8, "range_bars": 4, "entry_window_bars": 12,
                   "atr_period": 14, "stop_atr": 1.5, "target_r": 2.0,
                   "max_hold_bars": 48, "trail_r": 0.0},
        "filters": {},
    },
    "trend_btc": {
        "family": "ema_trend",
        "params": {"fast": 20, "slow": 100, "atr_period": 14, "stop_atr": 2.0,
                   "target_r": 3.0, "max_hold_bars": 200, "trail_r": 1.5},
        "filters": {},
    },
}


SEED_STRATEGIES.update({
    "donchian_btc": {"family": "donchian", "filters": {},
                     "params": {"entry_period": 20, "exit_period": 10, "trend_sma": 200, "atr_period": 20,
                                "stop_atr": 3.0, "target_r": 50.0, "max_hold_bars": 2000, "trail_r": 0.0}},
    "supertrend_btc": {"family": "supertrend", "filters": {},
                       "params": {"p1": 14, "m1": 4.0, "p2": 14, "m2": 4.0, "p3": 14, "m3": 4.0, "atr_period": 14,
                                  "stop_atr": 4.0, "target_r": 50.0, "max_hold_bars": 2000, "trail_r": 0.0}},
    "rsi2_btc": {"family": "rsi2", "filters": {},
                 "params": {"rsi_period": 2, "rsi_buy": 10, "trend_sma": 200, "exit_sma": 5, "atr_period": 14,
                            "stop_atr": 3.0, "target_r": 50.0, "max_hold_bars": 60, "trail_r": 0.0}},
    "bollinger_btc": {"family": "bollinger", "filters": {},
                      "params": {"bb_period": 20, "bb_std": 2.0, "trend_sma": 200, "atr_period": 14,
                                 "stop_atr": 3.0, "target_r": 50.0, "max_hold_bars": 2000, "trail_r": 0.0}},
    "trendrider_btc": {"family": "trend_rider", "filters": {},
                       "params": {"ema_fast": 9, "ema_slow": 21, "rsi_exit": 78, "adx_min": 25, "atr_period": 14,
                                  "stop_atr": 3.0, "target_r": 50.0, "max_hold_bars": 2000, "trail_r": 2.0}},
})


# ---------------------------------------------------------------- features
def atr(df: pd.DataFrame, n: int) -> pd.Series:
    pc = df.close.shift(1)
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def sma(x, n):
    return x.rolling(n, min_periods=n).mean()


def rsi(close, n):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def adx(df, n=14):
    up, dn = df.high.diff(), -df.low.diff()
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    a = atr(df, n)
    pdi = 100 * pd.Series(pdm, index=df.index).ewm(alpha=1 / n, adjust=False).mean() / a
    mdi = 100 * pd.Series(mdm, index=df.index).ewm(alpha=1 / n, adjust=False).mean() / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False).mean()


def supertrend_dir(df, period, mult):
    """+1 up / -1 down. Standard final-band supertrend."""
    a = atr(df, int(period)).to_numpy()
    hl2 = ((df.high + df.low) / 2).to_numpy()
    c = df.close.to_numpy()
    ub, lb = hl2 + mult * a, hl2 - mult * a
    fu, fl = ub.copy(), lb.copy()
    d = np.ones(len(c))
    for i in range(1, len(c)):
        fu[i] = ub[i] if (ub[i] < fu[i-1] or c[i-1] > fu[i-1]) else fu[i-1]
        fl[i] = lb[i] if (lb[i] > fl[i-1] or c[i-1] < fl[i-1]) else fl[i-1]
        if d[i-1] == 1:
            d[i] = -1 if c[i] < fl[i] else 1
        else:
            d[i] = 1 if c[i] > fu[i] else -1
    return pd.Series(d, index=df.index)


def label_regime(df: pd.DataFrame) -> pd.Series:
    a = atr(df, 14)
    rel = a / a.rolling(500, min_periods=50).median()
    return pd.Series(np.select([rel < 0.8, rel > 1.3], ["low_vol", "high_vol"], "normal_vol"),
                     index=df.index)


def label_session(idx: pd.DatetimeIndex) -> np.ndarray:
    h = idx.hour
    return np.select([h < 7, h < 13, h < 21], ["asia", "london", "new_york"], "late")


# ---------------------------------------------------------------- signals
def generate(df: pd.DataFrame, spec: dict) -> pd.DataFrame:
    """Return df with columns: signal (1 = go long next open), stop_dist, reason."""
    p = spec["params"]
    out = df.copy()
    out["atr"] = atr(df, int(p["atr_period"]))
    if spec["family"] == "orb":
        sig, reason = _orb(out, p, spec.get("filters", {}))
    elif spec["family"] == "ema_trend":
        sig, reason = _ema_trend(out, p)
    elif spec["family"] in IMPORTED:
        sig, ex, reason = IMPORTED[spec["family"]](out, p)
        out["exit_signal"] = ex
    else:
        raise ValueError(f"unknown family {spec['family']}")
    if "exit_signal" not in out:
        out["exit_signal"] = False

    blocked = _apply_filters(out, spec.get("filters", {}))
    out["signal"] = np.where(sig & ~blocked, 1, 0)
    out["reason"] = np.where(out.signal == 1, reason, "")
    out["skipped"] = sig & blocked          # logged, as in the post: signal = "SKIP"
    out["stop_dist"] = out.atr * float(p["stop_atr"])
    out["regime"] = label_regime(df)
    out["session"] = label_session(df.index)
    return out


def _orb(df, p, filters):
    h0 = int(p["session_open_hour"])
    rb, ew = int(p["range_bars"]), int(p["entry_window_bars"])
    t = df.index
    # session id: the date whose session started at h0 (bars before h0 belong to previous day)
    sess = (t - pd.Timedelta(hours=h0)).floor("D")
    bar_no = df.groupby(sess).cumcount().values
    in_range = bar_no < rb
    rh = df.high.where(in_range).groupby(sess).transform("max")
    rl = df.low.where(in_range).groupby(sess).transform("min")
    window = (bar_no >= rb) & (bar_no < rb + ew)
    brk = window & (df.close > rh) & (df.close.shift(1) <= rh.shift(1))
    # only the first breakout per session
    first = brk & (brk.astype(int).groupby(sess).cumsum() == 1)
    if "range_width" in filters:
        f = filters["range_width"]
        width = (rh - rl) / df.atr
        first = first & (width >= f["lo"]) & (width <= f["hi"])
    df["range_hi"], df["range_lo"] = rh, rl
    return first.values, "range_break"


def _ema_trend(df, p):
    fast = df.close.ewm(span=int(p["fast"]), adjust=False).mean()
    slow = df.close.ewm(span=int(p["slow"]), adjust=False).mean()
    cross = (fast > slow) & (fast.shift(1) <= slow.shift(1))
    return cross.values, "ema_cross"


def _donchian(df, p):
    up = df.high.rolling(int(p["entry_period"])).max().shift(1)     # previous N bars (no look-ahead)
    lo = df.low.rolling(int(p["exit_period"])).min().shift(1)
    sig = df.close > up
    if p["trend_sma"]:
        sig &= df.close > sma(df.close, int(p["trend_sma"]))
    return sig.values, (df.close < lo).values, "donchian_break"


def _supertrend(df, p):
    ds = [supertrend_dir(df, p[f"p{i}"], p[f"m{i}"]) for i in (1, 2, 3)]
    allup = (ds[0] == 1) & (ds[1] == 1) & (ds[2] == 1)
    alldn = (ds[0] == -1) & (ds[1] == -1) & (ds[2] == -1)
    sig = allup & ~allup.shift(1, fill_value=False)
    return sig.values, alldn.values, "supertrend_up"


def _rsi2(df, p):
    r = rsi(df.close, int(p["rsi_period"]))
    sig = (df.close > sma(df.close, int(p["trend_sma"]))) & (r <= p["rsi_buy"])
    return sig.values, (df.close > sma(df.close, int(p["exit_sma"]))).values, "rsi2_dip"


def _bollinger(df, p):
    hl2 = (df.high + df.low) / 2
    mid = sma(hl2, int(p["bb_period"]))
    sd = hl2.rolling(int(p["bb_period"])).std()
    sig = df.close > mid + p["bb_std"] * sd
    if p["trend_sma"]:
        sig &= df.close > sma(df.close, int(p["trend_sma"]))
    return sig.values, (df.close < mid).values, "bb_break"


def _trend_rider(df, p):
    ef = df.close.ewm(span=int(p["ema_fast"]), adjust=False).mean()
    es = df.close.ewm(span=int(p["ema_slow"]), adjust=False).mean()
    e50, e200 = df.close.ewm(span=50, adjust=False).mean(), df.close.ewm(span=200, adjust=False).mean()
    bull = (df.close > e200) & (e50 > e200)
    pullback = (df.low <= es * 1.02) & (df.close > es) & (df.close > df.open)
    sig = bull & (ef > es) & pullback & (adx(df) > p["adx_min"])
    ex = (rsi(df.close, 14) > p["rsi_exit"]) | ((ef < es) & (ef.shift(1) >= es.shift(1)))
    return sig.values, ex.values, "ema_pullback"


IMPORTED = {"donchian": _donchian, "supertrend": _supertrend, "rsi2": _rsi2,
            "bollinger": _bollinger, "trend_rider": _trend_rider}


def _apply_filters(df, filters) -> np.ndarray:
    blocked = np.zeros(len(df), dtype=bool)
    for name, f in filters.items():
        if name == "quiet_atr":
            med = df.atr.rolling(int(f["lookback"]), min_periods=10).median()
            blocked |= (df.atr < med * f["k"]).values
        elif name == "hot_atr":
            med = df.atr.rolling(int(f["lookback"]), min_periods=10).median()
            blocked |= (df.atr > med * f["k"]).values
        elif name == "volume":
            med = df.volume.rolling(int(f["lookback"]), min_periods=10).median()
            blocked |= (df.volume < med * f["k"]).values
        elif name == "trend_ema":
            ema = df.close.ewm(span=int(f["period"]), adjust=False).mean()
            blocked |= (df.close < ema).values
        elif name == "skip_weekend":
            blocked |= (df.index.dayofweek >= 5)
        elif name == "range_width":
            pass  # handled inside _orb
        else:
            raise ValueError(f"unknown filter {name}")
    return blocked


# ---------------------------------------------------------------- spec helpers
def validate_spec(spec: dict) -> list[str]:
    """Reviewer check: every value inside bounds, only known keys. Returns problems."""
    errs = []
    fam = spec.get("family")
    if fam not in SEARCH_SPACE:
        return [f"unknown family {fam}"]
    for k, v in spec.get("params", {}).items():
        b = SEARCH_SPACE[fam].get(k)
        if b is None:
            errs.append(f"unknown param {k}")
        elif not (b["min"] <= v <= b["max"]):
            errs.append(f"{k}={v} outside [{b['min']}, {b['max']}]")
    missing = set(SEARCH_SPACE[fam]) - set(spec.get("params", {}))
    if missing:
        errs.append(f"missing params {sorted(missing)}")
    for name, fp in spec.get("filters", {}).items():
        if name not in FILTERS:
            errs.append(f"unknown filter {name}")
            continue
        for k, b in FILTERS[name]["params"].items():
            v = fp.get(k)
            if v is None or not (b["min"] <= v <= b["max"]):
                errs.append(f"filter {name}.{k}={v} outside [{b['min']}, {b['max']}]")
    if fam == "trend_rider" and spec["params"]["ema_fast"] >= spec["params"]["ema_slow"]:
        errs.append("ema_fast must be shorter than ema_slow")
    if fam == "ema_trend" and spec["params"].get("fast", 0) >= spec["params"].get("slow", 1):
        errs.append("fast EMA must be shorter than slow EMA")
    return errs


def count_changes(parent: dict, child: dict) -> list[str]:
    """Describe the diff between two specs (used to enforce 'one change at a time')."""
    ch = []
    for k in set(parent["params"]) | set(child["params"]):
        if parent["params"].get(k) != child["params"].get(k):
            ch.append(f"param {k}: {parent['params'].get(k)} → {child['params'].get(k)}")
    pf, cf = parent.get("filters", {}), child.get("filters", {})
    for k in set(pf) | set(cf):
        if k not in pf:
            ch.append(f"+ filter {k} {cf[k]}")
        elif k not in cf:
            ch.append(f"- filter {k}")
        elif pf[k] != cf[k]:
            ch.append(f"filter {k}: {pf[k]} → {cf[k]}")
    return ch


def coerce(spec: dict) -> dict:
    """Round ints, clip to bounds."""
    s = copy.deepcopy(spec)
    for k, b in SEARCH_SPACE[s["family"]].items():
        if k in s["params"]:
            v = min(max(s["params"][k], b["min"]), b["max"])
            s["params"][k] = int(round(v)) if b["type"] == "int" else round(float(v), 4)
    for name, fp in s.get("filters", {}).items():
        for k, b in FILTERS.get(name, {}).get("params", {}).items():
            if k in fp:
                v = min(max(fp[k], b["min"]), b["max"])
                fp[k] = int(round(v)) if b["type"] == "int" else round(float(v), 4)
    return s
