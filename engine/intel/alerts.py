"""Alert engine. Rules are evaluated against real data and real events only:

  price_above / price_below {price}        pct_change {pct}         volume_spike {z}
  rsi_below / rsi_above {value}            breakout {days}          stop_hit / target_hit (positions)
  news {sentiment?}                        earnings {days}          congress (disclosures for the ticker)

Deliveries: in-app (always), webhook (ALERT_WEBHOOK_URL, e.g. Slack/Discord/ntfy), e-mail (SMTP_*)."""
from __future__ import annotations

import json
import os
import smtplib
import time
from email.message import EmailMessage

import requests

from ..core import db
from ..core.agentstate import working
from ..core.events import E, publish, subscribe
from ..signals import indicators as ind

KINDS = {"price_above", "price_below", "pct_change", "volume_spike", "rsi_below", "rsi_above", "breakout",
         "stop_hit", "target_hit", "news", "earnings", "congress"}


def add_rule(kind: str, symbol: str | None, params: dict, channels: list[str], actor: str, once: bool = True) -> int:
    if kind not in KINDS:
        raise ValueError(f"unknown alert kind {kind}")
    bad = set(channels) - {"app", "webhook", "email"}
    if bad:
        raise ValueError(f"unknown channels {bad}")
    return db.x("INSERT INTO alert_rules(kind,symbol,params,channels,once,created,owner) VALUES(?,?,?,?,?,?,?)",
                (kind, (symbol or "").upper() or None, db.j(params), db.j(channels or ["app"]), int(once), time.time(), actor))


def rules(enabled_only=True) -> list[dict]:
    rows = db.q("SELECT * FROM alert_rules" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY id DESC")
    for r in rows:
        r["params"], r["channels"] = json.loads(r["params"]), json.loads(r["channels"])
    return rows


def fire(rule: dict | None, level: str, symbol: str | None, message: str, data: dict | None = None) -> int:
    channels = rule["channels"] if rule else ["app"]
    delivered = {"app": "ok"}
    if "webhook" in channels:
        url = os.environ.get("ALERT_WEBHOOK_URL")
        try:
            if not url:
                raise RuntimeError("ALERT_WEBHOOK_URL not set")
            requests.post(url, json={"text": f"[{level.upper()}] {message}", "symbol": symbol, "data": data}, timeout=10).raise_for_status()
            delivered["webhook"] = "ok"
        except Exception as e:
            delivered["webhook"] = f"failed: {str(e)[:100]}"
    if "email" in channels:
        try:
            m = EmailMessage()
            m["Subject"], m["From"], m["To"] = f"[HQ {level}] {message[:80]}", os.environ["SMTP_FROM"], os.environ["ALERT_EMAIL_TO"]
            m.set_content(message + "\n\n" + json.dumps(data or {}, indent=1, default=str))
            with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", "587")), timeout=15) as s:
                s.starttls()
                if os.environ.get("SMTP_USER"):
                    s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
                s.send_message(m)
            delivered["email"] = "ok"
        except Exception as e:
            delivered["email"] = f"failed: {type(e).__name__}"
    aid = db.x("INSERT INTO alerts(ts,rule_id,level,symbol,message,data,delivered) VALUES(?,?,?,?,?,?,?)",
               (time.time(), rule["id"] if rule else None, level, symbol, message, db.j(data or {}), db.j(delivered)))
    if rule:
        db.x("UPDATE alert_rules SET last_fired=?, enabled=CASE WHEN once=1 THEN 0 ELSE enabled END WHERE id=?", (time.time(), rule["id"]))
    publish(E.ALERT_TRIGGERED, "alerts", {"id": aid, "level": level, "symbol": symbol, "message": message, "delivered": delivered})
    return aid


def evaluate_market(frames: dict) -> int:
    """Evaluate price/indicator rules on fresh frames {symbol: Frame}."""
    n = 0
    with working("alerts", "ANALYSING", "Evaluating alert rules"):
        for r in rules():
            fr = frames.get(r["symbol"]) if r["symbol"] else None
            if fr is None or r["kind"] in ("news", "congress", "earnings", "stop_hit", "target_hit"):
                continue
            df, p = fr.df, r["params"]
            c = float(df.close.iloc[-1])
            msg = None
            if r["kind"] == "price_above" and c >= p["price"]:
                msg = f"{r['symbol']} at {c:.2f} ≥ {p['price']}"
            elif r["kind"] == "price_below" and c <= p["price"]:
                msg = f"{r['symbol']} at {c:.2f} ≤ {p['price']}"
            elif r["kind"] == "pct_change" and len(df) > 1 and abs(c / df.close.iloc[-2] - 1) * 100 >= p["pct"]:
                msg = f"{r['symbol']} moved {(c / df.close.iloc[-2] - 1) * 100:+.1f}%"
            elif r["kind"] == "volume_spike" and (ind.volume_z(df).iloc[-1] or 0) >= p.get("z", 2):
                msg = f"{r['symbol']} volume spike (z={ind.volume_z(df).iloc[-1]:.1f})"
            elif r["kind"] in ("rsi_below", "rsi_above"):
                v = float(ind.rsi(df.close).iloc[-1])
                if (r["kind"] == "rsi_below" and v <= p["value"]) or (r["kind"] == "rsi_above" and v >= p["value"]):
                    msg = f"{r['symbol']} RSI {v:.0f}"
            elif r["kind"] == "breakout" and c > df.high.iloc[-p.get("days", 20) - 1:-1].max():
                msg = f"{r['symbol']} broke its {p.get('days', 20)}-day high at {c:.2f}"
            if msg:
                fire(r, "info", r["symbol"], msg, {"price": c, "data": fr.meta()})
                n += 1
    return n


def _on_event(ev: dict) -> None:
    t, pl = ev["type"], ev["payload"]
    for r in rules():
        if r["kind"] == "news" and t == "NEWS_ALERT_RECEIVED" and (not r["symbol"] or r["symbol"] in pl.get("tickers", [])):
            if not r["params"].get("sentiment") or r["params"]["sentiment"] == pl.get("sentiment"):
                fire(r, "info", r["symbol"], f"News: {pl.get('headline')}", pl)
        elif r["kind"] == "congress" and t == "CONGRESS_DISCLOSURE" and r["symbol"] == pl.get("ticker"):
            fire(r, "info", r["symbol"], f"Disclosure (delayed {pl.get('delay_days')}d): {pl.get('member')} {pl.get('tx_type')} {pl.get('ticker')}", pl)
        elif r["kind"] == "stop_hit" and t == "ORDER_FILLED" and pl.get("side") == "sell" and str(pl.get("client_order_id", "")).endswith("-sl") \
                and (not r["symbol"] or r["symbol"] == pl.get("symbol")):
            fire(r, "warn", pl.get("symbol"), f"Stop-loss filled on {pl.get('symbol')} at {pl.get('avg_price')}", pl)
    if t in ("RISK_LIMIT_BREACHED", "KILL_SWITCH", "RECONCILIATION_BREAK", "ORDER_UNCERTAIN", "ORDER_CANCEL_FAILED"):
        fire(None, "critical" if t != "KILL_SWITCH" else "warn", pl.get("symbol"), f"{t.replace('_', ' ').title()}", pl)


_unsub = None


def start() -> None:
    global _unsub
    if _unsub is None:
        _unsub = subscribe(_on_event, {"NEWS_ALERT_RECEIVED", "CONGRESS_DISCLOSURE", "ORDER_FILLED", "RISK_LIMIT_BREACHED",
                                       "KILL_SWITCH", "RECONCILIATION_BREAK", "ORDER_UNCERTAIN", "ORDER_CANCEL_FAILED"})


def recent(limit=100) -> list[dict]:
    rows = db.q("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["data"], r["delivered"] = json.loads(r["data"] or "{}"), json.loads(r["delivered"] or "{}")
    return rows
