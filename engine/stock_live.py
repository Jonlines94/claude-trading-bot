"""Trading 212 stock runner — the live twin of the stock backtest (engine/multi.py with stocks config).

Runs once per trading day, after the US close data is in (e.g. 07:00 UK). Each run:
  1. Reconcile  — check queued buys/sells and GTC stops against Trading 212 (what filled overnight?)
  2. Protect    — every newly filled buy gets a GOOD_TILL_CANCEL sell-stop on Trading 212 itself
  3. Exits      — trend-exit signals → cancel the stop, queue a market sell for the next open
  4. Entries    — while SPY is above its 200-day average, fill free slots with the strongest new
                  signals (current S&P 500 members only), sized from TOTAL account value (compounding)
  5. Guardians  — account circuit breaker + daily status message

Order safety: Trading 212's order endpoints are not idempotent, so a failed POST is never retried
blindly — the runner checks open orders/positions for that ticker first.
"""
from __future__ import annotations
import math
from pathlib import Path

import numpy as np
import pandas as pd

from . import registry
from .execution import alert, check_gate
from .multi import _slippage_bps
from .strategy import generate
from .firm import Firm, Idea
from .t212 import T212Client, SimT212, T212Error, account_value_gbp, ticker_map, fx_gbpusd, floor_qty

STATE = "stocks_{mode}"


class StockRunner:
    def __init__(self, cfg: dict, mode: str = "demo", client=None):
        """mode: sim (local simulator) · demo (Trading 212 practice account) · live (real money)."""
        self.cfg, self.mode = cfg, mode
        S = cfg["stocks"]
        vid = S.get("strategy", "ema_stocks_v1")
        v = registry.get_version(vid)
        if not v:
            raise RuntimeError(f"strategy {vid} not in registry")
        appr = registry.get_state("stocks_approved") or {}
        if not appr.get("approved"):
            raise RuntimeError("Stock settings have no APPROVED validation — run: python cli.py stocks-validate")
        if mode == "live":
            import os
            if os.environ.get("LIVE_TRADING") != "I_UNDERSTAND_THE_RISK":
                raise RuntimeError("Real-money trading needs LIVE_TRADING=I_UNDERSTAND_THE_RISK")
        self.vid, self.spec = vid, v["spec"]
        self.M = {**cfg["multi"], **S.get("multi", {})}
        self.risk = S.get("risk_per_trade", 0.01)
        self.client = client or (SimT212() if mode == "sim" else T212Client("live" if mode == "live" else "demo"))
        self.key = STATE.format(mode=mode)
        self.firm = Firm(cfg)
        self.fx_fixed = None

    # -------------------------------------------------------------- state
    def _st(self):
        return registry.get_state(self.key) or {"pos": {}, "pending_buy": {}, "pending_sell": {}, "peak": 0}

    def _save(self, st):
        registry.set_state(self.key, st)

    def _fx(self):
        return self.fx_fixed or (self.client.fx if isinstance(self.client, SimT212) else fx_gbpusd())

    def _tmap(self, symbols):
        if isinstance(self.client, SimT212):
            return {s: f"{s}_US_EQ" for s in symbols}
        return ticker_map(self.client)

    def _status(self, oid):
        o = self.client.order(oid)
        if o is not None:
            return o.get("status", "NEW"), o
        h = self.client.history_order(oid)
        return (h or {}).get("status", "UNKNOWN"), h or {}

    # -------------------------------------------------------------- daily step
    def step(self, uni: dict, members: set, asof=None):
        """uni: symbol → daily OHLCV up to the latest CLOSED session. members: current S&P 500."""
        st = self._st()
        M = self.M
        self.firm = Firm(self.cfg)            # pick up board overrides from Firm HQ
        tmap = self._tmap(list(uni))
        last = {s: d.iloc[-1] for s, d in uni.items() if len(d)}
        today = max(d.index[-1] for d in uni.values()) if asof is None else asof

        # 1) reconcile queued buys
        for sym, pb in list(st["pending_buy"].items()):
            status, o = self._status(pb["order_id"])
            if status == "FILLED":
                q = float(o.get("filledQuantity") or pb["qty"])
                d = uni.get(sym)
                after = d[d.index > pd.Timestamp(pb["placed"])] if d is not None else None
                entry = float(o.get("fillPrice") or (after.open.iloc[0] if after is not None and len(after) else pb["ref_price"]))
                stop = entry - pb["sd"]
                if M.get("stop_loss_pct"):
                    stop = max(stop, entry * (1 - M["stop_loss_pct"] / 100))
                target = entry + float(self.spec["params"]["target_r"]) * pb["sd"]
                if M.get("take_profit_pct"):
                    target = min(target, entry * (1 + M["take_profit_pct"] / 100))
                p = {"qty": q, "entry": entry, "sd": pb["sd"], "stop": round(stop, 2), "target": round(target, 2),
                     "t0": str(today), "bars": 0, "stop_id": None}
                p["stop_id"] = self._place_stop(sym, tmap, q, p["stop"])
                st["pos"][sym] = p
                st["pending_buy"].pop(sym)
                self.firm.record_fill("stocks", sym, self.vid, q, entry)
                alert(f"[{self.mode}] BOUGHT {sym} {q:g} @ ~${entry:.2f} · stop ${p['stop']:.2f} on Trading 212")
            elif status in ("CANCELLED", "REJECTED"):
                st["pending_buy"].pop(sym)
                alert(f"[{self.mode}] buy {sym} {status.lower()}", "warn")
        # 2) reconcile queued sells
        for sym, ps in list(st["pending_sell"].items()):
            status, o = self._status(ps["order_id"])
            if status == "FILLED":
                p = st["pos"].pop(sym, None)
                d = uni.get(sym)
                after = d[d.index > pd.Timestamp(ps["placed"])] if d is not None else None
                px = float(o.get("fillPrice") or (after.open.iloc[0] if after is not None and len(after) else ps["ref_price"]))
                self._log(sym, p, px, ps["why"], today)
                st["pending_sell"].pop(sym)
            elif status in ("CANCELLED", "REJECTED"):
                st["pending_sell"].pop(sym)
                alert(f"[{self.mode}] sell {sym} {status.lower()} — will retry tomorrow", "warn")
        # 3) open positions: stop filled? exit signal?
        for sym, p in list(st["pos"].items()):
            if sym in st["pending_sell"] or sym not in uni:
                continue
            p["bars"] += 1
            if p.get("stop_id"):
                status, o = self._status(p["stop_id"])
                if status == "FILLED":
                    bar = last[sym]
                    px = float(o.get("fillPrice") or min(bar.open, p["stop"]))
                    self._log(sym, p, px, "stop", today)
                    st["pos"].pop(sym)
                    continue
                if status in ("CANCELLED", "REJECTED", "UNKNOWN"):
                    p["stop_id"] = self._place_stop(sym, tmap, p["qty"], p["stop"])
            g = generate(uni[sym], self.spec).iloc[-1]
            why = None
            if float(last[sym].high) >= p.get("target", float("inf")):
                why = "target"            # profit target reached → bank it at the next open
            elif bool(g.get("exit_signal", False)):
                why = "signal"
            elif p["bars"] >= int(self.spec["params"]["max_hold_bars"]):
                why = "time"
            if why:
                if p.get("stop_id"):
                    try:
                        self.client.cancel(p["stop_id"])
                    except T212Error as e:
                        alert(f"cancel stop {sym}: {e}", "warn")
                oid = self._order(sym, tmap, -p["qty"])
                if oid:
                    st["pending_sell"][sym] = {"order_id": oid, "placed": str(today), "why": why,
                                               "ref_price": float(last[sym].close)}
        # 4) entries
        spy = uni.get(M.get("regime_symbol", "SPY"))
        risk_on = True
        if M.get("regime_sma") and spy is not None:
            risk_on = bool(spy.close.iloc[-1] > spy.close.rolling(int(M["regime_sma"])).mean().iloc[-1])
        total_gbp, cash_gbp = account_value_gbp(self.client.summary())
        fx = self._fx()
        eq_usd, cash_usd = total_gbp * fx, cash_gbp * fx
        K = int(M["max_positions"])
        free = K - len(st["pos"]) - len(st["pending_buy"])
        from pathlib import Path as _P
        halted = _P(self.cfg["risk"]["kill_switch_path"]).exists()
        if not isinstance(self.client, SimT212):
            issues = self.firm.data_ops.check({k: v for k, v in uni.items() if k in members or k == "SPY"}, "stocks", 5)
            if any("stale" in x for x in issues):
                halted = True
                alert(f"data ops: {issues[0]} — no new stock buys today", "warn")
        if risk_on and free > 0 and not halted:
            cands = []
            for sym in members:
                d = uni.get(sym)
                if d is None or len(d) < M["min_history_days"] or sym in st["pos"] or sym in st["pending_buy"]:
                    continue
                if sym not in tmap:
                    continue
                adv = float((d.quote_volume.tail(30).sum() / 30))
                if adv < M["min_adv_usd"]:
                    continue
                g = generate(d.tail(400), self.spec).iloc[-1]
                if int(g.signal) == 1 and np.isfinite(g.stop_dist) and g.stop_dist > 0:
                    mom = float(d.close.iloc[-1] / d.close.iloc[-1 - M["rank_lookback"]] - 1)
                    cands.append((mom, sym, float(g.stop_dist), float(d.close.iloc[-1])))
            cands.sort(reverse=True)
            # RESEARCH → proposals sized by the buy desk's rule
            ideas = [Idea("stocks", sym, self.vid, px, sd, min(eq_usd * self.risk / sd, eq_usd / K / px), score=mom)
                     for mom, sym, sd, px in cands]
            from . import stocks as _stocks
            ctx = {"kill_switch": self.cfg["risk"]["kill_switch_path"], "approved_strategies": {self.vid},
                   "equity": eq_usd, "book_drawdown_pct": (st.get("peak", 0) - total_gbp) / st["peak"] * 100 if st.get("peak") else 0.0,
                   "open_positions": len(st["pos"]) + len(st["pending_buy"]), "max_positions": K, "min_notional": 5,
                   "etfs": set(_stocks.ETFS), "pending_symbols": set(st["pending_buy"]) | set(st["pending_sell"]),
                   "blocked": set(self.firm.cfg["firm"].get("blocked_symbols", []))}
            approved = self.firm.review_entries("stocks", ideas, ctx, free)
            # BUY DESK
            budget = cash_usd
            for idea in approved:
                sym, sd, px = idea.symbol, idea.stop_dist, idea.price
                qty = floor_qty(min(idea.approved_qty, budget / (px * 1.003)), 2)
                if qty * px < 5:
                    continue
                oid = self._order(sym, tmap, qty)
                if oid:
                    st["pending_buy"][sym] = {"order_id": oid, "qty": qty, "sd": sd, "placed": str(today),
                                              "ref_price": px}
                    budget -= qty * px * 1.003
                    free -= 1
                    alert(f"[{self.mode}] queued BUY {sym} {qty:g} (~${qty*px:,.0f}) for the next open")
        # 5) guardians
        st["peak"] = max(st.get("peak", 0), total_gbp)
        dd = (st["peak"] - total_gbp) / st["peak"] * 100 if st["peak"] else 0
        lim = self.cfg["stocks"].get("account_drawdown_stop_pct", self.cfg["risk"].get("account_drawdown_stop_pct", 30))
        ks = Path(self.cfg["risk"]["kill_switch_path"])
        if dd >= lim and not ks.exists():
            ks.touch()
            alert(f"CIRCUIT BREAKER (stocks): account {dd:.1f}% below peak — new buys halted.", "error")
        for s_, p in st["pos"].items():
            if s_ in last:
                p["last"] = float(last[s_].close)
        if not isinstance(self.client, SimT212):
            h = registry.get_state("equity_history_stocks", []) or []
            h.append([str(today)[:10], round(total_gbp * fx, 2)]); registry.set_state("equity_history_stocks", h[-4000:])
        self._save(st)
        if not isinstance(self.client, SimT212):
            try:
                from .firm.backoffice import run_daily
                run_daily(self.cfg, stock_mode=self.mode, client_stocks=self.client)
            except Exception as e:
                alert(f"back office error: {e}", "warn")
        registry.set_state(f"stocks_heartbeat_{self.mode}", {"time": registry.now(), "asof": str(today),
                           "value_gbp": round(total_gbp, 2), "open": len(st["pos"]), "risk_on": risk_on})
        alert(f"[daily stocks {self.mode}] £{total_gbp:,.2f} · {len(st['pos'])} held · "
              f"{len(st['pending_buy'])} buys queued · market {'risk-on' if risk_on else 'risk-off'}")
        return st

    # -------------------------------------------------------------- orders
    def _order(self, sym, tmap, qty):
        """Market order (queues to next open when the market is shut). Not idempotent → on any
        error, check open orders for this ticker before giving up; never resend blindly."""
        t = tmap.get(sym)
        if not t:
            return None
        try:
            return str(self.client.market(t, qty)["id"])
        except Exception as e:
            try:
                for o in self.client.open_orders():
                    if o.get("ticker") == t and math.isclose(float(o.get("quantity", 0)), qty, rel_tol=1e-6):
                        return str(o["id"])          # it did go through
            except Exception:
                pass
            alert(f"[{self.mode}] order {sym} {qty:g} failed: {e}", "error")
            return None

    def _place_stop(self, sym, tmap, qty, stop):
        try:
            return str(self.client.stop(tmap[sym], -abs(qty), round(stop, 2))["id"])
        except Exception as e:
            alert(f"[{self.mode}] STOP for {sym} failed ({e}) — the engine will retry tomorrow", "error")
            return None

    def _log(self, sym, p, px, why, today):
        if not p:
            return
        pnl = (px - p["entry"]) * p["qty"]
        rec = {"symbol": sym, "strategy": self.vid, "entry_time": p["t0"], "exit_time": str(today),
               "entry": p["entry"], "exit": px, "qty": p["qty"], "pnl_usd": round(pnl, 2),
               "r": round(pnl / (p["qty"] * p["sd"]), 3), "exit_reason": why}
        registry.log_trade(self.vid, f"stocks-{self.mode}", rec)
        self.firm.record_exit("stocks", sym, self.vid, why, rec["r"])
        alert(f"[{self.mode}] SOLD {sym} ({why}) {rec['r']:+.2f}R ≈ ${pnl:+,.2f}")


# ---------------------------------------------------------------- data for live runs
def live_inputs(cfg):
    """Fresh daily data: refresh the S&P 500 dataset if it's stale, return (uni, current members)."""
    import subprocess, sys, time as _t
    from . import stocks
    p = stocks.STOCK_DIR / "prices.parquet"
    if not p.exists() or _t.time() - p.stat().st_mtime > 18 * 3600:
        subprocess.call([sys.executable, str(Path(__file__).resolve().parent.parent / "tools" / "import_stocks.py")])
    uni, masks = stocks.load(start=(pd.Timestamp.now() - pd.Timedelta(days=800)).strftime("%Y-%m-%d"))
    m = pd.read_parquet(stocks.STOCK_DIR / "membership_intervals.parquet")
    members = set(m[m.end.isna()].ticker) & set(uni)
    newest = max(d.index[-1] for d in uni.values())
    if (pd.Timestamp.now(tz="UTC") - newest).days > 4:
        alert(f"stock data is stale (latest {newest.date()}) — skipping today", "warn")
        return None, None
    return uni, members


def daily_loop(cfg, mode="demo"):
    """Run once each weekday morning (UK) after the US close data is published."""
    import time as _t
    hh, mm = map(int, cfg["stocks"].get("run_time_utc", "07:05").split(":"))
    R = StockRunner(cfg, mode)
    alert(f"stock engine running · {R.vid} · Trading 212 {mode.upper()} · daily at {hh:02d}:{mm:02d} UTC")
    while True:
        now = pd.Timestamp.now(tz="UTC")
        nxt = now.normalize() + pd.Timedelta(hours=hh, minutes=mm)
        if nxt <= now:
            nxt += pd.Timedelta(days=1)
        while nxt.dayofweek in (0, 6):          # Sun/Mon mornings follow no US session
            nxt += pd.Timedelta(days=1)
        _t.sleep((nxt - now).total_seconds())
        try:
            uni, members = live_inputs(cfg)
            if uni:
                R.step(uni, members)
        except Exception as e:
            alert(f"stock step error: {e}", "error")
