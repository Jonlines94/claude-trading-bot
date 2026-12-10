"""Central event system: every significant action is recorded in `events` and fanned out to live
subscribers (WebSocket clients, the 3D headquarters, the alert engine).

Departments publish and subscribe by event type; none of them call each other's internals for
notifications. Publishing never raises into the caller: an event-store failure is logged, and
trading code never depends on a subscriber being present.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from enum import Enum
from typing import Callable

from . import db

log = logging.getLogger("events")


class E(str, Enum):
    MARKET_DATA_UPDATED = "MARKET_DATA_UPDATED"
    MARKET_DATA_STALE = "MARKET_DATA_STALE"
    SCAN_STARTED = "SCAN_STARTED"
    SCAN_COMPLETED = "SCAN_COMPLETED"
    OPPORTUNITY_IDENTIFIED = "OPPORTUNITY_IDENTIFIED"
    NEWS_ALERT_RECEIVED = "NEWS_ALERT_RECEIVED"
    CONGRESS_DISCLOSURE = "CONGRESS_DISCLOSURE"
    TRADE_PROPOSED = "TRADE_PROPOSED"
    ENTRY_TRIGGERED = "ENTRY_TRIGGERED"
    SETUP_INVALIDATED = "SETUP_INVALIDATED"
    RISK_APPROVED = "RISK_APPROVED"
    RISK_REJECTED = "RISK_REJECTED"
    CAPITAL_RESERVED = "CAPITAL_RESERVED"
    CAPITAL_REJECTED = "CAPITAL_REJECTED"
    ORDER_SUBMITTED = "ORDER_SUBMITTED"
    ORDER_ACCEPTED = "ORDER_ACCEPTED"
    ORDER_REJECTED = "ORDER_REJECTED"
    ORDER_PARTIALLY_FILLED = "ORDER_PARTIALLY_FILLED"
    ORDER_FILLED = "ORDER_FILLED"
    ORDER_CANCELLED = "ORDER_CANCELLED"
    ORDER_CANCEL_FAILED = "ORDER_CANCEL_FAILED"
    ORDER_UNCERTAIN = "ORDER_UNCERTAIN"
    POSITION_UPDATED = "POSITION_UPDATED"
    STOP_LOSS_TRIGGERED = "STOP_LOSS_TRIGGERED"
    EXIT_PLANNED = "EXIT_PLANNED"
    TRADE_CLOSED = "TRADE_CLOSED"
    RECONCILED = "RECONCILED"
    RECONCILIATION_BREAK = "RECONCILIATION_BREAK"
    STRATEGY_PERFORMANCE_UPDATED = "STRATEGY_PERFORMANCE_UPDATED"
    STRATEGY_CANDIDATE = "STRATEGY_CANDIDATE"
    BACKTEST_COMPLETED = "BACKTEST_COMPLETED"
    ALERT_TRIGGERED = "ALERT_TRIGGERED"
    AGENT_STATE = "AGENT_STATE"
    SYSTEM_HEALTH = "SYSTEM_HEALTH"
    EXECUTION_MODE = "EXECUTION_MODE"
    KILL_SWITCH = "KILL_SWITCH"
    RISK_LIMIT_BREACHED = "RISK_LIMIT_BREACHED"


_subs: list[tuple[set[str] | None, Callable[[dict], None]]] = []
_async_subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
_sub_lock = threading.Lock()


def publish(type: E | str, source: str, payload: dict | None = None, *, mode: str | None = None,
            correlation_id: str | None = None) -> dict:
    t = type.value if isinstance(type, E) else str(type)
    ev = {"ts": time.time(), "type": t, "source": source, "mode": mode, "correlation_id": correlation_id,
          "payload": payload or {}}
    try:
        ev["id"] = db.x("INSERT INTO events(ts,type,source,mode,correlation_id,payload) VALUES(?,?,?,?,?,?)",
                        (ev["ts"], t, source, mode, correlation_id, db.j(ev["payload"])))
    except Exception as e:               # the event store must never take trading down
        log.error("event store write failed: %s", e)
        ev["id"] = None
    with _sub_lock:
        subs, asubs = list(_subs), list(_async_subs)
    for types, fn in subs:
        if types is None or t in types:
            try:
                fn(ev)
            except Exception as e:
                log.error("subscriber %s failed on %s: %s", getattr(fn, "__name__", fn), t, e)
    for loop, qu in asubs:
        try:
            loop.call_soon_threadsafe(_offer, qu, ev)
        except RuntimeError:
            pass
    return ev


def _offer(qu: asyncio.Queue, ev: dict) -> None:
    if qu.full():                       # slow client: drop the oldest rather than block publishers
        try:
            qu.get_nowait()
        except asyncio.QueueEmpty:
            pass
    qu.put_nowait(ev)


def subscribe(fn: Callable[[dict], None], types: set[str] | None = None) -> Callable[[], None]:
    item = (set(types) if types else None, fn)
    with _sub_lock:
        _subs.append(item)

    def unsubscribe():
        with _sub_lock:
            if item in _subs:
                _subs.remove(item)
    return unsubscribe


def async_queue(loop: asyncio.AbstractEventLoop, maxsize: int = 500):
    qu: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
    item = (loop, qu)
    with _sub_lock:
        _async_subs.append(item)

    def close():
        with _sub_lock:
            if item in _async_subs:
                _async_subs.remove(item)
    return qu, close


def subscriber_count() -> int:
    with _sub_lock:
        return len(_async_subs)


def recent(limit: int = 200, since_id: int = 0, types: list[str] | None = None, correlation_id: str | None = None) -> list[dict]:
    sql, args = "SELECT * FROM events WHERE id>?", [since_id]
    if types:
        sql += f" AND type IN ({','.join('?' * len(types))})"
        args += types
    if correlation_id:
        sql += " AND correlation_id=?"
        args.append(correlation_id)
    rows = db.q(sql + " ORDER BY id DESC LIMIT ?", (*args, min(int(limit), 2000)))
    for r in rows:
        r["payload"] = json.loads(r["payload"])
    return rows[::-1]
