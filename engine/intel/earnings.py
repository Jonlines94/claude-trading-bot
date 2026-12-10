"""Earnings calendar (Financial Modeling Prep, FMP_API_KEY). Stored as {symbol: next date}; used by
earnings alerts and shown to the planner as context."""
from __future__ import annotations

import os
from datetime import date, timedelta

import requests

from ..core import db


def refresh(days: int = 30) -> int:
    key = os.environ.get("FMP_API_KEY")
    if not key:
        raise RuntimeError("FMP_API_KEY not set")
    r = requests.get("https://financialmodelingprep.com/stable/earnings-calendar",
                     params={"from": date.today().isoformat(), "to": (date.today() + timedelta(days=days)).isoformat(), "apikey": key},
                     timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"FMP earnings HTTP {r.status_code}")
    cal = {}
    for x in r.json() or []:
        s, d = (x.get("symbol") or "").upper(), x.get("date")
        if s and d and (s not in cal or d < cal[s]):
            cal[s] = d
    db.kv_set("earnings_calendar", {"asof": date.today().isoformat(), "provider": "fmp", "dates": cal})
    return len(cal)


def next_date(symbol: str) -> str | None:
    return ((db.kv_get("earnings_calendar") or {}).get("dates") or {}).get(symbol)


def due(symbol: str, within_days: int) -> bool:
    d = next_date(symbol)
    return bool(d) and 0 <= (date.fromisoformat(d) - date.today()).days <= within_days
