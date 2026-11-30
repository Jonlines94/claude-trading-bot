"""Layer 05 — AI research agents.

    Evaluation engine ──► Research lead ──► Diagnose → Hypothesize → Code → Review
                                                              │
                                        new candidate ◄───────┘ → backtest + validation

* Agents see IN-SAMPLE evidence only. Out-of-sample data is reserved for validation,
  so a candidate is always judged on data it never saw while it was built.
* Every candidate is exactly ONE bounded change to the strategy JSON.
* The 'Code' and 'Review' steps are deterministic Python — the LLM proposes,
  it never executes anything and never grades its own work.
* Provider: local Ollama (default), Anthropic API, or a rule-based fallback that
  needs no model at all.
"""
from __future__ import annotations
import copy
import json
import os
import random
import re

import requests

from . import backtest, evaluate, registry, validate
from .strategy import SEARCH_SPACE, FILTERS, validate_spec, count_changes, coerce


# ================================================================ diagnose
def diagnose(df, spec, cfg, name) -> dict:
    """Agent 1: read the in-sample evidence."""
    r = backtest.run(df, spec, cfg, name=name, end=cfg["validation"]["in_sample_end"])
    return {
        "metrics": evaluate.metrics(r),
        "weaknesses": evaluate.find_weaknesses(r),
        "by_regime": evaluate.breakdown(r, "regime").reset_index().to_dict("records"),
        "by_session": evaluate.breakdown(r, "session").reset_index().to_dict("records"),
        "by_exit": evaluate.breakdown(r, "exit_reason").reset_index().to_dict("records"),
        "by_weekday": evaluate.breakdown(r, "weekday").reset_index().to_dict("records"),
        "skipped_signals": r.skipped,
    }


# ================================================================ hypothesize
PROMPT = """You are the research agent for a systematic crypto trading strategy (Binance spot, long-only).
Your job: read the IN-SAMPLE evidence and propose exactly ONE testable change that addresses the
biggest weakness. Prefer changes with a clear causal story over random tuning. Do not repeat a
change that was already tried.

CURRENT STRATEGY (JSON):
{spec}

ALLOWED PARAMETERS for family '{family}' (stay inside min/max):
{space}

ALLOWED FILTERS (can add one, remove one, or change one filter value):
{filters}

IN-SAMPLE EVIDENCE:
{evidence}

ALREADY TRIED (do not repeat):
{tried}

Reply with ONLY a JSON object, no prose, in this shape:
{{"diagnosis": "<one sentence: what is weak and why>",
  "hypothesis": "<one sentence: the change and the expected effect>",
  "change": <ONE OF:
     {{"type": "param", "name": "<param>", "value": <number>}}
     {{"type": "add_filter", "name": "<filter>", "params": {{...}}}}
     {{"type": "remove_filter", "name": "<filter>"}}
     {{"type": "filter_param", "filter": "<filter>", "name": "<param>", "value": <number>}} >}}"""


def _llm(cfg, prompt: str) -> str:
    R = cfg["research"]
    if R["provider"] == "ollama":
        r = requests.post(f"{R['ollama_url']}/api/chat", json={
            "model": R["ollama_model"], "stream": False, "format": "json",
            "options": {"temperature": 0.7},
            "messages": [{"role": "user", "content": prompt}]}, timeout=300)
        r.raise_for_status()
        return r.json()["message"]["content"]
    if R["provider"] == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError("ANTHROPIC_API_KEY not set")
        r = requests.post("https://api.anthropic.com/v1/messages", headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": R["anthropic_model"], "max_tokens": 800,
                  "messages": [{"role": "user", "content": prompt}]}, timeout=120)
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json()["content"])
    raise RuntimeError("rules provider")


def _parse(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON in reply")
    return json.loads(m.group(0))


def hypothesize(cfg, spec, evidence, tried: list[str], rng) -> dict:
    """Agent 2: one testable idea. LLM first, rules as fallback."""
    if cfg["research"]["provider"] != "rules":
        try:
            ev = {k: evidence[k] for k in ("metrics", "weaknesses", "by_regime", "by_session", "by_exit")}
            prompt = PROMPT.format(
                spec=json.dumps(spec, indent=1), family=spec["family"],
                space=json.dumps(SEARCH_SPACE[spec["family"]], indent=1),
                filters=json.dumps(FILTERS, indent=1),
                evidence=json.dumps(ev, indent=1, default=str),
                tried="\n".join(tried[-25:]) or "(nothing yet)")
            out = _parse(_llm(cfg, prompt))
            out["source"] = cfg["research"]["provider"]
            return out
        except Exception as e:  # model offline / bad JSON → fall back, never stall the loop
            registry.event("warn", "agents", f"LLM hypothesis failed ({e}); using rules")
    out = _rules(spec, evidence, tried, rng)
    out["source"] = "rules"
    return out


def _rules(spec, ev, tried, rng) -> dict:
    """Evidence → hypothesis playbook (no model needed)."""
    ideas = []
    weak = " ".join(w["slice"] for w in ev["weaknesses"])
    f = spec.get("filters", {})
    if "regime=low_vol" in weak and "quiet_atr" not in f:
        ideas.append(("Breakouts fail in quiet, low-volatility regimes.",
                      "Trade only when ATR ≥ 0.9× its 240-bar median.",
                      {"type": "add_filter", "name": "quiet_atr", "params": {"lookback": 240, "k": 0.9}}))
    if "regime=high_vol" in weak and "hot_atr" not in f:
        ideas.append(("Losses cluster in the highest-volatility regime.",
                      "Skip entries when ATR > 1.8× its 240-bar median.",
                      {"type": "add_filter", "name": "hot_atr", "params": {"lookback": 240, "k": 1.8}}))
    if ("weekday=Saturday" in weak or "weekday=Sunday" in weak) and "skip_weekend" not in f:
        ideas.append(("Weekend entries underperform (thin liquidity).",
                      "No new entries on Saturday/Sunday.",
                      {"type": "add_filter", "name": "skip_weekend", "params": {}}))
    if "exit_reason=time" in weak and "volume" not in f:
        ideas.append(("Time-stopped trades lose — weak follow-through.",
                      "Require above-median volume on the signal bar.",
                      {"type": "add_filter", "name": "volume", "params": {"lookback": 96, "k": 1.2}}))
    if "exit_reason=time" in weak and "trend_ema" not in f:
        ideas.append(("Entries against the higher-timeframe trend stall.",
                      "Only go long above the 200-bar EMA.",
                      {"type": "add_filter", "name": "trend_ema", "params": {"period": 200}}))
    if "exit_reason=stop" in weak and not spec["params"].get("trail_r"):
        ideas.append(("Stopped trades first ran well into profit, then gave it all back.",
                      "Trail the stop once a trade is +1R.",
                      {"type": "param", "name": "trail_r", "value": 1.0}))
    if "exit_reason=stop" in weak:
        ideas.append(("Stops may be inside normal noise.",
                      "Widen the stop by 25%.",
                      {"type": "param", "name": "stop_atr", "value": spec["params"]["stop_atr"] * 1.25}))
    # exploration: one bounded nudge of a random parameter
    for _ in range(12):
        k = rng.choice(list(SEARCH_SPACE[spec["family"]]))
        b = SEARCH_SPACE[spec["family"]][k]
        v = spec["params"][k] or (b["min"] + b["max"]) / 4
        nv = v * rng.choice([0.75, 0.85, 1.15, 1.3])
        ideas.append((f"Exploration: test sensitivity of {k}.",
                      f"Move {k} from {v} to {nv:.3g}.", {"type": "param", "name": k, "value": nv}))
    for diag, hyp, ch in ideas:
        if json.dumps(ch, sort_keys=True) not in tried:
            return {"diagnosis": diag, "hypothesis": hyp, "change": ch}
    return {"diagnosis": "Playbook exhausted.", "hypothesis": "Random nudge.", "change": ideas[-1][2]}


# ================================================================ code + review
def implement(spec: dict, change: dict) -> dict:
    """Agent 3 ('Code'): apply the change to the JSON spec. Deterministic."""
    s = copy.deepcopy(spec)
    s.setdefault("filters", {})
    t = change.get("type")
    if t == "param":
        s["params"][change["name"]] = change["value"]
    elif t == "add_filter":
        s["filters"][change["name"]] = dict(change.get("params") or {})
    elif t == "remove_filter":
        s["filters"].pop(change["name"], None)
    elif t == "filter_param":
        s["filters"][change["filter"]][change["name"]] = change["value"]
    else:
        raise ValueError(f"unknown change type {t}")
    return coerce(s)


def review(parent: dict, child: dict) -> tuple[bool, list[str]]:
    """Agent 4 ('Review'): bias · logic · risk. Rejects before any compute is spent."""
    problems = validate_spec(child)
    diff = count_changes(parent, child)
    if len(diff) == 0:
        problems.append("no effective change (rounded/clipped to the same value)")
    if len(diff) > 1:
        problems.append(f"more than one change: {diff}")
    # look-ahead is impossible by construction: features use closed bars and fills
    # happen at the next open — the reviewer only has to police the JSON.
    return (not problems), problems


# ================================================================ research lead
def research_round(df, cfg, line: str, n_candidates: int | None = None, seed=None) -> list[dict]:
    """One nightly loop for a strategy line: diagnose the champion, propose N
    candidates, implement, review, validate, register. Returns the tickets."""
    rng = random.Random(seed)
    champ = registry.champion(line)
    if not champ:
        raise RuntimeError(f"No approved version in line '{line}'. Seed it with: python cli.py seed")
    parent_spec, parent_id = champ["spec"], champ["id"]
    registry.event("info", "research", f"researching from {parent_id} ({champ['status']})")
    parent_oos = (champ.get("report") or {}).get("out_of_sample")
    evidence = diagnose(df, parent_spec, cfg, parent_id)
    tried = [json.dumps(t["candidate"].get("change"), sort_keys=True)
             for t in registry.tickets(500)
             if t["version"] == parent_id and isinstance(t.get("candidate"), dict)]
    out = []
    for _ in range(n_candidates or cfg["research"]["candidates_per_night"]):
        log = {"evidence_summary": evidence["metrics"], "weaknesses": evidence["weaknesses"]}
        idea = hypothesize(cfg, parent_spec, evidence, tried, rng)
        change = idea.get("change", {})
        tried.append(json.dumps(change, sort_keys=True))
        log["idea"] = idea
        try:
            child = implement(parent_spec, change)
        except Exception as e:
            tid = registry.add_ticket(parent_id, idea.get("diagnosis", ""), idea.get("hypothesis", ""),
                                      f"could not apply: {e}", {"change": change}, "rejected_review", log)
            out.append(registry.tickets(1)[0]); continue
        ok, problems = review(parent_spec, child)
        diff = count_changes(parent_spec, child)
        log["review"] = problems or ["ok"]
        if not ok:
            registry.add_ticket(parent_id, idea.get("diagnosis", ""), idea.get("hypothesis", ""),
                                "; ".join(diff) or "-", {"change": change}, "rejected_review", log)
            out.append(registry.tickets(1)[0]); continue
        vid = registry.add_version(line, child, parent_id, "validating",
                                   change_note="; ".join(diff), hypothesis=idea.get("hypothesis", ""))
        tid = registry.add_ticket(parent_id, idea.get("diagnosis", ""), idea.get("hypothesis", ""),
                                  f"{vid}: " + "; ".join(diff), {"change": change, "version": vid},
                                  "in_validation", log)
        report = validate.validate(df, child, cfg, vid, parent_oos=parent_oos)
        registry.set_report(vid, report)
        # Search moves on IN-SAMPLE improvement only ("frontier"), so out-of-sample data
        # never steers the search. Frontier versions can be researched further but
        # can't be deployed unless they pass validation.
        parent_is = (champ.get("report") or {}).get("in_sample", {}).get("expectancy_r", -9)
        if report["status"] != "APPROVED" and report["in_sample"]["expectancy_r"] > parent_is + 0.01 \
                and report["in_sample"]["trades"] >= cfg["validation"]["min_trades"]:
            registry.set_status(vid, "frontier")
        registry.update_ticket(tid, status="approved" if report["status"] == "APPROVED" else "rejected")
        registry.event("info", "research", f"{vid} ({'; '.join(diff)}) → {report['status']}")
        out.append(registry.tickets(1)[0])
    return out
