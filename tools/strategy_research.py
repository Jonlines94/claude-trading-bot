"""Second-pass strategy research. Runs a fixed list of variants (no grid search), benchmarks them against
SPY buy-and-hold and the existing EMA stock strategy, applies docs/STRATEGY_CRITERIA.md, and writes
data/strategy_research.json + docs/STRATEGY_RESEARCH.md. Selection uses in-sample results only."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.desk import timemachine as tm  # noqa: E402

START, SPLIT = "2005-01-01", "2019-01-01"
TREND = {"ema_trend": {"exit": "signal", "max_days": 2000},
         "breakout": {"exit": "trail", "trail_atr": 3.0, "max_days": 2000},
         "pullback": {"exit": "signal", "max_days": 10}}


def trail(k):
    return {**TREND, "breakout": {**TREND["breakout"], "trail_atr": k}}


VARIANTS = [
    ("V0 baseline: fixed targets (PR #1)", {}, {}, None, 1),
    ("V1 baseline, costs ×2", {}, {}, None, 2),
    ("V2 baseline, costs ×3", {}, {}, None, 3),
    ("V3 trend exits (signal / 3×ATR trail)", {"setups": TREND}, {}, None, 1),
    ("V4 trend exits, trail 2×ATR", {"setups": trail(2.0)}, {}, None, 1),
    ("V5 trend exits, trail 4×ATR", {"setups": trail(4.0)}, {}, None, 1),
    ("V6 trend exits, costs ×2", {"setups": TREND}, {}, None, 2),
    ("V7 trend exits, EMA trend only", {"setups": TREND}, {}, ["ema_trend"], 1),
    ("V8 trend exits, breakout only", {"setups": TREND}, {}, ["breakout"], 1),
    ("V9 trend exits, pullback only", {"setups": TREND}, {}, ["pullback"], 1),
    ("V10 trend exits, 20 positions × 0.5% risk", {"setups": TREND}, {"max_positions": 20, "risk_per_trade_pct": 0.5}, None, 1),
    ("V11 trend exits, 5 positions × 2% risk", {"setups": TREND}, {"max_positions": 5, "risk_per_trade_pct": 2.0, "max_position_pct": 20.0}, None, 1),
]


def spy_bench():
    from engine import stocks
    uni, _ = stocks.load(start=START)
    c = uni["SPY"].close
    out = {}
    for name, a, b in (("full", START, None), ("is", START, SPLIT), ("oos", SPLIT, None)):
        s = c[c.index >= pd.Timestamp(a, tz="UTC")]
        if b:
            s = s[s.index < pd.Timestamp(b, tz="UTC")]
        yrs = (s.index[-1] - s.index[0]).days / 365.25
        r = s.pct_change().dropna()
        out[name] = {"cagr_pct": round(((s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1) * 100, 2),
                     "max_drawdown_pct": round(float((1 - s / s.cummax()).max() * 100), 2),
                     "sharpe": round(float(r.mean() / r.std() * np.sqrt(252)), 3)}
    return out


def ema_bench():
    from engine import load_config, multi, stocks
    cfg = load_config()
    c = stocks.stock_cfg(cfg)
    uni, masks = stocks.load()
    specs = {k: v for k, v in c["multi"]["strategies"].items()} if "strategies" in c["multi"] else None
    sys.path.insert(0, str(ROOT))
    import cli
    _, _, c2, uni2, masks2, specs2 = cli._stock_inputs(cfg)
    prep = multi.prepare(uni2, specs2, c2)
    out = {}
    for name, a, b in (("full", START, None), ("is", START, SPLIT), ("oos", SPLIT, None)):
        r = multi.run(uni2, specs2, c2, start=a, end=b, prep=prep, start_equity=10000)
        out[name] = {"cagr_pct": r["cagr_pct"], "max_drawdown_pct": r["max_dd_pct"], "trades": r["trades"]}
    return out


def criteria(v, stress, neighbours, spy):
    o, i = v["oos"], v["in_sample"]
    yrs = v["walk_forward"]
    ch = [
        ("OOS Sharpe ≥ 0.70", (o.get("sharpe") or 0) >= 0.70, o.get("sharpe")),
        ("OOS max drawdown ≤ 25%", (o.get("max_drawdown_pct") or 99) <= 25, o.get("max_drawdown_pct")),
        ("OOS CAGR ≥ 6%", (o.get("cagr_pct") or -99) >= 6, o.get("cagr_pct")),
        ("OOS CAGR/maxDD ≥ SPY's", (o.get("cagr_pct") or 0) / max(o.get("max_drawdown_pct") or 99, 1e-9) >= spy["oos"]["cagr_pct"] / spy["oos"]["max_drawdown_pct"],
         round((o.get("cagr_pct") or 0) / max(o.get("max_drawdown_pct") or 99, 1e-9), 3)),
        ("≥150 OOS trades", (o.get("trades") or 0) >= 150, o.get("trades")),
        ("≥60% positive years", sum(y["total_return_pct"] > 0 for y in yrs) / max(len(yrs), 1) >= 0.6,
         f"{sum(y['total_return_pct'] > 0 for y in yrs)}/{len(yrs)}"),
        ("expectancy > 0 IS and OOS", (i.get("expectancy_r") or 0) > 0 and (o.get("expectancy_r") or 0) > 0, (i.get("expectancy_r"), o.get("expectancy_r"))),
        ("costs ×2: OOS CAGR > 0 and Sharpe ≥ 0.5", stress is not None and (stress["oos"].get("cagr_pct") or -1) > 0 and (stress["oos"].get("sharpe") or 0) >= 0.5,
         None if stress is None else (stress["oos"].get("cagr_pct"), stress["oos"].get("sharpe"))),
    ]
    if neighbours:
        base = o.get("cagr_pct") or 0
        worst = max(abs((n["oos"].get("cagr_pct") or 0) - base) / max(abs(base), 1e-9) for n in neighbours)
        ch.append(("neighbour parameters within ±50%", worst < 0.5, round(worst, 3)))
    else:
        ch.append(("neighbour parameters within ±50%", None, "not applicable"))
    return [{"criterion": c, "pass": p, "value": val} for c, p, val in ch]


def main():
    t0 = time.time()
    res = {"generated": time.strftime("%Y-%m-%d %H:%M"), "start": START, "split": SPLIT, "variants": {}}
    res["spy"] = spy_bench()
    print("SPY", res["spy"], flush=True)
    try:
        res["ema_stocks"] = ema_bench()
    except Exception as e:
        res["ema_stocks"] = {"error": f"{type(e).__name__}: {e}"}
    print("EMA", res["ema_stocks"], flush=True)
    for name, params, risk, setups, cm in VARIANTS:
        p = {**params, "risk": risk}
        r = tm.run(setups=setups, start=START, split=SPLIT, params=p, commission_per_share=0.005 * cm, slippage_bps=5.0 * cm,
                   record=False)
        keep = {k: r.get(k) for k in ("cagr_pct", "total_return_pct", "max_drawdown_pct", "sharpe", "trades", "win_rate", "profit_factor",
                                      "expectancy_r", "in_sample", "oos", "walk_forward", "by_setup", "by_regime", "by_volatility",
                                      "by_sector", "exit_reasons")}
        res["variants"][name] = keep
        print(f"{name}: IS sharpe {r['in_sample'].get('sharpe')} OOS cagr {r['oos'].get('cagr_pct')} sharpe {r['oos'].get('sharpe')} "
              f"dd {r['oos'].get('max_drawdown_pct')} trades {r['oos'].get('trades')}  ({time.time() - t0:.0f}s)", flush=True)
    # selection on in-sample Sharpe among cost-normal variants
    pool = {k: v for k, v in res["variants"].items() if "costs" not in k}
    chosen = max(pool, key=lambda k: pool[k]["in_sample"].get("sharpe") or -9)
    res["chosen"] = chosen
    stress_name = {"V0 baseline: fixed targets (PR #1)": "V1 baseline, costs ×2"}.get(chosen) or (
        "V6 trend exits, costs ×2" if chosen.startswith("V3") else None)
    neigh = [res["variants"]["V4 trend exits, trail 2×ATR"], res["variants"]["V5 trend exits, trail 4×ATR"]] if chosen.startswith("V3") else []
    res["criteria"] = criteria(res["variants"][chosen], res["variants"].get(stress_name), neigh, res["spy"])
    res["live_eligible"] = all(c["pass"] is not False for c in res["criteria"])
    (ROOT / "data" / "strategy_research.json").write_text(json.dumps(res, indent=1, default=str))
    print("chosen:", chosen, "eligible:", res["live_eligible"], flush=True)
    for c in res["criteria"]:
        print("  ", "PASS" if c["pass"] else ("n/a " if c["pass"] is None else "FAIL"), c["criterion"], c["value"])


if __name__ == "__main__":
    main()
