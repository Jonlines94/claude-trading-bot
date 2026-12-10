"""Alpaca Trading API v2 adapter (US equities), paper and live as separate accounts and key pairs.

* paper → https://paper-api.alpaca.markets with ALPACA_PAPER_KEY_ID / ALPACA_PAPER_SECRET_KEY
* live  → https://api.alpaca.markets       with ALPACA_LIVE_KEY_ID  / ALPACA_LIVE_SECRET_KEY
Keys are read from the environment only and never logged or returned.

Idempotency: every order carries our client_order_id. If a submit times out or the connection drops,
the adapter looks the order up by that id before reporting; Alpaca rejects a reused client_order_id,
so a retry can never create a second order.
"""
from __future__ import annotations

import os
import time

import requests

from .base import (Account, Broker, BrokerError, BrokerOrder, BrokerUnavailable, Fill, OrderIntent, Position)

URLS = {"paper": "https://paper-api.alpaca.markets", "live": "https://api.alpaca.markets"}
STATUS = {"new": "accepted", "accepted": "accepted", "pending_new": "submitted", "accepted_for_bidding": "accepted",
          "partially_filled": "partially_filled", "filled": "filled", "done_for_day": "accepted",
          "canceled": "cancelled", "expired": "expired", "replaced": "cancelled", "pending_cancel": "pending_cancel",
          "pending_replace": "accepted", "stopped": "accepted", "rejected": "rejected", "suspended": "accepted",
          "calculated": "accepted", "held": "accepted"}


def _f(v):
    return float(v) if v not in (None, "") else None


class AlpacaBroker(Broker):
    name = "alpaca"

    def __init__(self, mode: str = "paper", key: str | None = None, secret: str | None = None, session=None,
                 timeout: float = 15.0):
        if mode not in URLS:
            raise ValueError("mode must be paper or live")
        self.mode = mode
        pre = "ALPACA_LIVE" if mode == "live" else "ALPACA_PAPER"
        self.key = key or os.environ.get(f"{pre}_KEY_ID")
        self.secret = secret or os.environ.get(f"{pre}_SECRET_KEY")
        self.base = os.environ.get(f"{pre}_BASE_URL") or URLS[mode]
        if mode == "live" and "paper" in self.base:
            raise ValueError("live broker pointed at a paper URL")
        if mode == "paper" and "paper" not in self.base:
            raise ValueError("paper broker pointed at a live URL")
        self.http = session or requests.Session()
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.key and self.secret)

    def describe(self):
        return {"broker": "Alpaca", "mode": self.mode, "endpoint": self.base, "configured": self.configured}

    def _req(self, method, path, **kw):
        if not self.configured:
            raise BrokerError(f"Alpaca {self.mode} credentials not configured")
        try:
            r = self.http.request(method, self.base + path, timeout=self.timeout,
                                  headers={"APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret}, **kw)
        except (requests.Timeout, requests.ConnectionError) as e:
            raise BrokerUnavailable(f"{type(e).__name__} calling {path}")
        if r.status_code >= 500 or r.status_code == 429:
            raise BrokerUnavailable(f"HTTP {r.status_code} from {path}")
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
            except Exception:
                msg = r.text
            raise BrokerError(f"HTTP {r.status_code}: {str(msg)[:300]}")
        return r.json() if r.content else {}

    # ---------------------------------------------------------------- reads
    def account(self) -> Account:
        a = self._req("GET", "/v2/account")
        return Account(account_id=a["id"], equity=float(a["equity"]), cash=float(a["cash"]),
                       buying_power=float(a["buying_power"]), currency=a.get("currency", "USD"),
                       status=a.get("status", ""), trading_blocked=bool(a.get("trading_blocked") or a.get("account_blocked")),
                       pattern_day_trader=bool(a.get("pattern_day_trader")), last_equity=_f(a.get("last_equity")))

    def positions(self):
        return [Position(p["symbol"], float(p["qty"]), float(p["avg_entry_price"]), _f(p.get("current_price")),
                         _f(p.get("unrealized_pl"))) for p in (self._req("GET", "/v2/positions") or [])]

    def _order(self, o) -> BrokerOrder:
        return BrokerOrder(broker_order_id=o["id"], client_order_id=o.get("client_order_id"), symbol=o["symbol"],
                           side=o["side"], qty=float(o.get("qty") or 0), type=o.get("type") or o.get("order_type"),
                           status=STATUS.get(o["status"], o["status"]), filled_qty=float(o.get("filled_qty") or 0),
                           filled_avg_price=_f(o.get("filled_avg_price")), limit_price=_f(o.get("limit_price")),
                           stop_price=_f(o.get("stop_price")), submitted_at=o.get("submitted_at"),
                           updated_at=o.get("updated_at"), legs=[self._order(x) for x in (o.get("legs") or [])], raw=o)

    def open_orders(self):
        return [self._order(o) for o in (self._req("GET", "/v2/orders", params={"status": "open", "nested": "true", "limit": 500}) or [])]

    def orders(self, status="all", limit=200):
        return [self._order(o) for o in (self._req("GET", "/v2/orders", params={"status": status, "nested": "true", "limit": limit}) or [])]

    def get_by_client_id(self, cid):
        o = self._req("GET", "/v2/orders:by_client_order_id", params={"client_order_id": cid})
        return self._order(o) if o else None

    def fills(self, since_iso=None, page_size: int = 100, max_pages: int = 5000):
        """Every fill since `since_iso`, oldest first, across all pages. Alpaca pages activities with
        page_token = id of the last item of the previous page. A page that fails after retries raises
        BrokerUnavailable — results are never silently truncated."""
        params = {"direction": "asc", "page_size": page_size}
        if since_iso:
            params["after"] = since_iso
        out, seen = [], set()
        for _ in range(max_pages):
            page = None
            for attempt in range(3):
                try:
                    page = self._req("GET", "/v2/account/activities/FILL", params=dict(params)) or []
                    break
                except BrokerUnavailable:
                    if attempt == 2:
                        raise
                    time.sleep(1.0 * (attempt + 1))
            for a in page:
                if a["id"] in seen:
                    continue
                seen.add(a["id"])
                out.append(Fill(id=a["id"], client_order_id=None, broker_order_id=a["order_id"], symbol=a["symbol"],
                                side=a["side"], qty=float(a["qty"]), price=float(a["price"]), ts=a["transaction_time"]))
            if len(page) < page_size:
                return out
            params["page_token"] = page[-1]["id"]
        raise BrokerUnavailable(f"fill history exceeded {max_pages} pages; refusing to truncate")

    def clock(self):
        return self._req("GET", "/v2/clock")

    def calendar(self, start, end):
        return self._req("GET", "/v2/calendar", params={"start": start, "end": end})

    def asset(self, symbol):
        return self._req("GET", f"/v2/assets/{symbol}")

    # ---------------------------------------------------------------- writes
    def submit(self, it: OrderIntent) -> BrokerOrder:
        body = {"symbol": it.symbol, "qty": str(it.qty), "side": it.side, "type": it.type, "time_in_force": it.tif,
                "client_order_id": it.client_order_id}
        if it.limit_price:
            body["limit_price"] = f"{it.limit_price:.2f}"
        if it.stop_price:
            body["stop_price"] = f"{it.stop_price:.2f}"
        if it.stop_loss and it.take_profit:
            body["order_class"] = "bracket"
            body["stop_loss"] = {"stop_price": f"{it.stop_loss:.2f}"}
            body["take_profit"] = {"limit_price": f"{it.take_profit:.2f}"}
        elif it.stop_loss:
            body["order_class"] = "oto"
            body["stop_loss"] = {"stop_price": f"{it.stop_loss:.2f}"}
        try:
            return self._order(self._req("POST", "/v2/orders", json=body))
        except BrokerUnavailable:
            # outcome unknown: find out whether the order exists before saying anything
            for wait in (0.5, 1.5, 3.0):
                time.sleep(wait)
                try:
                    o = self.get_by_client_id(it.client_order_id)
                    if o:
                        return o
                    else:
                        break                  # broker answered "not found": it was not placed
                except BrokerUnavailable:
                    continue
            else:
                raise BrokerUnavailable(f"submit outcome unknown for {it.client_order_id}")
            raise BrokerUnavailable(f"submit failed before reaching the broker for {it.client_order_id}")
        except BrokerError as e:
            if "client_order_id" in str(e) and "unique" in str(e):
                o = self.get_by_client_id(it.client_order_id)
                if o:
                    return o
            raise

    def cancel(self, broker_order_id):
        self._req("DELETE", f"/v2/orders/{broker_order_id}")
