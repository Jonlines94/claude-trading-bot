"""Departments and the memo bus. See engine/firm/__init__.py for the org chart and authority rules."""
from __future__ import annotations
import json
import re
from functools import wraps
from dataclasses import dataclass, field, asdict
from pathlib import Path

import numpy as np
import pandas as pd

from .. import registry
from .telemetry import agent_task, record_memo

MEMO_SQL = """CREATE TABLE IF NOT EXISTS memos(
  id INTEGER PRIMARY KEY AUTOINCREMENT, dept TEXT, to_dept TEXT, kind TEXT, book TEXT,
  subject TEXT, decision TEXT, body TEXT, created TEXT)"""


def observed_task(dept, describe):
    """Expose the duration of a real engine operation to the office UI."""
    def decorate(fn):
        @wraps(fn)
        def wrapped(self, *args, **kwargs):
            with agent_task(dept, describe(*args, **kwargs)):
                return fn(self, *args, **kwargs)
        return wrapped
    return decorate


# ================================================================ memo bus
def memo(dept, kind, subject, decision="", body=None, to="", book=""):
    with registry.conn() as c:
        c.execute(MEMO_SQL)
        c.execute("INSERT INTO memos(dept,to_dept,kind,book,subject,decision,body,created) VALUES(?,?,?,?,?,?,?,?)",
                  (dept, to, kind, book, subject, decision, json.dumps(body or {}, default=str), registry.now()))
    record_memo(dept, kind, subject, decision, body or {}, book)


def memos(limit=200, dept=None):
    with registry.conn() as c:
        c.execute(MEMO_SQL)
        q = "SELECT * FROM memos" + (" WHERE dept=?" if dept else "") + " ORDER BY id DESC LIMIT ?"
        rows = c.execute(q, (dept, limit) if dept else (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["body"] = json.loads(d["body"])
        except Exception:
            pass
        out.append(d)
    return out


@dataclass
class Idea:
    book: str                 # "crypto" | "stocks"
    symbol: str
    strategy: str
    price: float
    stop_dist: float
    qty: float                # proposed by the buy desk's sizing rule
    score: float = 0.0        # research ranking score (momentum / liquidity)
    notes: dict = field(default_factory=dict)
    approved_qty: float = 0.0
    trail: list = field(default_factory=list)   # (dept, decision, reason)

    @property
    def notional(self):
        return self.qty * self.price

    def stamp(self, dept, decision, reason):
        self.trail.append((dept, decision, reason))


# ================================================================ departments
class Compliance:
    """Hard rules. Approved strategy versions only, allowed instruments, kill switch, minimums."""
    name = "compliance"

    def review(self, idea: Idea, ctx: dict) -> tuple[bool, str]:
        if Path(ctx["kill_switch"]).exists():
            return False, "kill switch engaged"
        if idea.strategy not in ctx["approved_strategies"]:
            return False, f"{idea.strategy} is not an approved, deployed version"
        if idea.symbol in ctx.get("blocked", set()):
            return False, f"{idea.symbol} is on the restricted list"
        if idea.book == "stocks" and idea.symbol in ctx.get("etfs", set()):
            return False, "US-listed ETFs can't be bought by UK retail accounts"
        if idea.notional < ctx.get("min_notional", 10):
            return False, f"order ${idea.notional:,.2f} below the ${ctx.get('min_notional', 10)} minimum"
        if idea.symbol in ctx.get("pending_symbols", set()):
            return False, "an order for this symbol is already pending (duplicate-order guard)"
        return True, "ok"


class Risk:
    """Position limits and drawdown-aware sizing. Can only shrink or reject."""
    name = "risk"

    def __init__(self, R: dict):
        self.R = R

    def review(self, idea: Idea, ctx: dict) -> tuple[float, str]:
        eq = ctx["equity"]
        R = self.R
        q = idea.qty
        reasons = []
        cap = eq * R.get("max_position_pct", 0.25) / idea.price
        if q > cap:
            q = cap; reasons.append(f"capped at {R.get('max_position_pct', .25):.0%} of book")
        stop_pct = idea.stop_dist / idea.price * 100
        if stop_pct > R.get("max_stop_pct", 30):
            return 0.0, f"stop {stop_pct:.1f}% away — too volatile (limit {R.get('max_stop_pct', 30)}%)"
        dd = ctx.get("book_drawdown_pct", 0)
        tiers = R.get("drawdown_tiers", [])            # e.g. [[15, 0.5], [25, 0.0]]
        for lvl, mult in sorted(tiers, reverse=True):
            if dd >= lvl:
                if mult <= 0:
                    return 0.0, f"book {dd:.1f}% below peak ≥ {lvl}% → no new risk"
                q *= mult; reasons.append(f"book {dd:.1f}% below peak → size ×{mult}")
                break
        if ctx.get("open_positions", 0) >= ctx.get("max_positions", 99):
            return 0.0, "all position slots in use"
        return q, "; ".join(reasons) or "within limits"


class PortfolioManager:
    """CIO: ranks what survived compliance and risk, applies the daily new-trade cap."""
    name = "cio"

    def __init__(self, max_new_per_day: int = 99):
        self.max_new = max_new_per_day

    def decide(self, ideas: list[Idea], free_slots: int) -> list[Idea]:
        live = [i for i in ideas if i.approved_qty > 0]
        live.sort(key=lambda i: -i.score)
        n = min(free_slots, self.max_new)
        for k, i in enumerate(live):
            if k >= n:
                i.approved_qty = 0
                i.stamp(self.name, "defer", f"over today's cap ({n} new positions)")
            else:
                i.stamp(self.name, "approve", f"rank {k + 1} of {len(live)}")
        return [i for i in live if i.approved_qty > 0]


class InvestmentCommittee:
    """AI review of the CIO's list. Asymmetric: may veto or shrink, never add or enlarge.
    provider 'rules' (default) = no AI; 'ollama' / 'anthropic' = LLM judgement."""
    name = "ai_committee"

    PROMPT = """You are the investment committee of a systematic fund. The rules-based desks have
approved the trades below. You may only VETO a trade or REDUCE its size (multiplier 0-1) if you see
a concrete reason: e.g. the symbol looks like a stablecoin/wrapped/leveraged token, a ticker that
looks mis-mapped, extreme concentration in one theme, or obviously stale/broken data.
Do NOT veto just because markets are uncertain — the strategies are validated; be conservative with vetoes.

BOOK: {book}   EQUITY: ${equity:,.0f}   OPEN POSITIONS: {open}
TRADES:
{trades}

Reply ONLY with JSON: {{"decisions": [{{"symbol": "...", "multiplier": 1.0, "reason": "..."}}], "comment": "..."}}"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.provider = cfg.get("firm", {}).get("ai_provider", "rules")

    def review(self, ideas: list[Idea], ctx: dict, llm=None) -> list[Idea]:
        if not ideas or self.provider == "rules" and llm is None:
            for i in ideas:
                i.stamp(self.name, "pass", "rules mode (no AI review)")
            return ideas
        trades = "\n".join(f"- {i.symbol} via {i.strategy}: buy ${i.approved_qty * i.price:,.0f} "
                           f"(stop {i.stop_dist / i.price:.1%} below, rank score {i.score:.3f})" for i in ideas)
        prompt = self.PROMPT.format(book=ideas[0].book, equity=ctx["equity"], open=ctx.get("open_positions", 0),
                                    trades=trades)
        try:
            call = llm or self._llm
            raw = call(prompt)
            data = json.loads(re.search(r"\{.*\}", raw, re.S).group(0))
            dec = {d["symbol"]: d for d in data.get("decisions", []) if "symbol" in d}
            comment = str(data.get("comment", ""))[:500]
        except Exception as e:
            for i in ideas:
                i.stamp(self.name, "pass", f"AI unavailable ({type(e).__name__}) — rules decision stands")
            return ideas
        out = []
        for i in ideas:
            d = dec.get(i.symbol)
            m = 1.0
            if d is not None:
                try:
                    m = float(d.get("multiplier", 1.0))
                except (TypeError, ValueError):
                    m = 1.0
            m = min(1.0, max(0.0, m))                  # ASYMMETRIC: never above 1
            reason = (d or {}).get("reason", "no objection")
            if m <= 0:
                i.approved_qty = 0
                i.stamp(self.name, "veto", reason)
            elif m < 1:
                i.approved_qty *= m
                i.stamp(self.name, f"reduce ×{m:.2f}", reason)
                out.append(i)
            else:
                i.stamp(self.name, "pass", reason)
                out.append(i)
        memo(self.name, "committee", f"{ideas[0].book}: {len(out)}/{len(ideas)} trades cleared", body={"comment": comment})
        return out

    def _llm(self, prompt):
        from ..agents import _llm
        c = dict(self.cfg); c["research"] = dict(self.cfg["research"], provider=self.provider)
        return _llm(c, prompt)


class DataOps:
    name = "data_ops"

    @observed_task("data_ops", lambda frames, book, max_age_days: f"Validating {len(frames)} {book} price series")
    def check(self, frames: dict, book: str, max_age_days: float) -> list[str]:
        issues = []
        now = pd.Timestamp.now(tz="UTC")
        stale = [s for s, f in frames.items() if len(f) and (now - f.index[-1]).total_seconds() / 86400 > max_age_days]
        if stale and len(stale) > 0.2 * max(1, len(frames)):
            issues.append(f"{len(stale)} of {len(frames)} series stale (>{max_age_days} days)")
        jumps = []
        for s, f in frames.items():
            r = f.close.pct_change().tail(5).abs()
            if len(r) and r.max() > (0.6 if book == "crypto" else 0.4):
                jumps.append(s)
        if jumps:
            issues.append(f"suspicious price jumps: {', '.join(jumps[:8])}")
        memo(self.name, "data_check", f"{book}: {len(frames)} series", "issues" if issues else "ok", {"issues": issues}, book=book)
        return issues


class Operations:
    """Reconciliation: internal positions vs broker, every position has a live stop."""
    name = "operations"

    @observed_task("operations", lambda book, internal, broker_positions, stops_ok: f"Reconciling {book} positions with broker")
    def reconcile(self, book: str, internal: dict, broker_positions: dict, stops_ok: dict) -> list[str]:
        breaks = []
        for s, q in internal.items():
            bq = broker_positions.get(s)
            if bq is None:
                breaks.append(f"{s}: we hold {q:g}, broker shows none")
            elif abs(bq - q) > max(1e-6, 0.02 * q):
                breaks.append(f"{s}: we hold {q:g}, broker shows {bq:g}")
            if not stops_ok.get(s, True):
                breaks.append(f"{s}: no live stop-loss order")
        memo(self.name, "reconciliation", f"{book}: {len(internal)} positions checked",
             "breaks" if breaks else "clean", {"breaks": breaks}, book=book)
        return breaks


class Audit:
    """Is live trading behaving like the backtest said it would?"""
    name = "internal_audit"

    @observed_task("internal_audit", lambda book, live_r, expected_r, min_trades=20: f"Auditing {book} live results against tested expectancy")
    def check(self, book: str, live_r: list[float], expected_r: float, min_trades=20) -> dict:
        if len(live_r) < min_trades:
            res = {"status": "insufficient", "trades": len(live_r)}
        else:
            r = np.array(live_r[-60:])
            rng = np.random.default_rng(1)
            boot = rng.choice(r, size=(2000, len(r))).mean(axis=1)
            lo = float(np.percentile(boot, 2.5))
            hi = float(np.percentile(boot, 97.5))
            status = "decay" if hi < expected_r * 0.25 else ("ok" if lo <= expected_r <= hi or lo > expected_r else "watch")
            res = {"status": status, "trades": len(r), "live_mean_r": round(float(r.mean()), 3),
                   "ci95": [round(lo, 3), round(hi, 3)], "expected_r": expected_r}
        memo(self.name, "performance_audit", f"{book}: live vs expected", res["status"], res, book=book)
        return res


# ================================================================ the firm
TIERS = [[15, 0.5], [25, 0.0]]


def effective_settings(cfg: dict) -> dict:
    """config.yaml firm settings with the board's overrides from Firm HQ applied."""
    F = cfg.get("firm", {})
    o = registry.get_state("firm_overrides", {}) or {}
    return {"ai_provider": o.get("ai_provider", F.get("ai_provider", "rules")),
            "max_new": o.get("max_new", F.get("max_new_positions_per_day", 99)),
            "blocked": o.get("blocked", F.get("blocked_symbols", [])),
            "tiers_on": o.get("tiers_on", bool(F.get("risk", {}).get("crypto", {}).get("drawdown_tiers"))),
            "crypto_risk": F.get("risk", {}).get("crypto", {}), "stocks_risk": F.get("risk", {}).get("stocks", {})}


class Firm:
    def __init__(self, cfg: dict):
        import copy
        cfg = copy.deepcopy(cfg)
        e = effective_settings(cfg)
        F = cfg.setdefault("firm", {})
        F["ai_provider"], F["max_new_positions_per_day"], F["blocked_symbols"] = e["ai_provider"], e["max_new"], e["blocked"]
        for b in ("crypto", "stocks"):
            F.setdefault("risk", {}).setdefault(b, {})["drawdown_tiers"] = TIERS if e["tiers_on"] else []
        self.cfg = cfg
        self.compliance = Compliance()
        self.risk = {b: Risk({**cfg["risk"], **F.get("risk", {}).get(b, {})}) for b in ("crypto", "stocks")}
        self.cio = PortfolioManager(F.get("max_new_positions_per_day", 99))
        self.committee = InvestmentCommittee(cfg)
        self.data_ops, self.ops, self.audit = DataOps(), Operations(), Audit()

    # ---- the investment process for new positions
    def review_entries(self, book: str, ideas: list[Idea], ctx: dict, free_slots: int) -> list[Idea]:
        for i in ideas:
            with agent_task("research", f"Evaluating {i.symbol} research signal", {"book": book, "symbol": i.symbol}):
                i.stamp("research", "propose", f"{i.strategy} signal, score {i.score:.3f}")
            with agent_task("compliance", f"Checking {i.symbol} against firm rules", {"book": book, "symbol": i.symbol}):
                ok, why = self.compliance.review(i, ctx)
            if not ok:
                i.stamp("compliance", "reject", why); i.approved_qty = 0; continue
            i.stamp("compliance", "pass", why)
            with agent_task("risk", f"Calculating approved risk for {i.symbol}", {"book": book, "symbol": i.symbol}):
                q, why = self.risk[book].review(i, {**ctx, "open_positions": ctx.get("open_positions", 0)})
            if q <= 0:
                i.stamp("risk", "reject", why); i.approved_qty = 0; continue
            i.approved_qty = min(q, i.qty)
            i.stamp("risk", "pass" if i.approved_qty >= i.qty else "resize", why)
        with agent_task("cio", f"Ranking {len(ideas)} opportunities for {book}", {"book": book, "ideas": len(ideas)}):
            approved = self.cio.decide(ideas, free_slots)
        with agent_task("ai_committee", f"Reviewing {len(approved)} CIO-approved opportunities", {"book": book, "ideas": len(approved)}):
            approved = self.committee.review(approved, ctx, llm=ctx.get("_llm"))
        for i in ideas:
            memo("cio", "trade_decision", f"{book} {i.symbol} ({i.strategy})",
                 "BUY" if i.approved_qty > 0 else "NO", {"trail": i.trail, "qty": i.qty,
                 "approved_qty": i.approved_qty, "price": i.price}, to="buy_desk" if i.approved_qty > 0 else "", book=book)
        return [i for i in ideas if i.approved_qty > 0]

    def record_exit(self, book, symbol, strategy, why, r=None):
        """Sell desk: risk-reducing exits are never blocked, only recorded."""
        memo("sell_desk", "exit", f"{book} {symbol} ({strategy})", why.upper(), {"r": r}, book=book)

    def record_fill(self, book, symbol, strategy, qty, price):
        memo("buy_desk", "fill", f"{book} {symbol} ({strategy})", "FILLED", {"qty": qty, "price": price}, book=book)

    def escalate(self, subject, body=None):
        from ..execution import alert
        memo("board", "escalation", subject, "ACTION NEEDED", body or {}, to="board")
        alert(f"BOARD ESCALATION: {subject}", "error")


def daily_report(cfg) -> str:
    """Reporting department: plain-English daily summary from the memo trail (+ AI narrative if enabled)."""
    m = memos(500)
    today = registry.now()[:10]
    t = [x for x in m if x["created"][:10] == today]
    buys = [x for x in t if x["kind"] == "trade_decision" and x["decision"] == "BUY"]
    nos = [x for x in t if x["kind"] == "trade_decision" and x["decision"] == "NO"]
    exits = [x for x in t if x["kind"] == "exit"]
    esc = [x for x in t if x["kind"] == "escalation"]
    breaks = [x for x in t if x["kind"] == "reconciliation" and x["decision"] == "breaks"]
    lines = [f"Daily report {today}",
             f"- Buy desk: {len(buys)} approved ({', '.join(x['subject'] for x in buys[:8]) or 'none'})",
             f"- Declined: {len(nos)} ideas (compliance/risk/CIO/committee)",
             f"- Sell desk: {len(exits)} exits ({', '.join(x['subject'] + ' ' + x['decision'] for x in exits[:8]) or 'none'})",
             f"- Operations: {'BREAKS: ' + str(len(breaks)) if breaks else 'reconciliation clean'}",
             f"- Escalations to board: {len(esc)}"]
    txt = "\n".join(lines)
    memo("reporting", "daily_report", f"daily report {today}", "", {"text": txt})
    return txt
