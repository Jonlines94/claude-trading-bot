"""Live execution — APPROVED ONLY.  Broker router · order manager · risk limits · live monitor.

Modes
  paper    simulated fills on real Binance prices, no account needed       (default)
  testnet  real orders on Binance Spot Testnet (fake money, real API)       (keys from testnet.binance.vision)
  live     real money. Needs ALL of: version status 'deployed_live', an APPROVED validation
           report, exchange.testnet=false, and env LIVE_TRADING=I_UNDERSTAND_THE_RISK

Protection: on Binance every entry is followed immediately by a server-side OCO
(take-profit + stop-loss) so the position is protected even if this machine dies.
"""
from __future__ import annotations
import hashlib
import hmac
import math
import os
import time
from pathlib import Path
from urllib.parse import urlencode

import pandas as pd
import requests

from . import data, registry
from .strategy import generate

LIVE_ENV = "I_UNDERSTAND_THE_RISK"


# ================================================================ alerts
def alert(msg: str, level="info"):
    registry.event(level, "live", msg)
    hook = os.environ.get("ALERT_WEBHOOK")     # e.g. ntfy topic URL or your n8n webhook
    if hook:
        try:
            requests.post(hook, json={"level": level, "message": msg, "source": "loop-engine"}, timeout=5)
        except requests.RequestException:
            pass


# ================================================================ brokers
class PaperBroker:
    name = "paper"

    def __init__(self, cfg, sleeve: str = "main", weight: float = 1.0):
        self.cfg = cfg
        self.acct_key = f"paper_account_{sleeve}"
        st = registry.get_state(self.acct_key)
        if not st:
            st = {"usdt": float(cfg["backtest"]["start_equity"]) * weight, "base": 0.0}
            registry.set_state(self.acct_key, st)
        self.slip = cfg["costs"]["slippage_bps"] / 10_000
        self.fee = cfg["costs"]["fee_rate"]

    def _acct(self):
        return registry.get_state(self.acct_key)

    def equity(self, price):
        a = self._acct()
        return a["usdt"] + a["base"] * price

    def market_buy(self, qty, price):
        a = self._acct()
        px = price * (1 + self.slip)
        cost = qty * px * (1 + self.fee)
        if cost > a["usdt"]:
            qty = a["usdt"] / (px * (1 + self.fee))
            cost = a["usdt"]
        a["usdt"] -= cost
        a["base"] += qty
        registry.set_state(self.acct_key, a)
        return {"qty": qty, "price": px, "fee": qty * px * self.fee}

    def market_sell(self, qty, price):
        a = self._acct()
        qty = min(qty, a["base"])
        px = price * (1 - self.slip)
        a["usdt"] += qty * px * (1 - self.fee)
        a["base"] -= qty
        registry.set_state(self.acct_key, a)
        return {"qty": qty, "price": px, "fee": qty * px * self.fee}

    def protect(self, qty, stop, target):      # paper: stops are checked on each bar
        return None

    def check_protection(self, pos, bar):
        """Simulate the OCO on the latest closed bar. Stop first if both touched."""
        if bar.low <= pos["stop"]:
            return min(bar.open, pos["stop"]), "stop" if pos["stop"] < pos["entry"] else "trail"
        if bar.high >= pos["target"]:
            return max(bar.open, pos["target"]), "target"
        return None

    def cancel_protection(self, pos):
        pass


class BinanceBroker:
    """Minimal signed REST client for Binance Spot (mainnet or testnet)."""
    name = "binance"

    def __init__(self, cfg):
        self.cfg = cfg
        ex = cfg["exchange"]
        self.base = ex["testnet_url"] if ex["testnet"] else ex["base_url"]
        self.key = os.environ.get("BINANCE_API_KEY", "")
        self.secret = os.environ.get("BINANCE_API_SECRET", "").encode()
        if not self.key or not self.secret:
            raise RuntimeError("Set BINANCE_API_KEY and BINANCE_API_SECRET (trade permission only — "
                               "NEVER enable withdrawals on the key)")
        self.symbol = cfg["market"]["symbol"]
        self._filters()

    # --- plumbing
    def _req(self, method, path, signed=False, **params):
        headers = {"X-MBX-APIKEY": self.key}
        if signed:
            params["timestamp"] = int(time.time() * 1000)
            params["recvWindow"] = 5000
            q = urlencode(params)
            params["signature"] = hmac.new(self.secret, q.encode(), hashlib.sha256).hexdigest()
        r = requests.request(method, self.base + path, params=params, headers=headers, timeout=15)
        if r.status_code >= 400:
            raise RuntimeError(f"Binance {r.status_code}: {r.text}")
        return r.json()

    def _filters(self):
        info = self._req("GET", "/api/v3/exchangeInfo", symbol=self.symbol)["symbols"][0]
        f = {x["filterType"]: x for x in info["filters"]}
        self.step = float(f["LOT_SIZE"]["stepSize"])
        self.tick = float(f["PRICE_FILTER"]["tickSize"])
        self.min_notional = float((f.get("NOTIONAL") or f.get("MIN_NOTIONAL") or {}).get("minNotional", 5))
        self.base_asset, self.quote_asset = info["baseAsset"], info["quoteAsset"]

    def _q(self, qty):
        return f"{math.floor(qty / self.step) * self.step:.8f}".rstrip("0").rstrip(".")

    def _p(self, px):
        return f"{round(px / self.tick) * self.tick:.8f}".rstrip("0").rstrip(".")

    # --- account
    def balances(self):
        acct = self._req("GET", "/api/v3/account", signed=True)
        return {b["asset"]: float(b["free"]) + float(b["locked"]) for b in acct["balances"]}

    def equity(self, price):
        b = self.balances()
        return b.get(self.quote_asset, 0) + b.get(self.base_asset, 0) * price

    # --- orders
    def market_buy(self, qty, price):
        if qty * price < self.min_notional:
            raise RuntimeError(f"order {qty*price:.2f} below min notional {self.min_notional}")
        o = self._req("POST", "/api/v3/order", signed=True, symbol=self.symbol, side="BUY",
                      type="MARKET", quantity=self._q(qty), newOrderRespType="FULL")
        return self._fill(o)

    def market_sell(self, qty, price):
        free = self.balances().get(self.base_asset, 0)
        o = self._req("POST", "/api/v3/order", signed=True, symbol=self.symbol, side="SELL",
                      type="MARKET", quantity=self._q(min(qty, free)), newOrderRespType="FULL")
        return self._fill(o)

    @staticmethod
    def _fill(o):
        qty = float(o["executedQty"])
        quote = float(o["cummulativeQuoteQty"])
        fee = sum(float(f["commission"]) * (float(f["price"]) if f["commissionAsset"] not in ("USDT", "BNB") else 1)
                  for f in o.get("fills", []))
        return {"qty": qty, "price": quote / qty if qty else 0, "fee": fee, "order_id": o["orderId"]}

    def protect(self, qty, stop, target):
        """Server-side OCO: take-profit LIMIT_MAKER above, STOP_LOSS_LIMIT below."""
        r = self._req("POST", "/api/v3/orderList/oco", signed=True, symbol=self.symbol, side="SELL",
                      quantity=self._q(qty),
                      aboveType="LIMIT_MAKER", abovePrice=self._p(target),
                      belowType="STOP_LOSS_LIMIT", belowStopPrice=self._p(stop),
                      belowPrice=self._p(stop * 0.995), belowTimeInForce="GTC")
        return r["orderListId"]

    def check_protection(self, pos, bar):
        if pos.get("oco_id") is None:
            return PaperBroker.check_protection(self, pos, bar)   # fallback: manage client-side
        r = self._req("GET", "/api/v3/orderList", signed=True, orderListId=pos["oco_id"])
        if r["listOrderStatus"] != "ALL_DONE":
            return None
        for o in r["orders"]:
            od = self._req("GET", "/api/v3/order", signed=True, symbol=self.symbol, orderId=o["orderId"])
            if od["status"] == "FILLED":
                px = float(od["cummulativeQuoteQty"]) / float(od["executedQty"])
                return px, "target" if od["type"] == "LIMIT_MAKER" else "stop"
        return None

    def cancel_protection(self, pos):
        if pos.get("oco_id") is not None:
            try:
                self._req("DELETE", "/api/v3/orderList", signed=True, symbol=self.symbol,
                          orderListId=pos["oco_id"])
            except RuntimeError as e:
                alert(f"cancel OCO failed: {e}", "warn")


# ================================================================ risk manager
class RiskManager:
    """Risk limits per sleeve (each strategy has its own daily-loss stop and loss streak),
    plus the account-wide kill switch. Days are measured in market (bar) time."""

    def __init__(self, cfg, sleeve: str = "main", report: dict | None = None):
        self.R = cfg["risk"]
        self.sleeve = sleeve
        # pause only on an ABNORMAL losing streak: 1.5× the worst streak seen in validation
        hist = max([(report or {}).get(k, {}).get("longest_losing_streak", 0) for k in ("in_sample", "out_of_sample")] or [0])
        self.max_streak = max(self.R["max_consecutive_losses"], math.ceil(hist * 1.5))

    def can_trade(self, equity: float, bar_time=None) -> tuple[bool, str]:
        if Path(self.R["kill_switch_path"]).exists():
            return False, "kill switch file present"
        today = (pd.Timestamp(bar_time) if bar_time is not None else pd.Timestamp.now(tz="UTC")).strftime("%Y-%m-%d")
        key = f"risk_day_{self.sleeve}"
        day = registry.get_state(key) or {}
        if day.get("date") != today:
            day = {"date": today, "start_equity": equity}
            registry.set_state(key, day)
        dd = (day["start_equity"] - equity) / day["start_equity"] * 100
        if dd >= self.R["daily_loss_stop_pct"]:
            return False, f"daily loss stop hit ({dd:.2f}%)"
        streak = registry.get_state(f"loss_streak_{self.sleeve}", 0)
        if streak >= self.max_streak:
            return False, (f"{streak} consecutive losses (worse than anything in testing) — paused. "
                           "Reset with: python cli.py resume")
        return True, "ok"

    def size(self, equity, price, stop_dist, risk_per_trade):
        qty = equity * risk_per_trade / stop_dist
        return min(qty, equity * self.R["max_position_pct"] / price)

    def record_result(self, r_multiple):
        k = f"loss_streak_{self.sleeve}"
        streak = registry.get_state(k, 0)
        registry.set_state(k, streak + 1 if r_multiple <= 0 else 0)


# ================================================================ runner
def check_gate(cfg, version: dict, mode: str):
    rep = version.get("report") or {}
    if rep.get("status") != "APPROVED":
        raise RuntimeError(f"{version['id']} has no APPROVED validation report — gate closed.")
    if mode == "live":
        if version["status"] != "deployed_live":
            raise RuntimeError(f"{version['id']} is not promoted to live")
        if cfg["exchange"]["testnet"]:
            raise RuntimeError("mode=live but exchange.testnet=true — set testnet: false for real money.")
        if os.environ.get("LIVE_TRADING") != LIVE_ENV:
            raise RuntimeError(f"Real-money trading needs env LIVE_TRADING={LIVE_ENV}")
    if mode == "testnet" and not cfg["exchange"]["testnet"]:
        raise RuntimeError("mode=testnet but exchange.testnet=false")


class Runner:
    """Trades ONE strategy version inside its own sleeve (weight = share of the account)."""

    def __init__(self, cfg, mode="paper", version: dict | None = None, weight: float = 1.0, broker=None):
        self.cfg, self.mode, self.weight = cfg, mode, weight
        self.shared = broker is not None      # one account shared by all sleeves (profits pooled)
        if version is None:
            want = "deployed_live" if mode == "live" else "deployed_paper"
            cands = [v for v in registry.deployed() if v["status"] == want]
            if not cands:
                raise RuntimeError(f"No version with status '{want}'. Promote one first: "
                                   f"python cli.py promote <version> --to {'live' if want == 'deployed_live' else 'paper'}")
            version = cands[0]
        self.version = version
        check_gate(cfg, version, mode)
        if broker is None:
            broker = PaperBroker(cfg, version["id"], weight) if mode == "paper" else BinanceBroker(cfg)
        self.broker = broker
        self.risk = RiskManager(cfg, version["id"], version.get("report"))
        self.spec = self.version["spec"]
        self.key = f"position_{mode}_{version['id']}"

    def sleeve_equity(self, price):
        """Size from TOTAL account equity × this sleeve's weight, so every profit (from any
        strategy) is reinvested into all future trades. Standalone paper sleeve = its own account."""
        eq = self.broker.equity(price)
        return eq * self.weight if (self.shared or not isinstance(self.broker, PaperBroker)) else eq

    def step(self, bars: pd.DataFrame | None = None):
        """Process the latest CLOSED bar. Call once per bar."""
        bars = bars if bars is not None else data.recent(self.cfg, 1000)
        sig = generate(bars, self.spec)
        last = sig.iloc[-1]
        price = float(last.close)
        pos = registry.get_state(self.key)
        registry.set_state(f"heartbeat_{self.mode}", {"time": registry.now(), "bar": str(sig.index[-1]),
                                                       "price": price, "version": self.version["id"]})
        registry.set_state(f"sleeve_{self.mode}_{self.version['id']}",
                           {"weight": self.weight, "equity": round(self.sleeve_equity(price), 2), "price": price})
        # ---- manage open position
        if pos:
            pos["bars"] += 1
            pos["hi"], pos["lo"] = max(pos["hi"], float(last.high)), min(pos["lo"], float(last.low))
            hit = self.broker.check_protection(pos, last)
            if hit:
                if self.mode != "paper" and pos.get("oco_id") is None:
                    f = self.broker.market_sell(pos["qty"], price)   # client-side stop fallback
                    self._close(pos, f["price"], hit[1], fee=f["fee"])
                else:
                    self._close(pos, hit[0], hit[1], filled_by_exchange=True)
                return
            if bool(last.get("exit_signal", False)):
                self.broker.cancel_protection(pos)
                f = self.broker.market_sell(pos["qty"], price)
                self._close(pos, f["price"], "signal", fee=f["fee"])
                return
            if pos["bars"] >= int(self.spec["params"]["max_hold_bars"]):
                self.broker.cancel_protection(pos)
                f = self.broker.market_sell(pos["qty"], price)
                self._close(pos, f["price"], "time", fee=f["fee"])
                return
            tr = float(self.spec["params"].get("trail_r") or 0)
            if tr and pos["hi"] - pos["entry"] >= tr * pos["stop_dist"]:
                new_stop = pos["hi"] - pos["stop_dist"]
                if new_stop > pos["stop"] + 0.1 * pos["stop_dist"]:
                    self.broker.cancel_protection(pos)
                    pos["stop"] = new_stop
                    pos["oco_id"] = self._safe_protect(pos)
                    alert(f"trail stop → {new_stop:.2f}")
            registry.set_state(self.key, pos)
            return
        # ---- new entry?
        if int(last.signal) != 1:
            return
        equity = self.sleeve_equity(price)
        ok, why = self.risk.can_trade(equity, sig.index[-1])
        if not ok:
            alert(f"signal ignored: {why}", "warn")
            return
        sd = float(last.stop_dist)
        qty = self.risk.size(equity, price, sd, self.cfg["backtest"]["risk_per_trade"])
        f = self.broker.market_buy(qty, price)
        pos = {"entry": f["price"], "qty": f["qty"], "stop_dist": sd, "stop": f["price"] - sd,
               "target": f["price"] + float(self.spec["params"]["target_r"]) * sd,
               "entry_time": registry.now(), "bars": 0, "hi": f["price"], "lo": f["price"],
               "fee": f["fee"], "reason": str(last.reason), "regime": str(last.regime),
               "session": str(last.session)}
        pos["oco_id"] = self._safe_protect(pos)
        registry.set_state(self.key, pos)
        alert(f"[{self.mode}] BUY {f['qty']:.6f} {self.cfg['market']['symbol']} @ {f['price']:.2f} "
              f"stop {pos['stop']:.2f} target {pos['target']:.2f} ({self.version['id']})")

    def _safe_protect(self, pos):
        try:
            return self.broker.protect(pos["qty"], pos["stop"], pos["target"])
        except Exception as e:
            alert(f"OCO protection FAILED ({e}) — managing stop client-side", "error")
            return None

    def _close(self, pos, px, why, fee=0.0, filled_by_exchange=False):
        if filled_by_exchange and self.mode == "paper":
            f = self.broker.market_sell(pos["qty"], px / (1 - self.broker.slip))
            px, fee = f["price"], f["fee"]
        pnl = (px - pos["entry"]) * pos["qty"] - pos["fee"] - fee
        r = pnl / (pos["qty"] * pos["stop_dist"])
        rec = {"symbol": self.cfg["market"]["symbol"], "strategy": self.version["id"],
               "entry_time": pos["entry_time"], "exit_time": registry.now(),
               "session": pos["session"], "regime": pos["regime"], "entry_reason": pos["reason"],
               "entry": pos["entry"], "exit": px, "qty": pos["qty"], "exit_reason": why,
               "bars_held": pos["bars"], "pnl": round(pnl, 4), "r": round(r, 3),
               "mae_r": round((pos["lo"] - pos["entry"]) / pos["stop_dist"], 3),
               "mfe_r": round((pos["hi"] - pos["entry"]) / pos["stop_dist"], 3)}
        registry.log_trade(self.version["id"], self.mode, rec)
        registry.set_state(self.key, None)
        self.risk.record_result(r)
        alert(f"[{self.mode}] EXIT {why} @ {px:.2f}  {r:+.2f}R  pnl {pnl:+.2f}")

    def loop(self):
        from .data import INTERVAL_MS
        ms = INTERVAL_MS[self.cfg["market"]["interval"]]
        alert(f"engine running · {self.version['id']} · {self.mode.upper()} mode")
        while True:
            now = time.time() * 1000
            nxt = (now // ms + 1) * ms + 3000          # 3 s after each bar closes
            time.sleep(max(1, (nxt - now) / 1000))
            try:
                self.step()
            except Exception as e:
                alert(f"step error: {e}", "error")


class Portfolio:
    """Runs every deployed version for a mode, each in its own sleeve.
    Weights come from `python cli.py portfolio …` (state allocations_<mode>), else equal."""

    def __init__(self, cfg, mode="paper"):
        self.cfg, self.mode = cfg, mode
        want = "deployed_live" if mode == "live" else "deployed_paper"
        vers = [v for v in registry.deployed() if v["status"] == want]
        if not vers:
            raise RuntimeError(f"Nothing deployed for {mode}. Use: python cli.py portfolio <v1> <v2> … --mode {mode}")
        alloc = registry.get_state(f"allocations_{mode}") or {}
        alloc = {v["id"]: alloc.get(v["id"], 1 / len(vers)) for v in vers}
        tot = sum(alloc.values())
        shared = PaperBroker(cfg, "portfolio") if mode == "paper" else BinanceBroker(cfg)
        self.runners = [Runner(cfg, mode, v, alloc[v["id"]] / tot, broker=shared) for v in vers]

    def step(self, bars=None):
        bars = bars if bars is not None else data.recent(self.cfg, 1000)
        for r in self.runners:
            try:
                r.step(bars)
            except Exception as e:
                alert(f"{r.version['id']} step error: {e}", "error")

    def loop(self):
        from .data import INTERVAL_MS
        ms = INTERVAL_MS[self.cfg["market"]["interval"]]
        alert(f"portfolio running · {', '.join(f'{r.version['id']} {r.weight:.0%}' for r in self.runners)} · {self.mode.upper()}")
        while True:
            now = time.time() * 1000
            nxt = (now // ms + 1) * ms + 3000
            time.sleep(max(1, (nxt - now) / 1000))
            self.step()
