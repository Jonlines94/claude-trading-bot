"""Specialised agents. Each has one responsibility, typed inputs and outputs, a timeout, an audit record
of every run (inputs, outputs, duration, confidence, evidence), and only the tools it needs.

Decisions are rule-based and reproducible. A language model, when configured, may only write a
plain-English summary of evidence that already exists (`explain`); it never decides, never sizes and
never reaches the broker. Agents hand orders on as OrderIntent schemas; only the order manager talks to
the broker, and only after the risk manager approves."""
from __future__ import annotations

import concurrent.futures as cf
import json
import math
import os
import time
from typing import Any

import numpy as np
import requests
from pydantic import BaseModel

from ..core import db, settings
from ..core.agentstate import set_state
from ..market import data as md
from ..signals import entry as entry_timer
from ..signals import indicators as ind

_POOL = cf.ThreadPoolExecutor(max_workers=4, thread_name_prefix="agent")


class AgentError(RuntimeError):
    pass


class Out(BaseModel):
    model_config = {"extra": "allow"}
    ok: bool = True
    confidence: float | None = None
    evidence: dict = {}
    summary: str = ""


class Agent:
    name = "agent"
    state = "ANALYSING"
    tools: tuple[str, ...] = ()
    timeout = 30.0

    def act(self, **kw) -> Out:
        raise NotImplementedError

    def run(self, correlation_id: str | None = None, task: str = "", **kw) -> Out:
        set_state(self.name, self.state, task or self.__class__.__doc__.splitlines()[0], correlation_id)
        t0 = time.time()
        rid = db.x("INSERT INTO agent_runs(agent,correlation_id,started,status,inputs) VALUES(?,?,?,?,?)",
                   (self.name, correlation_id, t0, "running", db.j(_brief(kw))))
        try:
            out = _POOL.submit(self.act, **kw).result(timeout=self.timeout)
            if not isinstance(out, Out):
                raise AgentError("agent returned an unstructured result")
            db.x("UPDATE agent_runs SET finished=?, status='ok', outputs=?, confidence=?, evidence=? WHERE id=?",
                 (time.time(), db.j(out.model_dump()), out.confidence, db.j(out.evidence), rid))
            set_state(self.name, "IDLE", None, correlation_id)
            return out
        except cf.TimeoutError:
            err = f"timed out after {self.timeout}s"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        db.x("UPDATE agent_runs SET finished=?, status='error', error=? WHERE id=?", (time.time(), err[:500], rid))
        set_state(self.name, "ERROR", task, correlation_id, error=err[:300])
        raise AgentError(f"{self.name}: {err}")


def _brief(kw):
    return {k: (v if isinstance(v, (str, int, float, bool, type(None))) else str(type(v).__name__)) for k, v in kw.items()}


# ---------------------------------------------------------------- 1. market analysis
class MarketAnalysisAgent(Agent):
    """Reads the market regime: index trend, breadth and volatility"""
    name, tools = "market", ("market_data",)

    def act(self, frames: dict) -> Out:
        spy = frames.get("SPY")
        if spy is None:
            return Out(ok=False, summary="SPY data missing; regime unknown", evidence={})
        c = spy.df.close
        above = bool(c.iloc[-1] > ind.sma(c, 200).iloc[-1])
        vol = float(c.pct_change().tail(20).std() * np.sqrt(252) * 100)
        b = [bool(f.df.close.iloc[-1] > ind.sma(f.df.close, 50).iloc[-1]) for s, f in frames.items() if s != "SPY" and len(f.df) > 60]
        breadth = round(100 * sum(b) / len(b), 1) if b else None
        label = "risk-on" if above and (breadth or 0) >= 50 else "risk-off" if not above else "mixed"
        return Out(ok=True, evidence={"spy_above_sma200": above, "spy_close": round(float(c.iloc[-1]), 2),
                                      "spy_sma200": round(float(ind.sma(c, 200).iloc[-1]), 2), "breadth_above_sma50_pct": breadth,
                                      "realised_vol_20d_pct": round(vol, 1), "regime": label, "data": spy.meta()},
                   summary=f"Market {label}: SPY {'above' if above else 'below'} its 200-day average, "
                           f"{breadth}% of stocks above their 50-day, 20-day volatility {vol:.0f}%")


# ---------------------------------------------------------------- 2. technical analysis
class TechnicalAnalysisAgent(Agent):
    """Checks a setup's chart evidence"""
    name, tools = "technical", ("opportunities",)

    def act(self, opp: dict) -> Out:
        i, o = opp["indicators"], opp["evidence"]["observations"]
        checks = {
            "trend_aligned": o["trend"] != "down" or opp["setup"] == "pullback",
            "not_overextended": (i["close"] / i["ema20"] - 1) < 3 * (i["atr_pct"] or 0.02) if i.get("ema20") else True,
            "rsi_not_extreme": (i.get("rsi14") or 50) < 80 or opp["setup"] == "pullback",
            "liquid": (i.get("dollar_vol20") or 0) >= 20e6,
            "stop_below_price": opp["stop"] < opp["price"],
        }
        if opp["setup"] == "breakout":
            checks["volume_confirmed"] = (i.get("vol_z") or 0) > 1
        ok = all(checks.values())
        failed = [k for k, v in checks.items() if not v]
        return Out(ok=ok, confidence=opp.get("confidence"), evidence={"checks": checks, "patterns": o.get("patterns"),
                                                                       "support": o.get("support"), "resistance": o.get("resistance")},
                   summary="Chart evidence consistent with the setup" if ok else f"Chart checks failed: {', '.join(failed)}")


# ---------------------------------------------------------------- 3. news research
HALT_WORDS = ("bankruptcy", "chapter 11", "delist", "fraud", "sec charges", "going concern", "trading halt", "restatement")


class NewsResearchAgent(Agent):
    """Checks recent news and filings for a ticker"""
    name, state, tools = "news", "RESEARCHING", ("news_store",)

    def act(self, symbol: str, hours: int = 72) -> Out:
        rows = db.q("SELECT headline, sentiment, score, kind, url, source, published FROM news WHERE tickers LIKE ? AND published>? "
                    "ORDER BY published DESC LIMIT 30", (f'%"{symbol}"%', time.time() - hours * 3600))
        flags = [r["headline"] for r in rows if any(w in (r["headline"] or "").lower() for w in HALT_WORDS)]
        pos = sum(r["sentiment"] == "bullish" for r in rows)
        neg = sum(r["sentiment"] == "bearish" for r in rows)
        coverage = "none" if not rows else "some"
        return Out(ok=not flags, evidence={"items": len(rows), "bullish": pos, "bearish": neg, "halt_flags": flags,
                                           "coverage": coverage, "latest": rows[:5]},
                   summary=("No recent news found (coverage depends on configured news sources)" if not rows else
                            f"{len(rows)} items in {hours}h: {pos} bullish, {neg} bearish" + (f"; serious flags: {flags[0]}" if flags else "")))


# ---------------------------------------------------------------- 4. strategy evaluation
class StrategyEvaluationAgent(Agent):
    """Checks a setup against approved, tested strategy versions"""
    name, tools = "strategy", ("strategies", "calibration")

    def act(self, opp: dict, regime: dict, technical: dict, news: dict) -> Out:
        from . import strategies
        sv = strategies.active(opp["setup"])
        cal = opp["evidence"].get("calibration") or {}
        reasons = []
        if not sv:
            reasons.append(f"no approved strategy version for '{opp['setup']}'")
        if (cal.get("n") or 0) < 200:
            reasons.append("fewer than 200 historical samples")
        if (cal.get("expectancy_r") or 0) <= 0 or (cal.get("oos_expectancy_r") or 0) <= 0:
            reasons.append("historical expectancy not positive in and out of sample")
        if not technical.get("ok"):
            reasons.append("technical checks failed")
        if not news.get("ok"):
            reasons.append("serious news flag")
        from ..intel import earnings
        if earnings.due(opp["symbol"], 2):
            reasons.append(f"earnings due {earnings.next_date(opp['symbol'])}")
        if regime.get("evidence", {}).get("regime") == "risk-off" and opp["setup"] != "pullback":
            reasons.append("market regime risk-off")
        take = not reasons
        return Out(ok=take, confidence=cal.get("confidence"),
                   evidence={"strategy": sv, "calibration": cal, "reasons": reasons},
                   summary=f"Take: {opp['setup']} v{sv['version']} matches" if take else "Skip: " + "; ".join(reasons))


# ---------------------------------------------------------------- 5. trade planning
class TradePlanningAgent(Agent):
    """Plans entry, stop, target and requested size"""
    name, state, tools = "planner", "TRADING", ("entry_timer", "quotes")

    def act(self, opp: dict, quote: dict | None, equity: float, cfg: dict) -> Out:
        ev = entry_timer.evaluate(opp, quote)
        if ev["state"] != "TRIGGERED":
            return Out(ok=False, evidence={"entry": ev}, summary=f"Entry {ev['state'].lower()}: {'; '.join(ev['reasons'])}")
        px = ev["entry"]
        lim = round(px * (1 + cfg["execution"]["limit_slippage_bps"] / 1e4), 2)
        stop = ev["stop"]
        risk = lim - stop
        target = math.ceil((lim + (opp.get("rr") or 2) * risk) * 100) / 100     # round up: never below the tested reward/risk
        qty = int(equity * cfg["risk"]["risk_per_trade_pct"] / 100 / max(risk, 1e-9))
        return Out(ok=qty >= 1, confidence=opp.get("confidence"),
                   evidence={"entry": ev, "limit_price": lim, "stop_loss": stop, "take_profit": target, "qty": qty},
                   summary=f"Buy up to {qty} {opp['symbol']} at ≤ {lim}, stop {stop}, target {target} (risk manager may reduce)")


# ---------------------------------------------------------------- 8. performance review
class PerformanceReviewAgent(Agent):
    """Compares live results with tested expectations"""
    name, tools = "performance", ("trades", "calibration")

    def act(self, mode: str) -> Out:
        from ..signals import calibrate
        from ..signals.setups import SETUPS
        rows = db.q("SELECT strategy, r_multiple FROM trades WHERE mode=? AND r_multiple IS NOT NULL ORDER BY closed", (mode,))
        out, flags = {}, []
        for s in SETUPS:
            rs = [r["r_multiple"] for r in rows if r["strategy"] == s]
            c = calibrate.confidence(s, "normal")
            exp = c.get("expectancy_r")
            if len(rs) >= 20 and exp is not None:
                recent = np.array(rs[-30:])
                se = recent.std(ddof=1) / np.sqrt(len(recent)) if len(recent) > 1 else 1
                z = (recent.mean() - exp) / se if se else 0
                out[s] = {"trades": len(rs), "recent_avg_r": round(float(recent.mean()), 3), "expected_r": exp, "z": round(float(z), 2)}
                if z < -2:
                    flags.append(f"{s}: recent results significantly below tested expectancy (z={z:.1f})")
            else:
                out[s] = {"trades": len(rs), "note": "fewer than 20 closed trades: too few to judge"}
        return Out(ok=not flags, evidence={"by_strategy": out, "deteriorating": flags},
                   summary="; ".join(flags) if flags else "No strategy shows statistically significant deterioration")


# ---------------------------------------------------------------- optional language model (explanations only)
def llm_status(cfg: dict | None = None) -> dict:
    cfg = cfg or settings.load()
    p = cfg["ai"]["provider"]
    if p == "rules":
        return {"provider": "rules", "status": "healthy", "note": "No language model: all decisions are rule-based"}
    try:
        if p == "ollama":
            r = requests.get(os.environ.get("OLLAMA_URL", "http://localhost:11434") + "/api/tags", timeout=5)
            return {"provider": "ollama", "status": "healthy" if r.ok else "degraded"}
        if p == "anthropic":
            return {"provider": "anthropic", "status": "healthy" if os.environ.get("ANTHROPIC_API_KEY") else "offline",
                    "note": None if os.environ.get("ANTHROPIC_API_KEY") else "ANTHROPIC_API_KEY not set"}
    except Exception as e:
        return {"provider": p, "status": "offline", "error": str(e)[:120]}
    return {"provider": p, "status": "unknown"}


def explain(evidence: dict, cfg: dict | None = None) -> str | None:
    """Optional prose summary of existing evidence. Returns None when no model is configured or it fails;
    callers always have the deterministic summary."""
    cfg = cfg or settings.load()
    p = cfg["ai"]["provider"]
    prompt = ("Summarise this trading evidence in 3 plain sentences for an operator. Do not recommend sizes, "
              "do not add facts. Reply as JSON {\"summary\": str}.\n" + json.dumps(evidence, default=str)[:6000])
    try:
        if p == "anthropic" and os.environ.get("ANTHROPIC_API_KEY"):
            r = requests.post("https://api.anthropic.com/v1/messages", timeout=cfg["ai"]["timeout_sec"],
                              headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"},
                              json={"model": os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"), "max_tokens": 300,
                                    "messages": [{"role": "user", "content": prompt}]})
            txt = r.json()["content"][0]["text"]
        elif p == "ollama":
            r = requests.post(os.environ.get("OLLAMA_URL", "http://localhost:11434") + "/api/chat", timeout=cfg["ai"]["timeout_sec"],
                              json={"model": os.environ.get("OLLAMA_MODEL", "llama3.1"), "stream": False, "format": "json",
                                    "messages": [{"role": "user", "content": prompt}]})
            txt = r.json()["message"]["content"]
        else:
            return None
        return str(json.loads(txt[txt.find("{"): txt.rfind("}") + 1])["summary"])[:800]
    except Exception:
        return None
