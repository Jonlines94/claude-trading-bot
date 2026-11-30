"""Trading 212 Public API client (Invest / Stocks ISA) + a local simulator with the same behaviour.

API facts this is built around (docs.trading212.com, v0 beta):
  * Base URLs: demo (practice) https://demo.trading212.com/api/v0, live https://live.trading212.com/api/v0
  * Auth: HTTP Basic, API key = username, API secret = password
  * Quantity sign = direction (negative = sell). Stop orders trigger a market order at stopPrice (LTP).
  * Order POSTs are NOT idempotent → never blindly retried; we reconcile against open orders instead.
  * Rate limits per account: market 50/min, stop/limit 1 per 2s, positions 1/s, summary 1/5s,
    instruments 1/50s, order-by-id 1/s, history 20/min.
  * Orders execute in the account's main currency (GBP); US share prices are in USD.
"""
from __future__ import annotations
import base64
import json
import math
import os
import time
from pathlib import Path

import requests

from . import DATA_DIR, registry

URLS = {"demo": "https://demo.trading212.com/api/v0", "live": "https://live.trading212.com/api/v0"}
MIN_GAP = {  # seconds between calls to the same endpoint family
    "orders/market": 1.3, "orders/stop": 2.1, "orders/limit": 2.1, "orders/stop_limit": 2.1,
    "positions": 1.1, "account/summary": 5.1, "metadata/instruments": 51, "orders/id": 1.1,
    "orders": 5.1, "history/orders": 3.1, "cancel": 1.1,
}


class T212Error(RuntimeError):
    pass


class T212Client:
    def __init__(self, env: str = "demo", key: str | None = None, secret: str | None = None):
        if env not in URLS:
            raise ValueError("env must be 'demo' or 'live'")
        key = key or os.environ.get("T212_API_KEY", "")
        secret = secret or os.environ.get("T212_API_SECRET", "")
        if not key or not secret:
            raise T212Error("Set T212_API_KEY and T212_API_SECRET (create them in the Trading 212 app: "
                            "Settings → API; give the key account, positions, orders and instruments scopes)")
        self.base = URLS[env]
        self.env = env
        self.h = {"Authorization": "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode(),
                  "Content-Type": "application/json"}
        self._last: dict[str, float] = {}

    def _wait(self, fam):
        gap = MIN_GAP.get(fam, 1.1)
        dt = time.time() - self._last.get(fam, 0)
        if dt < gap:
            time.sleep(gap - dt)
        self._last[fam] = time.time()

    def _req(self, method, path, fam, body=None, params=None, retry_get=True):
        for attempt in range(4):
            self._wait(fam)
            r = requests.request(method, self.base + path, headers=self.h, json=body, params=params, timeout=30)
            if r.status_code == 429 and method == "GET" and retry_get:
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise T212Error(f"{method} {path} → {r.status_code}: {r.text[:300]}")
            return r.json() if r.text else {}
        raise T212Error(f"{method} {path}: rate limited")

    # --- reads
    def summary(self):
        return self._req("GET", "/equity/account/summary", "account/summary")

    def positions(self):
        return self._req("GET", "/equity/positions", "positions")

    def instruments(self):
        return self._req("GET", "/equity/metadata/instruments", "metadata/instruments")

    def open_orders(self):
        return self._req("GET", "/equity/orders", "orders")

    def order(self, oid):
        try:
            return self._req("GET", f"/equity/orders/{oid}", "orders/id")
        except T212Error as e:
            if "404" in str(e):
                return None          # no longer active → look it up in history
            raise

    def history_order(self, oid, pages=5):
        cursor = None
        for _ in range(pages):
            p = {"limit": 50}
            if cursor:
                p["cursor"] = cursor
            r = self._req("GET", "/equity/history/orders", "history/orders", params=p)
            for it in r.get("items", []):
                o = it.get("order", it)
                if str(o.get("id")) == str(oid):
                    return {**o, **{k: v for k, v in it.get("fill", {}).items()}} if "fill" in it else o
            nxt = r.get("nextPagePath")
            if not nxt or "cursor=" not in nxt:
                return None
            cursor = nxt.split("cursor=")[1].split("&")[0]
        return None

    # --- writes (never auto-retried)
    def market(self, ticker, qty):
        return self._req("POST", "/equity/orders/market", "orders/market", {"ticker": ticker, "quantity": qty})

    def stop(self, ticker, qty, stop_price, tif="GOOD_TILL_CANCEL"):
        return self._req("POST", "/equity/orders/stop", "orders/stop",
                         {"ticker": ticker, "quantity": qty, "stopPrice": stop_price, "timeValidity": tif})

    def cancel(self, oid):
        return self._req("DELETE", f"/equity/orders/{oid}", "cancel")


# ---------------------------------------------------------------- helpers
def account_value_gbp(summary: dict) -> tuple[float, float]:
    """(total account value, free cash) from /equity/account/summary — tolerant of field names."""
    def pick(d, *keys):
        for k in keys:
            cur = d
            for part in k.split("."):
                cur = cur.get(part) if isinstance(cur, dict) else None
            if isinstance(cur, (int, float)):
                return float(cur)
        return None
    total = pick(summary, "totalValue", "total", "accountValue", "value")
    cash = pick(summary, "cash.availableToTrade", "cash.free", "free", "availableToTrade", "cash")
    if total is None:
        inv = pick(summary, "investments.currentValue", "invested") or 0
        total = (cash or 0) + inv
    return float(total or 0), float(cash or 0)


def build_ticker_map(instruments: list) -> dict:
    """S&P symbol (e.g. 'AAPL', 'BRK-B') → Trading 212 ticker (e.g. 'AAPL_US_EQ')."""
    out = {}
    for ins in instruments:
        if ins.get("type") not in (None, "STOCK") or ins.get("currencyCode", "USD") != "USD":
            continue
        t = ins.get("ticker", "")
        short = (ins.get("shortName") or t.split("_")[0]).upper()
        if t.endswith("_US_EQ") or "_US_" in t:
            out.setdefault(short, t)
            out.setdefault(short.replace(".", "-"), t)
    return out


def ticker_map(client: T212Client, max_age_h=24) -> dict:
    path = DATA_DIR / f"t212_tickers_{client.env}.json"
    if path.exists() and time.time() - path.stat().st_mtime < max_age_h * 3600:
        return json.loads(path.read_text())
    m = build_ticker_map(client.instruments())
    path.write_text(json.dumps(m))
    return m


def fx_gbpusd(fallback=1.27) -> float:
    """GBP→USD rate (ECB reference via frankfurter.app); cached for the day."""
    st = registry.get_state("fx_gbpusd") or {}
    today = time.strftime("%Y-%m-%d")
    if st.get("date") == today:
        return st["rate"]
    try:
        r = requests.get("https://api.frankfurter.app/latest", params={"from": "GBP", "to": "USD"}, timeout=15)
        rate = float(r.json()["rates"]["USD"])
        registry.set_state("fx_gbpusd", {"date": today, "rate": rate})
        return rate
    except Exception:
        return st.get("rate", fallback)


def floor_qty(q, dp=4):
    f = 10 ** dp
    return math.floor(q * f) / f


# ---------------------------------------------------------------- simulator
class SimT212:
    """Behaves like Trading 212 for testing: market orders placed after the close fill at the
    next session's open; GTC sell stops fill when the day's low reaches the stop (at the open if
    it gaps through). Account in GBP, prices in USD, 0.15% FX fee each way."""

    env = "sim"

    def __init__(self, start_gbp=10000.0, fx=1.27, fee=0.0015, slip_bps=3.0, key="sim"):
        self.k = f"t212sim_{key}"
        self.fx, self.fee, self.slip = fx, fee, slip_bps / 1e4
        if not registry.get_state(self.k):
            registry.set_state(self.k, {"cash": start_gbp, "pos": {}, "orders": {}, "hist": {}, "next_id": 1})

    def _s(self):
        return registry.get_state(self.k)

    def _w(self, s):
        registry.set_state(self.k, s)

    def advance(self, bars: dict):
        """Process one trading day. bars: ticker → dict(open, high, low, close)."""
        s = self._s()
        for oid, o in list(s["orders"].items()):
            b = bars.get(o["ticker"])
            if b is None:
                continue
            px = None
            if o["type"] == "MARKET":
                px = b["open"]
            elif o["type"] == "STOP" and o["quantity"] < 0 and b["low"] <= o["stopPrice"]:
                px = min(b["open"], o["stopPrice"])
            if px is None:
                continue
            q = o["quantity"]
            if q > 0:
                fill = px * (1 + self.slip)
                cost = q * fill / self.fx * (1 + self.fee)
                if cost > s["cash"]:
                    q = floor_qty(s["cash"] / (fill / self.fx * (1 + self.fee)))
                    cost = q * fill / self.fx * (1 + self.fee)
                s["cash"] -= cost
                p = s["pos"].setdefault(o["ticker"], {"quantity": 0.0, "averagePrice": fill})
                p["quantity"] += q
            else:
                have = s["pos"].get(o["ticker"], {}).get("quantity", 0)
                q = -min(-q, have)
                fill = px * (1 - self.slip)
                s["cash"] += -q * fill / self.fx * (1 - self.fee)
                if o["ticker"] in s["pos"]:
                    s["pos"][o["ticker"]]["quantity"] += q
                    if s["pos"][o["ticker"]]["quantity"] <= 1e-9:
                        s["pos"].pop(o["ticker"])
            s["hist"][oid] = {**o, "status": "FILLED", "filledQuantity": abs(q), "fillPrice": fill}
            s["orders"].pop(oid)
        for t, p in s["pos"].items():
            if t in bars:
                p["currentPrice"] = bars[t]["close"]
        self._w(s)

    # same surface as T212Client
    def summary(self):
        s = self._s()
        inv = sum(p["quantity"] * p.get("currentPrice", p["averagePrice"]) for p in s["pos"].values()) / self.fx
        return {"totalValue": s["cash"] + inv, "cash": {"availableToTrade": s["cash"]}}

    def positions(self):
        return [{"ticker": t, **p} for t, p in self._s()["pos"].items()]

    def open_orders(self):
        return list(self._s()["orders"].values())

    def order(self, oid):
        return self._s()["orders"].get(str(oid))

    def history_order(self, oid, pages=5):
        return self._s()["hist"].get(str(oid))

    def _place(self, typ, ticker, qty, stop=None):
        s = self._s()
        oid = str(s["next_id"]); s["next_id"] += 1
        o = {"id": oid, "type": typ, "ticker": ticker, "quantity": qty, "status": "NEW"}
        if stop is not None:
            o["stopPrice"] = stop
        s["orders"][oid] = o
        self._w(s)
        return o

    def market(self, ticker, qty):
        return self._place("MARKET", ticker, qty)

    def stop(self, ticker, qty, stop_price, tif="GOOD_TILL_CANCEL"):
        return self._place("STOP", ticker, qty, stop_price)

    def cancel(self, oid):
        s = self._s()
        o = s["orders"].pop(str(oid), None)
        if o:
            s["hist"][str(oid)] = {**o, "status": "CANCELLED"}
        self._w(s)
        return {}
