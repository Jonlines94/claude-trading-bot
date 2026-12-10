"""Simulated broker: a local, clearly-labelled stand-in for a brokerage account, used when no paper
account is configured and in tests. It keeps its own account (persisted), fills orders only against
prices it is given (`mark` / `process`), models slippage and commission, and can be told to
part-fill, reject or go offline so the order manager's failure handling can be tested."""
from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timezone

from ..core import db
from .base import Account, Broker, BrokerError, BrokerOrder, BrokerUnavailable, Fill, OrderIntent, Position

KEY = "sim_broker_state"


def _now():
    return datetime.now(timezone.utc).isoformat()


class SimBroker(Broker):
    name = "simulated"
    mode = "simulated"

    def __init__(self, cash: float = 100_000.0, slippage_bps: float = 5.0, commission_per_share: float = 0.0,
                 persist: bool = True):
        self.lock = threading.RLock()
        self.persist = persist
        st = db.kv_get(KEY) if persist else None
        self.s = st or {"cash": cash, "positions": {}, "orders": {}, "fills": [], "start_cash": cash, "prices": {}}
        self.slip = slippage_bps / 1e4
        self.comm = commission_per_share
        self.offline = False          # test hook: simulate an outage
        self.partial_ratio = 1.0      # test hook: fraction of remaining qty filled per process step
        self.reject_next = None       # test hook: reason to reject the next order

    def describe(self):
        return {"broker": "Simulated (local)", "mode": "simulated", "endpoint": "in-process", "configured": True,
                "note": "No real broker. Fills are modelled from market prices with slippage."}

    def _save(self):
        if self.persist:
            db.kv_set(KEY, self.s)

    def _chk(self):
        if self.offline:
            raise BrokerUnavailable("simulated broker offline")

    # ---------------------------------------------------------------- reads
    def account(self):
        self._chk()
        with self.lock:
            mv = sum(p["qty"] * self.s["prices"].get(sym, p["avg"]) for sym, p in self.s["positions"].items())
            eq = self.s["cash"] + mv
            reserved = sum(o["qty"] * (o.get("limit_price") or self.s["prices"].get(o["symbol"], 0))
                           for o in self.s["orders"].values() if o["status"] in ("accepted", "partially_filled") and o["side"] == "buy")
            return Account("SIM-1", equity=eq, cash=self.s["cash"], buying_power=max(0.0, self.s["cash"] - reserved),
                           last_equity=self.s.get("last_equity", eq))

    def positions(self):
        self._chk()
        with self.lock:
            return [Position(sym, p["qty"], p["avg"], self.s["prices"].get(sym)) for sym, p in self.s["positions"].items() if p["qty"]]

    def _bo(self, o) -> BrokerOrder:
        return BrokerOrder(o["id"], o["cid"], o["symbol"], o["side"], o["qty"], o["type"], o["status"], o["filled"],
                           o.get("avg"), o.get("limit_price"), o.get("stop_price"), o["ts"], o.get("upd"), raw=dict(o))

    def open_orders(self):
        self._chk()
        return [self._bo(o) for o in self.s["orders"].values() if o["status"] in ("accepted", "partially_filled")]

    def orders(self, status="all", limit=200):
        self._chk()
        return [self._bo(o) for o in list(self.s["orders"].values())[-limit:]]

    def get_by_client_id(self, cid):
        self._chk()
        o = next((o for o in self.s["orders"].values() if o["cid"] == cid), None)
        return self._bo(o) if o else None

    def fills(self, since_iso=None):
        self._chk()
        return [Fill(**f) for f in self.s["fills"] if not since_iso or f["ts"] > since_iso]

    def clock(self):
        from ..market import calendar as cal
        s = cal.session()
        return {"is_open": s["state"] == "regular", "next_open": s["next_open"], "next_close": s["next_close"]}

    def asset(self, symbol):
        return {"symbol": symbol, "tradable": True, "exchange": "SIM", "status": "active"}

    # ---------------------------------------------------------------- writes
    def submit(self, it: OrderIntent):
        self._chk()
        with self.lock:
            if any(o["cid"] == it.client_order_id for o in self.s["orders"].values()):
                raise BrokerError("client_order_id must be unique")
            if self.reject_next:
                r, self.reject_next = self.reject_next, None
                raise BrokerError(r)
            o = {"id": str(uuid.uuid4()), "cid": it.client_order_id, "symbol": it.symbol, "side": it.side,
                 "qty": float(it.qty), "type": it.type, "tif": it.tif, "limit_price": it.limit_price,
                 "stop_price": it.stop_price, "stop_loss": it.stop_loss, "take_profit": it.take_profit,
                 "status": "accepted", "filled": 0.0, "avg": None, "ts": _now(), "upd": _now()}
            if it.side == "sell":
                held = self.s["positions"].get(it.symbol, {}).get("qty", 0)
                pending = sum(x["qty"] - x["filled"] for x in self.s["orders"].values()
                              if x["symbol"] == it.symbol and x["side"] == "sell" and x["status"] in ("accepted", "partially_filled"))
                if it.qty > held - pending + 1e-9:
                    raise BrokerError("insufficient qty: short selling is not enabled in the simulator")
            self.s["orders"][o["id"]] = o
            self._save()
            return self._bo(o)

    def cancel(self, broker_order_id):
        self._chk()
        with self.lock:
            o = self.s["orders"].get(broker_order_id)
            if not o:
                raise BrokerError("order not found")
            if o["status"] not in ("accepted", "partially_filled"):
                raise BrokerError(f"order is {o['status']}")
            o["status"], o["upd"] = "cancelled", _now()
            self._save()

    def mark(self, prices: dict[str, float]):
        with self.lock:
            self.s["prices"].update({k: float(v) for k, v in prices.items()})
            self._save()

    def process(self, bars: dict[str, dict]):
        """Advance the simulation with new prices: {sym: {open, high, low, close}} or {sym: {price}}."""
        with self.lock:
            for sym, b in bars.items():
                px = b.get("price") or b.get("close")
                self.s["prices"][sym] = float(px)
            for o in list(self.s["orders"].values()):
                if o["status"] not in ("accepted", "partially_filled") or o["symbol"] not in bars:
                    continue
                b = bars[o["symbol"]]
                hi, lo = b.get("high", b.get("price")), b.get("low", b.get("price"))
                op = b.get("open", b.get("price"))
                fill_px = None
                if o["type"] == "market":
                    fill_px = op * (1 + self.slip if o["side"] == "buy" else 1 - self.slip)
                elif o["type"] == "limit":
                    lp = o["limit_price"]
                    if o["side"] == "buy" and lo <= lp:
                        fill_px = min(op, lp)
                    elif o["side"] == "sell" and hi >= lp:
                        fill_px = max(op, lp)
                elif o["type"] == "stop":
                    sp = o["stop_price"]
                    if o["side"] == "sell" and lo <= sp:
                        fill_px = min(op, sp) * (1 - self.slip)
                    elif o["side"] == "buy" and hi >= sp:
                        fill_px = max(op, sp) * (1 + self.slip)
                if fill_px is None:
                    continue
                rem = o["qty"] - o["filled"]
                q = rem if self.partial_ratio >= 1 else max(1.0, float(int(rem * self.partial_ratio)))
                self._fill(o, min(q, rem), round(fill_px, 4))
            self._save()

    def _fill(self, o, q, px):
        sign = 1 if o["side"] == "buy" else -1
        self.s["cash"] -= sign * q * px + self.comm * q
        p = self.s["positions"].setdefault(o["symbol"], {"qty": 0.0, "avg": 0.0})
        if sign > 0:
            p["avg"] = (p["avg"] * p["qty"] + q * px) / (p["qty"] + q)
        p["qty"] += sign * q
        if abs(p["qty"]) < 1e-9:
            self.s["positions"].pop(o["symbol"])
        o["avg"] = ((o["avg"] or 0) * o["filled"] + q * px) / (o["filled"] + q)
        o["filled"] += q
        o["status"] = "filled" if o["filled"] >= o["qty"] - 1e-9 else "partially_filled"
        o["upd"] = _now()
        self.s["fills"].append({"id": str(uuid.uuid4()), "client_order_id": o["cid"], "broker_order_id": o["id"],
                                "symbol": o["symbol"], "side": o["side"], "qty": q, "price": px, "ts": _now()})
        if o["status"] == "filled" and o["side"] == "buy" and o.get("stop_loss"):
            # protective leg, like a broker OTO/bracket stop
            sid = str(uuid.uuid4())
            self.s["orders"][sid] = {"id": sid, "cid": o["cid"][:40] + "-sl", "symbol": o["symbol"], "side": "sell",
                                     "qty": o["qty"], "type": "stop", "tif": "gtc", "limit_price": None,
                                     "stop_price": o["stop_loss"], "status": "accepted", "filled": 0.0, "avg": None,
                                     "ts": _now(), "upd": _now()}
