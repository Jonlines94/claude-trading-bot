"""The Firm — the trading engine organised as an AI-run investment company.

    Board (you) ◄── escalations only
        │
    CIO / Portfolio manager ── final allocation, daily trade cap
        │
    Data ops · Research · Risk · Compliance
        │
    Buy desk · Sell desk  (the brokers: Binance for crypto, Trading 212 for stocks)
        │
    Operations · Reporting · Internal audit

Every trade idea travels Research → Compliance → Risk → CIO → (AI investment committee) → Buy desk,
and every step writes a memo (table `memos`) so the whole decision chain is auditable.

Authority rules (the important bit):
  * Deterministic departments (Compliance, Risk, CIO) enforce hard limits. They are code, not AI.
  * AI departments (investment committee, analysts, reporting, audit commentary) are ASYMMETRIC:
    they may VETO or SHRINK a trade, never enlarge it, add one, or override a hard limit.
    If the AI is offline or answers nonsense, the rules-based decision stands.
  * Sell-side actions that REDUCE risk (stops, exits) are never blocked by anyone.
"""
from .firm import Firm, Idea  # noqa: F401
