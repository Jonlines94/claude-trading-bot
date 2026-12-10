"""NYSE/NASDAQ trading calendar in America/New_York: full-day holidays, 1 pm early closes and
pre/regular/after-hours sessions. Computed from the exchange rules, so it works offline; when a broker
is connected its /v2/calendar can be compared against it (`check_against`).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
PRE, OPEN, CLOSE, POST = time(4, 0), time(9, 30), time(16, 0), time(20, 0)
EARLY = time(13, 0)


def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mo = (h + l - 7 * m + 114) // 31
    return date(y, mo, (h + l - 7 * m + 114) % 31 + 1)


def _nth(y, m, wd, n):           # n-th weekday (0=Mon) of month; n=-1 → last
    if n > 0:
        d = date(y, m, 1)
        d += timedelta(days=(wd - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    d = date(y, m + 1, 1) - timedelta(days=1) if m < 12 else date(y, 12, 31)
    return d - timedelta(days=(d.weekday() - wd) % 7)


def _observed(d: date) -> date | None:
    if d.weekday() == 5:      # Saturday → Friday before (NYSE: not when that Friday is in the prior year)
        f = d - timedelta(days=1)
        return None if f.year != d.year else f
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=64)
def holidays(y: int) -> dict[date, str]:
    h = {}
    for d, n in [(date(y, 1, 1), "New Year's Day"), (date(y, 7, 4), "Independence Day"), (date(y, 12, 25), "Christmas")]:
        o = _observed(d)
        if o:
            h[o] = n
    if y >= 2022:
        o = _observed(date(y, 6, 19))
        if o:
            h[o] = "Juneteenth"
    h[_nth(y, 1, 0, 3)] = "Martin Luther King Jr. Day"
    h[_nth(y, 2, 0, 3)] = "Washington's Birthday"
    h[_easter(y) - timedelta(days=2)] = "Good Friday"
    h[_nth(y, 5, 0, -1)] = "Memorial Day"
    h[_nth(y, 9, 0, 1)] = "Labor Day"
    h[_nth(y, 11, 3, 4)] = "Thanksgiving"
    # next year's New Year falling on Saturday is not observed on Dec 31 (NYSE rule) — handled by _observed
    return h


@lru_cache(maxsize=64)
def early_closes(y: int) -> set[date]:
    out = set()
    j3 = date(y, 7, 3)
    if j3.weekday() < 5 and j3 not in holidays(y) and date(y, 7, 4).weekday() not in (5, 6):
        out.add(j3)
    out.add(_nth(y, 11, 3, 4) + timedelta(days=1))
    c24 = date(y, 12, 24)
    if c24.weekday() < 5 and c24 not in holidays(y):
        out.add(c24)
    return out


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year)


def close_time(d: date) -> time:
    return EARLY if d in early_closes(d.year) else CLOSE


def session(now: datetime | None = None) -> dict:
    """Where the market is right now, with the next open/close, all in New York time."""
    now = (now or datetime.now(NY)).astimezone(NY)
    d, t = now.date(), now.time()
    state = "closed"
    reason = holidays(d.year).get(d) or ("weekend" if d.weekday() >= 5 else None)
    if is_trading_day(d):
        ct = close_time(d)
        if OPEN <= t < ct:
            state = "regular"
        elif PRE <= t < OPEN:
            state = "pre"
        elif ct <= t < POST:
            state = "post"
    nd = d if (is_trading_day(d) and t < OPEN) else next_trading_day(d)
    next_open = datetime.combine(nd, OPEN, NY)
    cd = d if (is_trading_day(d) and t < close_time(d)) else next_trading_day(d)
    next_close = datetime.combine(cd, close_time(cd), NY)
    return {"state": state, "now": now.isoformat(), "date": d.isoformat(), "holiday": reason,
            "early_close": d in early_closes(d.year), "next_open": next_open.isoformat(),
            "next_close": next_close.isoformat(), "timezone": "America/New_York"}


def next_trading_day(d: date) -> date:
    d += timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def prev_trading_day(d: date) -> date:
    d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def last_completed_session(now: datetime | None = None) -> date:
    """Most recent trading day whose regular session has closed."""
    now = (now or datetime.now(NY)).astimezone(NY)
    d = now.date()
    if is_trading_day(d) and now.time() >= close_time(d):
        return d
    return prev_trading_day(d)


def check_against(broker_days: list[dict]) -> list[str]:
    """Compare with a broker calendar ([{date, open, close}]); returns mismatches for the monitor."""
    out = []
    for r in broker_days:
        d = date.fromisoformat(r["date"])
        if not is_trading_day(d):
            out.append(f"{d}: broker trading day, local calendar says closed")
        elif r.get("close", "16:00")[:5] != close_time(d).strftime("%H:%M"):
            out.append(f"{d}: close {r.get('close')} vs local {close_time(d)}")
    return out
