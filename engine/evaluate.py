"""Layer 04 — Evaluation engine: performance · risk · robustness, and weakness detection.

"Returns alone lie." Every result is scored on several angles, and the evaluator
looks for the slice of trades (regime × session × weekday …) that is dragging the
strategy down — that slice becomes the research agents' next ticket.
"""
from __future__ import annotations
import numpy as np
import pandas as pd

from .backtest import Result


def metrics(res: Result) -> dict:
    t = res.frame()
    eq0 = res.start_equity
    if t.empty:
        return {"trades": 0, "net_return_pct": 0.0, "profit_factor": 0.0, "expectancy_r": 0.0,
                "win_rate": 0.0, "sharpe": 0.0, "max_dd_pct": 0.0, "longest_losing_streak": 0,
                "cvar95_r": 0.0, "avg_bars_held": 0.0, "fees_paid": 0.0, "final_equity": eq0}
    pnl, r = t.pnl.to_numpy(), t.r.to_numpy()
    gross_win, gross_loss = pnl[pnl > 0].sum(), -pnl[pnl < 0].sum()
    eq = np.concatenate([[eq0], eq0 + np.cumsum(pnl)])
    peak = np.maximum.accumulate(eq)
    dd = (peak - eq) / peak
    # daily returns for Sharpe (crypto trades 365 days)
    daily = res.equity.resample("1D").last().ffill()
    daily = pd.concat([pd.Series([eq0], index=[daily.index[0] - pd.Timedelta(days=1)]), daily])
    dr = daily.pct_change().dropna()
    sharpe = float(dr.mean() / dr.std() * np.sqrt(365)) if dr.std() > 0 else 0.0
    losing = (r <= 0).astype(int)
    streak = max((len(s) for s in "".join(map(str, losing)).split("0")), default=0)
    tail = np.sort(r)[: max(1, int(len(r) * 0.05))]
    return {
        "trades": int(len(t)),
        "net_return_pct": round((eq[-1] / eq0 - 1) * 100, 2),
        "profit_factor": round(float(gross_win / gross_loss), 3) if gross_loss > 0 else 99.0,
        "expectancy_r": round(float(r.mean()), 4),
        "win_rate": round(float((r > 0).mean()), 3),
        "sharpe": round(sharpe, 2),
        "max_dd_pct": round(float(dd.max() * 100), 2),
        "longest_losing_streak": int(streak),
        "cvar95_r": round(float(tail.mean()), 3),
        "avg_bars_held": round(float(t.bars_held.mean()), 1),
        "fees_paid": round(float(t.fees.sum()), 2),
        "final_equity": round(float(eq[-1]), 2),
    }


def breakdown(res: Result, by: str) -> pd.DataFrame:
    t = res.frame()
    if t.empty:
        return pd.DataFrame()
    if by == "weekday":
        t["weekday"] = pd.to_datetime(t.entry_time).dt.day_name()
    if by == "exit_reason":
        pass
    g = t.groupby(by)
    out = pd.DataFrame({
        "trades": g.size(),
        "expectancy_r": g.r.mean().round(3),
        "total_r": g.r.sum().round(2),
        "win_rate": g.r.apply(lambda s: (s > 0).mean()).round(3),
        "avg_mae_r": g.mae_r.mean().round(3),
        "avg_mfe_r": g.mfe_r.mean().round(3),
    })
    return out.sort_values("total_r")


def find_weaknesses(res: Result, min_trades: int = 15) -> list[dict]:
    """Rank the worst slices of trades. Evidence for the research agents."""
    t = res.frame()
    if len(t) < min_trades:
        return [{"slice": "all trades", "symptom": f"too few trades ({len(t)})",
                 "evidence": {"trades": len(t)}}]
    t["weekday"] = pd.to_datetime(t.entry_time).dt.day_name()
    overall = t.r.mean()
    found = []
    for col in ("regime", "session", "weekday", "exit_reason"):
        for key, s in t.groupby(col).r:
            if len(s) >= min_trades and (s.sum() < 0 or s.mean() < overall - 0.1):
                found.append({"slice": f"{col}={key}", "trades": int(len(s)),
                              "expectancy_r": round(float(s.mean()), 3),
                              "total_r": round(float(s.sum()), 2)})
    # exit structure: are winners giving back? are stops too tight?
    stopped = t[t.exit_reason == "stop"]
    if len(stopped) >= min_trades and stopped.mfe_r.mean() > 0.8:
        found.append({"slice": "exit_reason=stop", "trades": int(len(stopped)),
                      "symptom": f"stopped trades first ran +{stopped.mfe_r.mean():.2f}R on average "
                                 "— a trail or nearer target may keep some of it"})
    timed = t[t.exit_reason == "time"]
    if len(timed) >= min_trades and timed.r.mean() < 0:
        found.append({"slice": "exit_reason=time", "trades": int(len(timed)),
                      "expectancy_r": round(float(timed.r.mean()), 3),
                      "symptom": "time-stopped trades lose — entries may lack follow-through"})
    found.sort(key=lambda d: d.get("total_r", 0))
    return found[:6]


def fingerprint(m_is: dict, m_oos: dict, wf_pass: float, param_pass: float, mc_dd95: float) -> dict:
    """Six-axis 0–1 radar (slide 4)."""
    clip = lambda x: float(max(0.0, min(1.0, x)))
    return {
        "return_after_costs": clip(0.5 + m_oos["expectancy_r"] * 2),
        "consistency": clip(wf_pass),
        "drawdown_control": clip(1 - m_oos["max_dd_pct"] / 40),
        "tail_risk": clip(1 + m_oos["cvar95_r"] / 3),
        "out_of_sample": clip(m_oos["profit_factor"] / 2),
        "stability": clip(param_pass),
    }
