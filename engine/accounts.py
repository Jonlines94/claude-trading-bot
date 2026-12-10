"""Accounts overview: what every account the system manages is worth, and whether it is in profit or loss.

Profit/loss is measured against the money put in ("capital in"), not against a model:
  * paper/simulated accounts: their configured starting balance;
  * real accounts: the amount the operator enters (deposits minus withdrawals). Until it is entered, the
    first value the system recorded is used and the screen says so.
Values come from what each engine last recorded (heartbeats, broker accounts, fills); nothing is estimated.
Currencies are never mixed: crypto in USDT, Trading 212 in GBP, Alpaca in USD.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

from . import load_config, registry
from .core import db

CAPITAL_KEY = "capital_in"          # platform kv: {account_id: {"amount": float, "set_by": str, "set": iso}}


def _capital(acc_id: str, default: float | None, default_note: str) -> tuple[float | None, str, bool]:
    rec = (db.kv_get(CAPITAL_KEY, {}) or {}).get(acc_id)
    if rec:
        return float(rec["amount"]), f"entered by {rec['set_by']} on {rec['set'][:10]}", True
    return default, default_note, False


def set_capital(acc_id: str, amount: float, actor: str) -> dict:
    if amount < 0:
        raise ValueError("capital in cannot be negative")
    rec = db.kv_get(CAPITAL_KEY, {}) or {}
    old = rec.get(acc_id)
    rec[acc_id] = {"amount": float(amount), "set_by": actor, "set": datetime.now(timezone.utc).isoformat()}
    db.kv_set(CAPITAL_KEY, rec)
    db.audit(actor, "capital_in", acc_id, {"old": old, "new": amount})
    return rec[acc_id]


def _pl(value, capital):
    if value is None or not capital:
        return None, None
    return round(value - capital, 2), round((value / capital - 1) * 100, 2)


def _day_change(hist: list) -> float | None:
    if hist and len(hist) >= 2:
        return round(hist[-1][1] - hist[-2][1], 2)
    return None


def _age(ts) -> str | None:
    return str(ts) if ts else None


# ---------------------------------------------------------------- crypto (Binance) — legacy engine
def crypto_accounts(cfg) -> list[dict]:
    out = []
    trades = [t for t in registry.live_trades(5000) if not str(t.get("mode", "")).startswith("stocks")]
    for mode in ("paper", "testnet", "live"):
        hb = registry.get_state(f"multi_heartbeat_{mode}")
        pos = registry.get_state(f"multi_positions_{mode}") or {}
        if not hb and not pos:
            continue
        value = hb.get("equity") if hb else None
        default = float(cfg["backtest"]["start_equity"]) if mode in ("paper", "testnet") else None
        hist = registry.get_state("equity_history_crypto", []) or []
        if default is None and hist:
            default = hist[0][1]
        cap, note, entered = _capital(f"crypto-{mode}", default,
                                      "configured paper starting balance" if mode != "live" else "first recorded value — enter your deposits")
        positions = []
        for k, p in pos.items():
            last = p.get("last") or p["entry"]
            positions.append({"symbol": k.split("|")[0], "strategy": k.split("|")[-1], "qty": p["qty"], "entry": p["entry"], "last": last,
                              "value": round(p["qty"] * last, 2), "unrealised": round((last - p["entry"]) * p["qty"] - p.get("fee", 0), 2)})
        realised = round(sum(float((t.get("record") or {}).get("pnl", 0)) for t in trades if t.get("mode") == mode), 2)
        pl, plp = _pl(value, cap)
        peak = registry.get_state(f"multi_peak_{mode}")
        out.append({"id": f"crypto-{mode}", "name": "Crypto · Binance", "engine": "crypto", "mode": mode, "real_money": mode == "live",
                    "currency": "USDT", "value": value, "capital_in": cap, "capital_note": note, "capital_entered": entered,
                    "pl": pl, "pl_pct": plp, "day_change": _day_change(hist), "realised": realised,
                    "unrealised": round(sum(p["unrealised"] for p in positions), 2), "positions": positions,
                    "drawdown_pct": round((peak - value) / peak * 100, 2) if peak and value else None,
                    "updated": _age(hb.get("time") if hb else None), "history": hist[-365:],
                    "trades": len([t for t in trades if t.get("mode") == mode])})
    return out


# ---------------------------------------------------------------- stocks (Trading 212) — legacy engine
def stock_accounts(cfg) -> list[dict]:
    out = []
    trades = [t for t in registry.live_trades(5000) if str(t.get("mode", "")).startswith("stocks")]
    for mode in ("demo", "paper", "live"):
        hb = registry.get_state(f"stocks_heartbeat_{mode}")
        st = registry.get_state(f"stocks_{mode}") or {}
        if not hb and not st.get("pos"):
            continue
        value = hb.get("value_gbp") if hb else None
        start = (cfg.get("stocks") or {}).get("start_equity_gbp")
        cap, note, entered = _capital(f"stocks-{mode}", float(start) if start and mode != "live" else None,
                                      "configured starting balance" if start and mode != "live" else "not set — enter the money you put in")
        positions = [{"symbol": s, "qty": p["qty"], "entry": p["entry"], "last": p.get("last") or p["entry"],
                      "value_usd": round(p["qty"] * (p.get("last") or p["entry"]), 2),
                      "unrealised_usd": round(((p.get("last") or p["entry"]) - p["entry"]) * p["qty"], 2)} for s, p in st.get("pos", {}).items()]
        hist = registry.get_state("equity_history_stocks", []) or []
        realised = round(sum(float((t.get("record") or {}).get("pnl_usd", 0)) for t in trades if t.get("mode") == f"stocks-{mode}"), 2)
        pl, plp = _pl(value, cap)
        out.append({"id": f"stocks-{mode}", "name": "Stocks · Trading 212", "engine": "stocks", "mode": mode, "real_money": mode == "live",
                    "currency": "GBP", "value": value, "capital_in": cap, "capital_note": note, "capital_entered": entered,
                    "pl": pl, "pl_pct": plp, "day_change": None, "realised_usd": realised,
                    "unrealised_usd": round(sum(p["unrealised_usd"] for p in positions), 2), "positions": positions,
                    "drawdown_pct": round((st["peak"] - value) / st["peak"] * 100, 2) if st.get("peak") and value else None,
                    "updated": _age(hb.get("time") if hb else None), "history": hist[-365:], "history_currency": "USD",
                    "trades": len([t for t in trades if t.get("mode") == f"stocks-{mode}"])})
    return out


# ---------------------------------------------------------------- US equities platform (Alpaca / simulated)
def platform_account() -> list[dict]:
    from .desk import performance, service
    s = service.get()
    mode = s.mode
    try:
        a = s.oms.broker.account()
        pos = s.oms.broker.positions()
        err = None
    except Exception as e:
        a, pos, err = None, [], f"{type(e).__name__}: {e}"[:200]
    eq = db.q("SELECT ts, equity FROM equity WHERE mode=? ORDER BY ts", (mode,))
    daily = {}
    for r in eq:
        daily[datetime.fromtimestamp(r["ts"], timezone.utc).strftime("%Y-%m-%d")] = round(r["equity"], 2)
    hist = [[d, v] for d, v in daily.items()]
    first = eq[0]["equity"] if eq else (a.equity if a else None)
    default = 100_000.0 if mode == "simulated" else first
    cap, note, entered = _capital(f"us-{mode}", default, "simulator starting balance" if mode == "simulated" else
                                  "first recorded value — enter your deposits" if mode == "live" else "first recorded paper value")
    performance.rebuild_trades(mode)
    realised = db.one("SELECT COALESCE(SUM(pnl),0) s, COUNT(*) n FROM trades WHERE mode=?", (mode,))
    positions = [{"symbol": p.symbol, "qty": p.qty, "entry": p.avg_entry_price, "last": p.market_price or p.avg_entry_price,
                  "value": round(p.qty * (p.market_price or p.avg_entry_price), 2),
                  "unrealised": round(((p.market_price or p.avg_entry_price) - p.avg_entry_price) * p.qty, 2)} for p in pos]
    value = round(a.equity, 2) if a else None
    pl, plp = _pl(value, cap)
    peak = max([r["equity"] for r in eq], default=None)
    return [{"id": f"us-{mode}", "name": "US stocks · " + ("Alpaca" if mode != "simulated" else "Simulator"), "engine": "meridian",
             "mode": mode, "real_money": mode == "live", "currency": "USD", "value": value, "capital_in": cap,
             "capital_note": note, "capital_entered": entered, "pl": pl, "pl_pct": plp,
             "day_change": round(a.equity - a.last_equity, 2) if a and a.last_equity else _day_change(hist),
             "realised": round(realised["s"], 2), "unrealised": round(sum(p["unrealised"] for p in positions), 2),
             "positions": positions, "drawdown_pct": round((peak - value) / peak * 100, 2) if peak and value else None,
             "updated": datetime.fromtimestamp(s.oms.last_sync, timezone.utc).isoformat() if s.oms.last_sync else None,
             "history": hist[-365:], "trades": realised["n"], "error": err}]


def summary() -> dict:
    cfg = load_config()
    accts = []
    for fn in (crypto_accounts, stock_accounts):
        try:
            accts += fn(cfg)
        except Exception as e:
            accts.append({"id": fn.__name__, "name": fn.__name__, "error": f"{type(e).__name__}: {e}"[:200]})
    try:
        accts += platform_account()
    except Exception as e:
        accts.append({"id": "us", "name": "US stocks", "error": f"{type(e).__name__}: {e}"[:200]})
    totals = {}
    for a in accts:
        if a.get("value") is None:
            continue
        t = totals.setdefault((a["currency"], a["real_money"]), {"currency": a["currency"], "real_money": a["real_money"],
                                                                  "value": 0.0, "capital_in": 0.0, "accounts": 0, "complete": True})
        t["value"] += a["value"]
        t["accounts"] += 1
        if a.get("capital_in") is None:
            t["complete"] = False
        else:
            t["capital_in"] += a["capital_in"]
    for t in totals.values():
        t["value"] = round(t["value"], 2)
        t["pl"], t["pl_pct"] = _pl(t["value"], t["capital_in"]) if t["complete"] else (None, None)
    return {"generated": datetime.now(timezone.utc).isoformat(), "accounts": accts,
            "totals": sorted(totals.values(), key=lambda t: (not t["real_money"], t["currency"])),
            "note": "Each account in its own currency; currencies are never added together. P&L = value − capital in."}
