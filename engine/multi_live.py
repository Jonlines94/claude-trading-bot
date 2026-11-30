"""Live / paper multi-asset runner — the live twin of engine/multi.py.

Every 4h bar close:
  * pull the top-N Binance USDT pairs by 24h volume (spot, TRADING, not stablecoins/wrapped)
  * fetch recent closed bars for each, compute liquidity, momentum and every strategy's signals
  * manage open positions (stop / target / trail / indicator exit / time stop)
  * fill free slots with the highest-ranked new signals, sized from TOTAL equity (profits reinvested)

Modes: paper (simulated fills, shared $ pool) · testnet · live (same gates as single-asset).
"""
from __future__ import annotations
import time

import numpy as np
import pandas as pd
import requests

from . import registry
from .data import INTERVAL_MS
from .execution import alert, BinanceBroker, check_gate, RiskManager
from .multi import EXCLUDE, _slippage_bps
from .strategy import generate
from .firm import Firm, Idea

STATE = "multi_positions_{mode}"
ACCT = "multi_paper_account"


# ---------------------------------------------------------------- market data
def _klines(base, sym, interval, limit=1000, end_ms=None):
    p = {"symbol": sym, "interval": interval, "limit": limit}
    if end_ms:
        p["endTime"] = end_ms
    r = requests.get(f"{base}/api/v3/klines", params=p, timeout=20)
    r.raise_for_status()
    rows = r.json()
    df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "volume", "ct", "quote_volume",
                                     "n", "tb", "tq", "x"])
    out = df[["open", "high", "low", "close", "volume", "quote_volume"]].astype(float)
    out.index = pd.to_datetime(df.t, unit="ms", utc=True)
    out.index.name = "time"
    return out


def closed_bars(base, sym, interval, bars):
    ms = INTERVAL_MS[interval]
    frames, end = [], None
    while sum(len(f) for f in frames) < bars:
        f = _klines(base, sym, interval, 1000, end)
        if f.empty:
            break
        frames.insert(0, f)
        end = int(f.index[0].timestamp() * 1000) - 1
        if len(f) < 1000:
            break
    df = pd.concat(frames)
    df = df[~df.index.duplicated()].sort_index()
    return df[df.index + pd.Timedelta(milliseconds=ms) <= pd.Timestamp.now(tz="UTC")]


def top_symbols(base, n) -> list[str]:
    info = requests.get(f"{base}/api/v3/exchangeInfo", params={"permissions": "SPOT"}, timeout=30).json()
    ok = {s["symbol"] for s in info["symbols"] if s["status"] == "TRADING" and s["quoteAsset"] == "USDT"
          and s["symbol"] not in EXCLUDE}
    tick = requests.get(f"{base}/api/v3/ticker/24hr", timeout=30).json()
    vols = sorted(((float(t["quoteVolume"]), t["symbol"]) for t in tick if t["symbol"] in ok), reverse=True)
    return [s for _, s in vols[:n]]


# ---------------------------------------------------------------- brokers
class MultiPaperBroker:
    def __init__(self, cfg):
        self.cfg = cfg
        if not registry.get_state(ACCT):
            registry.set_state(ACCT, {"usdt": float(cfg["backtest"]["start_equity"]), "hold": {}})
        self.fee = cfg["costs"]["fee_rate"]

    def acct(self):
        return registry.get_state(ACCT)

    def equity(self, prices: dict):
        a = self.acct()
        return a["usdt"] + sum(q * prices.get(s, 0) for s, q in a["hold"].items())

    def cash(self):
        return self.acct()["usdt"]

    def buy(self, sym, qty, price, slip_bps):
        a = self.acct()
        px = price * (1 + slip_bps / 1e4)
        qty = min(qty, a["usdt"] / (px * (1 + self.fee)))
        a["usdt"] -= qty * px * (1 + self.fee)
        a["hold"][sym] = a["hold"].get(sym, 0) + qty
        registry.set_state(ACCT, a)
        return {"qty": qty, "price": px, "fee": qty * px * self.fee}

    def sell(self, sym, qty, price, slip_bps):
        a = self.acct()
        qty = min(qty, a["hold"].get(sym, 0))
        px = price * (1 - slip_bps / 1e4)
        a["usdt"] += qty * px * (1 - self.fee)
        a["hold"][sym] = a["hold"].get(sym, 0) - qty
        if a["hold"][sym] <= 1e-12:
            a["hold"].pop(sym)
        registry.set_state(ACCT, a)
        return {"qty": qty, "price": px, "fee": qty * px * self.fee}


class MultiBinanceBroker:
    """One signed client; per-symbol filters cached. Each entry gets a server-side OCO."""

    def __init__(self, cfg):
        self.cfg = cfg
        self._b = {}

    def _for(self, sym):
        if sym not in self._b:
            c = dict(self.cfg); c["market"] = dict(self.cfg["market"], symbol=sym)
            self._b[sym] = BinanceBroker(c)
        return self._b[sym]

    def equity(self, prices):
        any_b = self._for("BTCUSDT")
        bal = any_b.balances()
        return bal.get("USDT", 0) + sum(q * prices.get(a + "USDT", 0) for a, q in bal.items() if a != "USDT")

    def cash(self):
        return self._for("BTCUSDT").balances().get("USDT", 0)

    def buy(self, sym, qty, price, slip_bps):
        b = self._for(sym)
        f = b.market_buy(qty, price)
        return f

    def sell(self, sym, qty, price, slip_bps):
        return self._for(sym).market_sell(qty, price)

    def protect(self, sym, qty, stop, target):
        return self._for(sym).protect(qty, stop, target)

    def cancel(self, sym, oco_id):
        self._for(sym).cancel_protection({"oco_id": oco_id})

    def oco_fill(self, sym, oco_id):
        return self._for(sym).check_protection({"oco_id": oco_id}, None)


# ---------------------------------------------------------------- runner
class MultiRunner:
    def __init__(self, cfg, mode="paper"):
        self.cfg, self.mode = cfg, mode
        M = cfg["multi"]
        self.specs = {}
        want = "deployed_live" if mode == "live" else "deployed_paper"
        for v in registry.deployed():
            if v["status"] == want:
                check_gate(cfg, v, mode)
                self.specs[v["id"]] = v["spec"]
        if not self.specs:
            raise RuntimeError("No strategies deployed. Use: python cli.py portfolio <v1> <v2> …")
        appr = registry.get_state("multi_approved") or {}
        if not appr.get("approved"):
            raise RuntimeError("Multi-asset settings have no APPROVED validation — run: python cli.py multi-validate")
        self.broker = MultiPaperBroker(cfg) if mode == "paper" else MultiBinanceBroker(cfg)
        self.key = STATE.format(mode=mode)
        self.base = cfg["exchange"]["base_url"]
        self.iv = cfg["market"]["interval"]
        self.K = int(M["max_positions"])
        self.lookback = max(1100, int(M.get("regime_sma", 0)) + 50)
        self.firm = Firm(cfg)

    def _refresh_firm(self):
        self.firm = Firm(self.cfg)            # pick up board overrides from Firm HQ

    # one call per closed bar
    def step(self, frames: dict | None = None):
        M = self.cfg["multi"]
        self._refresh_firm()
        if frames is None:
            want = M.get("symbols", "all")
            syms = top_symbols(self.base, M.get("top_n_live", 150)) if want == "all" else list(want)
            if "BTCUSDT" not in syms:
                syms.append("BTCUSDT")
            frames = {}
            for s in syms:
                try:
                    frames[s] = closed_bars(self.base, s, self.iv, self.lookback if s == "BTCUSDT" else 1100)
                except Exception as e:
                    registry.event("warn", "multi", f"{s}: {e}")
                time.sleep(0.05)
        pos = registry.get_state(self.key) or {}
        prices = {s: float(f.close.iloc[-1]) for s, f in frames.items() if len(f)}
        data_issues = self.firm.data_ops.check(frames, "crypto", max_age_days=1.0) if frames else ["no data"]
        bpd = 6
        info = {}
        for s, f in frames.items():
            if len(f) < 200:
                continue
            qv = f["quote_volume"]
            adv = (qv.rolling(30 * bpd, min_periods=10 * bpd).sum() / 30).rolling(30 * bpd, min_periods=1).median()
            info[s] = {"adv": float(adv.iloc[-1] or 0), "age_ok": len(f) >= M["min_history_days"] * bpd,
                       "mom": float(f.close.iloc[-1] / f.close.iloc[-1 - M["rank_lookback"]] - 1)
                       if len(f) > M["rank_lookback"] else -9, "bar": f.iloc[-1]}
            if M.get("rank_by") == "liquidity":
                info[s]["mom"] = np.log(info[s]["adv"] + 1)
            info[s]["sig"] = {n: generate(f, sp).iloc[-1] for n, sp in self.specs.items()}
        # ---- manage open positions
        for k in list(pos):
            p = pos[k]; s, n = k.split("|")
            if s not in info:
                continue
            bar, g = info[s]["bar"], info[s]["sig"][n]
            slip = float(_slippage_bps(np.array([info[s]["adv"]]), self.cfg["costs"]["slippage_bps"])[0])
            p["bars"] += 1
            exit_px, why = None, None
            if self.mode != "paper" and p.get("oco_id") is not None:
                hit = self.broker.oco_fill(s, p["oco_id"])
                if hit:
                    exit_px, why = hit
            elif bar.low <= p["stop"]:
                exit_px, why = min(bar.open, p["stop"]), "stop"
            elif bar.high >= p["target"]:
                exit_px, why = max(bar.open, p["target"]), "target"
            if exit_px is None and (bool(g.get("exit_signal", False)) or p["bars"] >= p["max_hold"]):
                why = "signal" if bool(g.get("exit_signal", False)) else "time"
                if self.mode != "paper" and p.get("oco_id") is not None:
                    self.broker.cancel(s, p["oco_id"])
                exit_px = float(bar.close)
            if exit_px is not None:
                f = self.broker.sell(s, p["qty"], exit_px, slip) if (self.mode == "paper" or why in ("signal", "time")
                                                                      or p.get("oco_id") is None) else {"price": exit_px, "fee": 0}
                pnl = (f["price"] - p["entry"]) * p["qty"] - p["fee"] - f["fee"]
                rec = {"symbol": s, "strategy": n, "entry_time": p["t0"], "exit_time": str(bar.name),
                       "entry": p["entry"], "exit": f["price"], "qty": p["qty"], "pnl": round(pnl, 4),
                       "r": round(pnl / (p["qty"] * p["sd"]), 3), "exit_reason": why, "bars_held": p["bars"]}
                registry.log_trade(n, self.mode, rec)
                self.firm.record_exit("crypto", s, n, why, rec["r"])
                alert(f"[{self.mode}] EXIT {s} ({n}) {why} {rec['r']:+.2f}R pnl {pnl:+.2f}")
                pos.pop(k)
                continue
            p["hi"] = max(p["hi"], float(bar.high))
            if p["trail_r"] and p["hi"] - p["entry"] >= p["trail_r"] * p["sd"]:
                new = p["hi"] - p["sd"]
                if new > p["stop"]:
                    p["stop"] = new
                    if self.mode != "paper" and p.get("oco_id") is not None:
                        self.broker.cancel(s, p["oco_id"])
                        p["oco_id"] = self._protect(s, p)
        # ---- regime switch
        risk_on = True
        if M.get("regime_sma") and "BTCUSDT" in frames:
            b = frames["BTCUSDT"].close
            risk_on = bool(b.iloc[-1] > b.rolling(int(M["regime_sma"])).mean().iloc[-1])
        # ---- new entries
        free = self.K - len(pos)
        ok, why = RiskManager(self.cfg, "multi").can_trade(self.broker.equity(prices),
                                                           next(iter(info.values()))["bar"].name if info else None)
        if not ok and free > 0:
            alert(f"new entries blocked: {why}", "warn")
        if data_issues and any("stale" in x or "no data" in x for x in data_issues):
            ok = False
            alert(f"data ops: {data_issues[0]} — no new crypto entries this bar", "warn")
        if ok and risk_on and free > 0:
            cands = []
            one = M.get("one_position_per_coin", True)
            want = M.get("symbols", "all")
            held = {k.split("|")[0] for k in pos}
            for s, d in info.items():
                if d["adv"] < M["min_adv_usd"] or not d["age_ok"] or (one and s in held):
                    continue
                if want != "all" and s not in want:
                    continue
                for n, g in d["sig"].items():
                    if f"{s}|{n}" in pos:
                        continue
                    if int(g.signal) == 1 and np.isfinite(g.stop_dist) and g.stop_dist > 0:
                        cands.append((d["mom"], s, n, float(g.stop_dist)))
            cands.sort(reverse=True)
            eq = self.broker.equity(prices)
            risk = self.cfg["backtest"]["risk_per_trade"]
            # RESEARCH → proposals (one per coin when one_position_per_coin), sized by the buy desk's rule
            ideas, seen = [], set(held)
            for mom, s, n, sd in cands:
                if (one and s in seen) or f"{s}|{n}" in pos:
                    continue
                price = prices[s]
                ideas.append(Idea("crypto", s, n, price, sd, min(eq * risk / sd, eq / self.K / price), score=mom,
                                  notes={"adv": info[s]["adv"]}))
                if one:
                    seen.add(s)
            # COMPLIANCE → RISK → CIO → AI COMMITTEE
            peak = registry.get_state(f"multi_peak_{self.mode}", eq) or eq
            ctx = {"kill_switch": self.cfg["risk"]["kill_switch_path"], "approved_strategies": set(self.specs),
                   "equity": eq, "book_drawdown_pct": max(0.0, (peak - eq) / peak * 100) if peak else 0.0,
                   "open_positions": len(pos), "max_positions": self.K, "min_notional": 10,
                   "blocked": set(self.firm.cfg["firm"].get("blocked_symbols", []))}
            approved = self.firm.review_entries("crypto", ideas, ctx, free)
            # BUY DESK → execution
            for idea in approved:
                s, n, sd, qty, price = idea.symbol, idea.strategy, idea.stop_dist, idea.approved_qty, idea.price
                slip = float(_slippage_bps(np.array([info[s]["adv"]]), self.cfg["costs"]["slippage_bps"])[0])
                try:
                    f = self.broker.buy(s, qty, price, slip)
                except Exception as e:
                    alert(f"buy {s} failed: {e}", "error"); continue
                sp = self.specs[n]["params"]
                stop, target = f["price"] - sd, f["price"] + float(sp["target_r"]) * sd
                if M.get("take_profit_pct"):
                    target = min(target, f["price"] * (1 + M["take_profit_pct"] / 100))
                if M.get("stop_loss_pct"):
                    stop = max(stop, f["price"] * (1 - M["stop_loss_pct"] / 100))
                p = {"qty": f["qty"], "entry": f["price"], "sd": sd, "stop": stop, "target": target, "hi": f["price"], "bars": 0,
                     "fee": f["fee"], "t0": str(info[s]["bar"].name), "max_hold": int(sp["max_hold_bars"]),
                     "trail_r": float(sp.get("trail_r") or 0)}
                p["oco_id"] = self._protect(s, p) if self.mode != "paper" else None
                pos[f"{s}|{n}"] = p
                held.add(s); free -= 1
                self.firm.record_fill("crypto", s, n, f["qty"], f["price"])
                alert(f"[{self.mode}] BUY {s} ({n}) {f['qty']:.6g} @ {f['price']:.6g} stop {p['stop']:.6g}")
        for k, p in pos.items():
            p["last"] = prices.get(k.split("|")[0], p["entry"])
        registry.set_state(self.key, pos)
        self._guardians(prices, pos, risk_on, len(info))
        registry.set_state(f"multi_heartbeat_{self.mode}", {"time": registry.now(), "coins_scanned": len(info),
                                                           "open": len(pos), "risk_on": risk_on,
                                                           "equity": round(self.broker.equity(prices), 2)})

    def _guardians(self, prices, pos, risk_on, scanned):
        """Unattended-running safety: account drawdown circuit breaker + daily status report."""
        R = self.cfg["risk"]
        eq = self.broker.equity(prices)
        peak = max(registry.get_state(f"multi_peak_{self.mode}", eq), eq)
        registry.set_state(f"multi_peak_{self.mode}", peak)
        dd = (peak - eq) / peak * 100 if peak else 0
        lim = R.get("account_drawdown_stop_pct", 30)
        from pathlib import Path
        ks = Path(R["kill_switch_path"])
        if dd >= lim and not ks.exists():
            ks.touch()      # stop NEW entries; open positions keep their stops/targets
            alert(f"CIRCUIT BREAKER: account {dd:.1f}% below its peak (limit {lim}%). New trades halted — "
                  f"review, then `python cli.py resume`.", "error")
        today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
        if registry.get_state(f"multi_daily_{self.mode}") != today:
            registry.set_state(f"multi_daily_{self.mode}", today)
            h = registry.get_state("equity_history_crypto", []) or []
            h.append([today, round(eq, 2)]); registry.set_state("equity_history_crypto", h[-4000:])
            try:
                from .firm.backoffice import run_daily
                run_daily(self.cfg, crypto_mode=self.mode,
                          broker_crypto=None if self.mode == "paper" else self.broker._for("BTCUSDT"))
            except Exception as e:
                alert(f"back office error: {e}", "warn")
            alert(f"[daily] {self.mode} equity ${eq:,.2f} · {dd:.1f}% below peak · {len(pos)} open · "
                  f"{scanned} coins scanned · market {'risk-on' if risk_on else 'risk-off'}")

    def _protect(self, s, p):
        try:
            return self.broker.protect(s, p["qty"], p["stop"], p["target"])
        except Exception as e:
            alert(f"OCO for {s} failed ({e}) — stop managed by the engine", "error")
            return None

    def loop(self):
        ms = INTERVAL_MS[self.iv]
        alert(f"multi-asset engine running · {len(self.specs)} strategies · {self.mode.upper()}")
        while True:
            now = time.time() * 1000
            nxt = (now // ms + 1) * ms + 5000
            time.sleep(max(1, (nxt - now) / 1000))
            try:
                self.step()
            except Exception as e:
                alert(f"multi step error: {e}", "error")
