"""Risk manager: an independent, deterministic veto on every order (new entries, exits and any
modification). Nothing here asks an AI; limits come from settings and are enforced in code. The
manager also sizes entries: the quantity it returns is the most it allows, never more than asked.

Every decision lists each check with its value and limit, so a rejection always has a reason."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..broker.base import OrderIntent


@dataclass
class RiskContext:
    mode: str                                   # simulated | paper | live
    equity: float
    buying_power: float
    start_of_day_equity: float
    peak_equity: float
    positions: dict[str, dict]                  # sym → {qty, avg_price, market_price, stop, sector}
    open_orders: list[dict]                     # [{symbol, side, qty, limit_price, stop_loss, purpose}]
    price: float | None                         # latest price for the symbol
    price_freshness: str                        # fresh | delayed | stale | missing
    broker_state: str                           # ok | uncertain | unavailable
    kill_switch: bool
    live_armed: bool
    sector: str = "Unknown"
    avg_dollar_volume: float | None = None
    correlations: dict[str, float] = field(default_factory=dict)   # held symbol → corr with this symbol
    tradable: bool = True


@dataclass
class Decision:
    approved: bool
    qty: int
    reasons: list[str]
    checks: list[dict]

    def as_dict(self):
        return {"approved": self.approved, "qty": self.qty, "reasons": self.reasons, "checks": self.checks}


class RiskManager:
    def __init__(self, limits: dict):
        self.L = limits

    def _c(self, checks, name, ok, value=None, limit=None, note=""):
        checks.append({"check": name, "ok": bool(ok), "value": value, "limit": limit, "note": note})
        return ok

    def evaluate(self, it: OrderIntent, ctx: RiskContext) -> Decision:
        L, ch = self.L, []
        reduce_only = it.side == "sell" and it.purpose in ("exit", "stop", "target", "reduce")
        # ---- system state: always first
        self._c(ch, "broker reconciled", ctx.broker_state == "ok", ctx.broker_state, "ok",
                "orders are refused while the broker is unreachable, an order outcome is unknown, or reconciliation has differences")
        if not reduce_only:
            self._c(ch, "kill switch off", not ctx.kill_switch, ctx.kill_switch, False)
        if ctx.mode == "live":
            self._c(ch, "live execution armed", ctx.live_armed, ctx.live_armed, True)
            self._c(ch, "live capital limit set", L.get("live_capital_limit", 0) > 0, L.get("live_capital_limit"), "> 0")
        self._c(ch, "fresh market price", ctx.price_freshness == "fresh" and ctx.price is not None and ctx.price > 0,
                ctx.price_freshness, "fresh")
        self._c(ch, "symbol tradable", ctx.tradable, ctx.tradable, True)
        held = ctx.positions.get(it.symbol, {})
        px = ctx.price or 0.0
        ref = it.limit_price or it.stop_price or px
        if px and ref:
            dev = abs(ref / px - 1) * 100
            self._c(ch, "order price near market", dev <= L["max_price_deviation_pct"], round(dev, 2), L["max_price_deviation_pct"], "%")

        if reduce_only:
            self._c(ch, "sell no more than held", it.qty <= held.get("qty", 0) + 1e-9, it.qty, held.get("qty", 0))
            pending = sum(o["qty"] for o in ctx.open_orders if o["symbol"] == it.symbol and o["side"] == "sell")
            self._c(ch, "no duplicate exit orders", it.qty + pending <= held.get("qty", 0) + 1e-9, it.qty + pending, held.get("qty", 0))
            ok = all(c["ok"] for c in ch)
            return Decision(ok, it.qty if ok else 0, [c["check"] for c in ch if not c["ok"]], ch)

        if it.side == "sell":          # opening a short
            self._c(ch, "short selling disabled", False, "short", "long only")
            return Decision(False, 0, ["short selling disabled"], ch)

        # ---- entry checks
        dd = (1 - ctx.equity / ctx.peak_equity) * 100 if ctx.peak_equity else 0
        self._c(ch, "drawdown below halt level", dd < L["max_drawdown_pct"], round(dd, 2), L["max_drawdown_pct"], "%")
        dl = (1 - ctx.equity / ctx.start_of_day_equity) * 100 if ctx.start_of_day_equity else 0
        self._c(ch, "daily loss limit", dl < L["daily_loss_limit_pct"], round(dl, 2), L["daily_loss_limit_pct"], "%")
        self._c(ch, "no existing position", not held.get("qty"), held.get("qty", 0), 0, "one position per symbol")
        dup = [o for o in ctx.open_orders if o["symbol"] == it.symbol and o["side"] == "buy"]
        self._c(ch, "no pending buy for symbol", not dup, len(dup), 0)
        npos = len([p for p in ctx.positions.values() if p.get("qty")]) + len({o["symbol"] for o in ctx.open_orders if o["side"] == "buy"})
        self._c(ch, "open positions limit", npos < L["max_positions"], npos, L["max_positions"])
        self._c(ch, "protective stop present", bool(it.stop_loss) and it.stop_loss < ref, it.stop_loss, f"< {ref:.2f}" if ref else None)
        if px:
            self._c(ch, "minimum share price", px >= L["min_price"], round(px, 2), L["min_price"])
        if ctx.avg_dollar_volume is not None:
            self._c(ch, "liquidity", ctx.avg_dollar_volume >= L["min_avg_dollar_volume"], round(ctx.avg_dollar_volume), L["min_avg_dollar_volume"])
        if it.take_profit and it.stop_loss and ref:
            rr = (it.take_profit - ref) / max(ref - it.stop_loss, 1e-9)
            self._c(ch, "reward/risk", rr >= L["min_rr"] - 1e-3, round(rr, 2), L["min_rr"])

        # ---- sizing: the allowed quantity is the minimum of every limit
        risk_ps = max(ref - (it.stop_loss or 0), 1e-9)
        caps = {
            "risk per trade": math.floor(ctx.equity * L["risk_per_trade_pct"] / 100 / risk_ps),
            "max position size": math.floor(ctx.equity * L["max_position_pct"] / 100 / ref) if ref else 0,
            "buying power": math.floor(ctx.buying_power * 0.98 / ref) if ref else 0,
            "max order notional": math.floor(L["max_order_notional"] / ref) if ref else 0,
        }
        gross = sum(abs(p["qty"]) * (p.get("market_price") or p["avg_price"]) for p in ctx.positions.values())
        gross += sum(o["qty"] * (o.get("limit_price") or px) for o in ctx.open_orders if o["side"] == "buy")
        room = ctx.equity * L["max_gross_exposure_pct"] / 100 - gross
        caps["gross exposure"] = math.floor(max(room, 0) / ref) if ref else 0
        sec_val = sum(abs(p["qty"]) * (p.get("market_price") or p["avg_price"]) for p in ctx.positions.values()
                      if p.get("sector") == ctx.sector and ctx.sector != "Unknown")
        sroom = ctx.equity * L["max_sector_pct"] / 100 - sec_val
        caps["sector concentration"] = math.floor(max(sroom, 0) / ref) if ref else 0
        if ctx.mode == "live" and L.get("live_capital_limit", 0) > 0:
            live_used = gross
            caps["live capital limit"] = math.floor(max(L["live_capital_limit"] - live_used, 0) / ref)
        correlated = [s for s, c in ctx.correlations.items() if c >= L["correlation_threshold"]]
        self._c(ch, "correlated positions", len(correlated) < L["max_correlated"], len(correlated), L["max_correlated"],
                ", ".join(correlated))
        allowed = max(0, min(caps.values()))
        binding = min(caps, key=caps.get)
        for k, v in caps.items():
            ch.append({"check": f"size cap: {k}", "ok": v >= 1, "value": v, "limit": None, "note": "shares allowed"})
        self._c(ch, "size at least 1 share", allowed >= 1, allowed, 1, f"binding limit: {binding}")
        qty = min(it.qty, allowed)
        if qty < it.qty:
            ch.append({"check": "size reduced", "ok": True, "value": qty, "limit": it.qty, "note": f"limited by {binding}"})
        ok = all(c["ok"] for c in ch if not c["check"].startswith("size cap"))
        return Decision(ok, qty if ok else 0, [c["check"] for c in ch if not c["ok"] and not c["check"].startswith("size cap")], ch)
