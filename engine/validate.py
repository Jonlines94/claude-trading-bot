"""Layer 06 — Validation & release.  "Never let AI grade its own work."

This module is deliberately independent of the research agents: they cannot see or
change the thresholds (they live in config.yaml under `validation`), and every
candidate faces data and stress tests it never saw while it was built.

Pipeline:  in-sample → out-of-sample → walk-forward → parameter robustness
           → cost ×2 stress → Monte Carlo drawdown → beats parent? → APPROVE / REJECT
"""
from __future__ import annotations
import copy
import numpy as np
import pandas as pd

from . import backtest, evaluate
from .strategy import SEARCH_SPACE, FILTERS, coerce


def _check(name, passed, detail):
    return {"name": name, "passed": bool(passed), "detail": detail}


def walk_forward(df, spec, cfg, name):
    """Split the full history into N consecutive windows; the strategy must hold up
    in most of them (not just one lucky stretch). Returns per-window metrics."""
    n = cfg["validation"]["walk_forward_windows"]
    start = df.index[0] + pd.Timedelta(days=30)        # indicator warm-up
    edges = pd.date_range(start, df.index[-1], periods=n + 1)
    wins = []
    for a, b in zip(edges[:-1], edges[1:]):
        r = backtest.run(df, spec, cfg, name=name, start=a, end=b)
        m = evaluate.metrics(r)
        wins.append({"start": str(a.date()), "end": str(b.date()), "trades": m["trades"],
                     "expectancy_r": m["expectancy_r"], "profit_factor": m["profit_factor"],
                     "net_return_pct": m["net_return_pct"],
                     "passed": m["trades"] >= 5 and m["expectancy_r"] > 0})
    return wins


def param_robustness(df, spec, cfg, name, n=12, seed=11):
    """Jitter every numeric param ±jitter; a robust plateau keeps working,
    a fragile peak falls over."""
    rng = np.random.default_rng(seed)
    j = cfg["validation"]["param_jitter"]
    oos = cfg["validation"]["oos_start"]
    results = []
    for _ in range(n):
        s = copy.deepcopy(spec)
        for k, b in SEARCH_SPACE[s["family"]].items():
            v = s["params"][k]
            if v:
                s["params"][k] = v * (1 + rng.uniform(-j, j))
        for f, fp in s.get("filters", {}).items():
            for k in FILTERS[f]["params"]:
                fp[k] = fp[k] * (1 + rng.uniform(-j, j))
        s = coerce(s)
        if s["family"] == "ema_trend" and s["params"]["fast"] >= s["params"]["slow"]:
            continue
        m = evaluate.metrics(backtest.run(df, s, cfg, name=name, start=None, end=None))
        results.append({"params": s["params"], "expectancy_r": m["expectancy_r"],
                        "profit_factor": m["profit_factor"], "ok": m["expectancy_r"] > 0})
    return results


def monte_carlo(res, cfg, seed=5):
    """Resample the trade sequence with replacement; how deep could drawdowns get
    with the same edge but a different order of wins and losses?"""
    t = res.frame()
    runs = cfg["validation"]["monte_carlo_runs"]
    if t.empty:
        return {"dd_p50": 0, "dd_p95": 0, "fan": []}
    eq_before = np.concatenate([[res.start_equity], res.start_equity + np.cumsum(t.pnl.to_numpy())])[:-1]
    rets = t.pnl.to_numpy() / eq_before
    rng = np.random.default_rng(seed)
    sims = rng.choice(rets, size=(runs, len(rets)), replace=True)
    curves = np.cumprod(1 + sims, axis=1)
    peaks = np.maximum.accumulate(curves, axis=1)
    dds = ((peaks - curves) / peaks).max(axis=1) * 100
    step = max(1, len(rets) // 60)
    fan = {q: np.percentile(curves[:, ::step], q, axis=0).round(4).tolist() for q in (5, 25, 50, 75, 95)}
    return {"dd_p50": round(float(np.percentile(dds, 50)), 2),
            "dd_p95": round(float(np.percentile(dds, 95)), 2), "fan": fan}


def standard_sizing(cfg):
    c = copy.deepcopy(cfg)
    sz = cfg["validation"].get("sizing")
    if sz:
        c["backtest"]["risk_per_trade"] = sz["risk_per_trade"]
        c["risk"]["max_position_pct"] = sz["max_position_pct"]
    return c


def portfolio_check(df, specs: dict, weights: dict, cfg, runs=1000, block=20, seed=3) -> dict:
    """Portfolio-level test at DEPLOYMENT sizing on pre-lockbox data: combine sleeve equity
    curves daily, then block-bootstrap daily returns to estimate the 95th-percentile drawdown."""
    start = df.index[0] + pd.Timedelta(days=30)
    idx = pd.date_range(start.normalize(), df.index[-1].normalize(), freq="1D")
    eq0 = cfg["backtest"]["start_equity"]
    total = None
    for vid, spec in specs.items():
        c = copy.deepcopy(cfg); c["backtest"]["start_equity"] = eq0 * weights[vid]
        r = backtest.run(df, spec, c, start=start)
        e = r.equity.resample("1D").last().reindex(idx).ffill().fillna(eq0 * weights[vid])
        total = e if total is None else total + e
    rets = total.pct_change().dropna().to_numpy()
    rng = np.random.default_rng(seed)
    nb = len(rets) // block
    dds = []
    for _ in range(runs):
        starts = rng.integers(0, len(rets) - block, nb)
        path = np.cumprod(1 + np.concatenate([rets[s:s + block] for s in starts]))
        dds.append(((np.maximum.accumulate(path) - path) / np.maximum.accumulate(path)).max() * 100)
    hist_dd = float(((total.cummax() - total) / total.cummax()).max() * 100)
    p95 = float(np.percentile(dds, 95))
    lim = cfg["validation"].get("portfolio_dd_p95_max_pct", 30)
    yrs = (total.index[-1] - total.index[0]).days / 365
    return {"passed": p95 <= lim, "dd_p95": round(p95, 2), "limit": lim, "historical_dd": round(hist_dd, 2),
            "cagr_pct": round(((total.iloc[-1] / total.iloc[0]) ** (1 / yrs) - 1) * 100, 2),
            "final_equity": round(float(total.iloc[-1]), 2)}


def validate(df, spec, cfg, name, parent_oos: dict | None = None) -> dict:
    cfg = standard_sizing(cfg)
    V = cfg["validation"]
    is_end, oos_start = V["in_sample_end"], V["oos_start"]

    r_is = backtest.run(df, spec, cfg, name=name, end=is_end)
    r_oos = backtest.run(df, spec, cfg, name=name, start=oos_start)
    m_is, m_oos = evaluate.metrics(r_is), evaluate.metrics(r_oos)
    r_stress = backtest.run(df, spec, cfg, name=name, start=oos_start,
                            cost_mult=V["cost_stress_multiplier"])
    m_stress = evaluate.metrics(r_stress)
    wf = walk_forward(df, spec, cfg, name)
    wf_passed = sum(w["passed"] for w in wf)
    pr = param_robustness(df, spec, cfg, name)
    pr_ratio = (sum(x["ok"] for x in pr) / len(pr)) if pr else 0.0
    r_all = backtest.run(df, spec, cfg, name=name)
    mc = monte_carlo(r_all, cfg)

    min_oos_trades = max(10, V["min_trades"] // 2)
    checks = [
        _check("In-sample has enough trades", m_is["trades"] >= V["min_trades"],
               f"{m_is['trades']} trades (min {V['min_trades']})"),
        _check("In-sample edge after costs", m_is["expectancy_r"] > 0,
               f"expectancy {m_is['expectancy_r']:+.3f}R"),
        _check("Out-of-sample test", m_oos["trades"] >= min_oos_trades
               and m_oos["profit_factor"] >= V["min_profit_factor"]
               and m_oos["expectancy_r"] >= V["min_expectancy_r"],
               f"{m_oos['trades']} trades · PF {m_oos['profit_factor']} · "
               f"{m_oos['expectancy_r']:+.3f}R (need PF≥{V['min_profit_factor']}, ≥{V['min_expectancy_r']}R)"),
        _check("Out-of-sample drawdown", m_oos["max_dd_pct"] <= V["max_drawdown_pct"],
               f"max DD {m_oos['max_dd_pct']}% (limit {V['max_drawdown_pct']}%)"),
        _check(f"Walk-forward ({wf_passed} of {len(wf)} windows)",
               wf_passed >= V["walk_forward_min_pass"], f"need {V['walk_forward_min_pass']}"),
        _check("Parameter stability", pr_ratio >= V["param_min_pass_ratio"],
               f"{pr_ratio:.0%} of ±{V['param_jitter']:.0%} neighbours profitable "
               f"(need {V['param_min_pass_ratio']:.0%})"),
        _check(f"Costs × {V['cost_stress_multiplier']:g} stress", m_stress["expectancy_r"] > 0,
               f"expectancy {m_stress['expectancy_r']:+.3f}R with doubled fees+slippage"),
        _check("Monte Carlo drawdown", mc["dd_p95"] <= V["monte_carlo_dd_p95_max_pct"],
               f"95th-percentile DD {mc['dd_p95']}% (limit {V['monte_carlo_dd_p95_max_pct']}%)"),
    ]
    if V.get("must_beat_parent") and parent_oos:
        better = (m_oos["expectancy_r"] > parent_oos.get("expectancy_r", -9)
                  and m_oos["profit_factor"] >= parent_oos.get("profit_factor", 0))
        checks.append(_check("Beats parent out-of-sample", better,
                             f"{m_oos['expectancy_r']:+.3f}R vs parent {parent_oos.get('expectancy_r', 0):+.3f}R"))

    approved = all(c["passed"] for c in checks)
    stitched = pd.concat([pd.Series(dtype=float)] + [
        backtest.run(df, spec, cfg, name=name, start=w["start"], end=w["end"]).frame()
        .set_index("exit_time").r for w in wf])
    return {
        "status": "APPROVED" if approved else "REJECTED",
        "checks": checks,
        "in_sample": m_is, "out_of_sample": m_oos, "cost_stress": m_stress,
        "walk_forward": wf, "param_robustness": pr, "monte_carlo": mc,
        "fingerprint": evaluate.fingerprint(m_is, m_oos, wf_passed / max(1, len(wf)), pr_ratio, mc["dd_p95"]),
        "equity_is": _downsample(r_is.equity), "equity_oos": _downsample(r_oos.equity),
        "stitched_r": [round(float(x), 3) for x in stitched.cumsum().iloc[:: max(1, len(stitched) // 150)]],
        "weaknesses": evaluate.find_weaknesses(r_all),
    }


def _downsample(s: pd.Series, n=200):
    if s.empty:
        return []
    s = s.iloc[:: max(1, len(s) // n)]
    return [[str(i.date()), round(float(v), 2)] for i, v in s.items()]
