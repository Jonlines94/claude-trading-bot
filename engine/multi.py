"""Multi-asset engine: trade EVERYTHING liquid on Binance spot from one shared pool.

Each bar:
  1. Universe   = every USDT pair whose trailing 30-day median daily turnover ≥ min_adv_usd
                  and that has ≥ min_history_days of history (no brand-new listings).
  2. Signals    = every approved strategy spec runs on every coin in the universe.
  3. Regime     = optional market switch: only open new longs while BTC is above its SMA.
  4. Ranking    = when there are more signals than free slots, take the strongest
                  momentum first (trailing return over rank_lookback bars).
  5. Sizing     = risk-based from CURRENT total equity (profits reinvested), each position
                  capped at equity / max_positions → total exposure never above 100%, no leverage.
  6. Costs      = Binance fee both sides + slippage that grows as liquidity shrinks.
Fill rules are identical to backtest.py (signal at close → next open, stop before target,
indicator exits next open).
"""
from __future__ import annotations
import glob
import os
from pathlib import Path

import numpy as np
import pandas as pd

from . import DATA_DIR
from .backtest import _ts
from .strategy import generate

UNIVERSE_DIR = DATA_DIR / "universe"
EXCLUDE = ("USDCUSDT", "FDUSDUSDT", "TUSDUSDT", "USDPUSDT", "DAIUSDT", "EURUSDT", "AEURUSDT",
           "BFUSDUSDT", "USD1USDT", "XUSDUSDT", "WBTCUSDT", "WBETHUSDT", "PAXGUSDT", "XAUTUSDT")


def load_universe(interval="4h", start="2020-06-01", cfg: dict | None = None) -> dict[str, pd.DataFrame]:
    want = (cfg or {}).get("multi", {}).get("symbols", "all")
    out = {}
    for f in sorted(glob.glob(str(UNIVERSE_DIR / interval / "*.parquet"))):
        sym = os.path.basename(f)[:-8]
        if sym in EXCLUDE or not sym.endswith("USDT"):
            continue
        if want != "all" and sym not in want and sym != "BTCUSDT":
            continue                     # BTC always loaded (regime filter)
        d = pd.read_parquet(f)
        d = d[d.index >= start]
        if len(d) > 300:
            out[sym] = d
    return out


def _slippage_bps(adv_usd: np.ndarray, base_bps: float) -> np.ndarray:
    """~2 bps for $1B/day coins, ~6 bps at $50M/day, capped at 30 bps for thin coins."""
    return np.clip(base_bps + 2e9 / np.maximum(adv_usd, 1e6) / 10, base_bps, 30)


def prepare(uni: dict, specs: dict, cfg: dict) -> dict:
    """Precompute per-coin signals, liquidity and momentum on each coin's own bars."""
    M = cfg["multi"]
    bars_per_day = M.get("bars_per_day", 6)
    member = M.get("_member_masks", {})          # optional point-in-time index membership
    clock = pd.DatetimeIndex(sorted(set().union(*[d.index for d in uni.values()])))
    prep = {"__clock__": clock}
    events: dict = {}
    for sym, df in uni.items():
        qv = df["quote_volume"] if "quote_volume" in df else df.volume * df.close
        adv = qv.rolling(30 * bars_per_day, min_periods=10 * bars_per_day).sum() / 30
        adv = adv.rolling(30 * bars_per_day, min_periods=1).median()
        age_ok = np.arange(len(df)) >= M["min_history_days"] * bars_per_day
        liquid = (adv >= M["min_adv_usd"]).to_numpy() & age_ok
        if sym in member:
            liquid &= member[sym]
        mom = (df.close / df.close.shift(M["rank_lookback"]) - 1).to_numpy()
        sigs = {}
        for name, spec in specs.items():
            g = generate(df, spec)
            sigs[name] = (g.signal.to_numpy() == 1, g.exit_signal.to_numpy().astype(bool),
                          g.stop_dist.to_numpy())
        for name, (sig, xs, sd) in sigs.items():
            ok = sig & liquid & np.isfinite(sd) & (sd > 0)
            gk = clock.get_indexer(df.index)
            for i in np.flatnonzero(ok):
                events.setdefault(int(gk[i]), []).append((sym, name, i))
        rank_by = M.get("rank_by", "momentum")
        if rank_by == "liquidity":
            mom = np.log(adv.fillna(1).to_numpy() + 1)
        elif rank_by == "low_vol":
            r = df.close.pct_change()
            mom = -(r.rolling(180, min_periods=60).std()).to_numpy()
        prep[sym] = {"df": df, "liquid": liquid, "mom": mom, "sigs": sigs,
                     "slip": _slippage_bps(adv.fillna(0).to_numpy(), cfg["costs"]["slippage_bps"]),
                     "o": df.open.to_numpy(), "h": df.high.to_numpy(), "l": df.low.to_numpy(),
                     "c": df.close.to_numpy(), "loc": _loc(clock, df.index)}
    prep["__events__"] = events
    if M.get("select_top"):
        prep["__shadow__"] = shadow_trades(uni, specs, cfg)
    return prep


def shadow_trades(uni, specs, cfg) -> dict:
    """Every (coin, strategy) pair traded on its own, start to end. The selector only ever
    looks at shadow trades that had CLOSED before the decision time (no look-ahead)."""
    from . import backtest
    out = {}
    for sym, df in uni.items():
        for name, spec in specs.items():
            t = backtest.run(df, spec, cfg, name=name).frame()
            if len(t):
                out[(sym, name)] = (pd.to_datetime(t.exit_time).values.astype("datetime64[ns]"), t.r.to_numpy())
    return out


def select_pairs(prep, t, cfg) -> set:
    """Winner spotter: score each pair on its trailing shadow trades, keep the top N."""
    M = cfg["multi"]
    sh = prep.get("__shadow__", {})
    lo = np.datetime64((t - pd.Timedelta(days=M["select_lookback_days"])).tz_convert(None).to_datetime64())
    hi = np.datetime64(t.tz_convert(None).to_datetime64())
    scores = []
    for key, (ex, r) in sh.items():
        m = (ex > lo) & (ex <= hi)
        n = int(m.sum())
        if n < M.get("select_min_trades", 3):
            continue
        rr = r[m]
        sc = rr.sum() / np.sqrt(n) if M.get("select_score", "tstat") == "tstat" else rr.sum()
        if sc > 0:
            scores.append((sc, key))
    scores.sort(reverse=True)
    return {k for _, k in scores[: int(M["select_top"])]}


def _loc(clock, idx):
    a = np.full(len(clock), -1, dtype=np.int32)
    a[clock.get_indexer(idx)] = np.arange(len(idx), dtype=np.int32)
    return a


def regime_series(uni: dict, cfg: dict) -> pd.Series:
    n = cfg["multi"].get("regime_sma", 0)
    ref = uni.get(cfg["multi"].get("regime_symbol", "BTCUSDT"))
    if not n or ref is None:
        return None
    return ref.close > ref.close.rolling(n).mean()


def run(uni: dict, specs: dict, cfg: dict, start=None, end=None, start_equity=None,
        prep=None, cost_mult=1.0, symbols: list | None = None) -> dict:
    M = cfg["multi"]
    eq0 = float(start_equity or cfg["backtest"]["start_equity"])
    fee = cfg["costs"]["fee_rate"] * cost_mult
    risk = cfg["backtest"]["risk_per_trade"]
    K = int(M["max_positions"])
    prep = prep or prepare(uni, specs, cfg)
    events = prep["__events__"]
    want = M.get("symbols", "all")
    syms = [s for s in (symbols or prep) if s in prep and not s.startswith("__") and (want == "all" or s in want)]
    symset = set(syms)
    regime = regime_series(uni, cfg)
    clock = prep["__clock__"]
    k0 = int(clock.searchsorted(_ts(start))) if start else 0
    k1 = int(clock.searchsorted(_ts(end))) if end else len(clock)
    reg_arr = regime.reindex(clock, method="ffill").fillna(False).to_numpy() if regime is not None else None

    sel_every = pd.Timedelta(days=M.get("select_every_days", 30))
    selected, next_sel = None, None
    cash = eq0
    idle_sym = M.get("idle_asset")      # e.g. SPY as a proxy for a UK-listed S&P 500 fund (VUSA/CSPX)
    idle_fee = M.get("idle_fee", 0.0005)
    idle_units = 0.0
    IP = prep.get(idle_sym) if idle_sym else None
    pos: dict[tuple, dict] = {}         # (sym, strategy) → position
    last_px: dict[str, float] = {}
    trades, curve = [], []
    pending_exit, pending_entry = [], []

    def idle_px(k, field="c"):
        if IP is None:
            return None
        i = int(IP["loc"][k])
        return IP[field][i] if i >= 0 else None

    def equity():
        iv = idle_units * (last_px.get("__idle__") or 0)
        return cash + iv + sum(p["qty"] * last_px.get(k[0], p["entry"]) for k, p in pos.items())

    def do_close(key, px, t, why, slip_bps):
        nonlocal cash
        p = pos.pop(key)
        fill = px * (1 - slip_bps * cost_mult / 1e4)
        cash += p["qty"] * fill * (1 - fee)
        pnl = p["qty"] * fill * (1 - fee) - p["cost"]
        trades.append({"symbol": key[0], "strategy": key[1], "entry_time": p["t0"], "exit_time": t,
                       "pnl": pnl, "r": pnl / (p["qty"] * p["sd"]), "why": why, "bars": p["bars"]})

    for k in range(k0, k1):
        t = clock[k]
        # --- fills at this bar's OPEN (decided on previous close)
        for key in pending_exit:
            if key in pos:
                P = prep[key[0]]; i = int(P["loc"][k])
                if i >= 0:
                    do_close(key, P["o"][i], t, "signal", P["slip"][i])
        pending_exit = []
        if IP is not None and idle_units > 0 and pending_entry:
            po = idle_px(k, "o")
            if po:
                need = sum(min(sb * risk / sd_, sb / K) for (_, sd_, _, sb) in pending_entry) * 1.01
                sell_u = min(idle_units, max(0.0, need - cash) / po)
                cash += sell_u * po * (1 - idle_fee); idle_units -= sell_u
        for (key, sd, slip_bps, size_base) in pending_entry:
            P = prep[key[0]]; i = int(P["loc"][k])
            if i < 0 or key in pos or len(pos) >= K:
                continue
            entry = P["o"][i] * (1 + slip_bps * cost_mult / 1e4)
            qty = min(size_base * risk / sd, size_base / K / entry)
            qty = min(qty, cash / (entry * (1 + fee)))
            if qty * entry < 10:
                continue
            cash -= qty * entry * (1 + fee)
            last_px[key[0]] = P["o"][i]          # mark the new position at today's price
            stop, target = entry - sd, entry + float(specs[key[1]]["params"]["target_r"]) * sd
            if M.get("take_profit_pct"):          # fixed % take-profit (whichever comes first)
                target = min(target, entry * (1 + M["take_profit_pct"] / 100))
            if M.get("stop_loss_pct"):            # fixed % stop-loss (the tighter of the two)
                stop = max(stop, entry * (1 - M["stop_loss_pct"] / 100))
            pos[key] = {"qty": qty, "entry": entry, "cost": qty * entry * (1 + fee), "sd": sd,
                        "stop": stop, "target": target,
                        "hi": entry, "t0": t, "bars": 0}
        pending_entry = []

        # --- manage open positions on this bar
        for key in list(pos):
            P = prep[key[0]]; i = int(P["loc"][k])
            if i < 0:
                continue
            p = pos[key]; sp = specs[key[1]]["params"]
            p["bars"] += 1
            last_px[key[0]] = P["c"][i]
            if p["bars"] <= M.get("protect_delay_bars", 0):
                continue          # broker stop not live yet (stocks: placed after the buy fills)
            if P["l"][i] <= p["stop"]:
                do_close(key, min(P["o"][i], p["stop"]), t, "stop", P["slip"][i]); continue
            if P["h"][i] >= p["target"]:
                do_close(key, max(P["o"][i], p["target"]), t, "target", P["slip"][i]); continue
            p["hi"] = max(p["hi"], P["h"][i])
            tr = float(sp.get("trail_r") or 0)
            if tr and p["hi"] - p["entry"] >= tr * p["sd"]:
                p["stop"] = max(p["stop"], p["hi"] - p["sd"])
            if P["sigs"][key[1]][1][i]:
                pending_exit.append(key)
            elif p["bars"] >= int(sp["max_hold_bars"]):
                pending_exit.append(key)

        # --- new signals on this bar's CLOSE → queued for next open
        risk_on = True if reg_arr is None else bool(reg_arr[k])
        free = K - len(pos)
        if M.get("select_top") and (next_sel is None or t >= next_sel):
            selected = select_pairs(prep, t, cfg)
            next_sel = t + sel_every
        if risk_on and free > 0 and k in events:
            cands = []
            for s_, name, i in events[k]:
                if s_ not in symset or (s_, name) in pos or name not in specs:
                    continue
                if selected is not None and (s_, name) not in selected:
                    continue
                P = prep[s_]
                cands.append((np.nan_to_num(P["mom"][i], nan=-9), (s_, name), P["sigs"][name][2][i], P["slip"][i]))
            cands.sort(key=lambda x: -x[0])
            held = {k[0] for k in pos}
            eq_now = equity()
            for _, key, sd, slip_bps in cands:
                if free <= 0:
                    break
                if key[0] in held and M.get("one_position_per_coin", True):
                    continue
                pending_entry.append((key, sd, slip_bps, eq_now))
                held.add(key[0]); free -= 1
        if IP is not None:
            pc = idle_px(k)
            if pc:
                last_px["__idle__"] = pc
                eqv = equity()
                target = (cash + idle_units * pc) * 0.98 if risk_on else 0.0
                cur = idle_units * pc
                if abs(target - cur) > 0.02 * eqv or (not risk_on and idle_units > 0):
                    if target > cur:
                        buy = (target - cur); idle_units += buy / pc; cash -= buy * (1 + idle_fee)
                    else:
                        sell = (cur - target); idle_units -= sell / pc; cash += sell * (1 - idle_fee)
        curve.append((t, equity()))

    eq = pd.Series(dict(curve))
    daily = eq.resample("1D").last().dropna()
    dd = float(((daily.cummax() - daily) / daily.cummax()).max() * 100) if len(daily) else 0
    yrs = max((daily.index[-1] - daily.index[0]).days / 365, 1e-9) if len(daily) else 1
    tl = pd.DataFrame(trades)
    return {"final_equity": round(float(eq.iloc[-1]), 2) if len(eq) else eq0,
            "return_pct": round((eq.iloc[-1] / eq0 - 1) * 100, 2) if len(eq) else 0,
            "cagr_pct": round(((eq.iloc[-1] / eq0) ** (1 / yrs) - 1) * 100, 2) if len(eq) else 0,
            "max_dd_pct": round(dd, 2), "trades": len(tl),
            "win_rate": round(float((tl.r > 0).mean()), 3) if len(tl) else 0,
            "expectancy_r": round(float(tl.r.mean()), 3) if len(tl) else 0,
            "coins_traded": int(tl.symbol.nunique()) if len(tl) else 0,
            "open_positions": {k[0]: {"qty": p["qty"], "entry": p["entry"], "t0": str(p["t0"])[:10],
                                      "value": p["qty"] * last_px.get(k[0], p["entry"])} for k, p in pos.items()},
            "cash": cash,
            "equity": daily, "trade_log": tl}


def validate_config(uni: dict, specs: dict, cfg: dict, seed=7) -> dict:
    """Gate for a multi-asset setup (coins + slots + ranking + regime + strategies).
    Selection data = before in_sample_end; everything after is judged unseen."""
    V = cfg["validation"]
    lock = V["lockbox_start"]
    prep = prepare(uni, specs, cfg)
    eq0 = 10000
    r_is = run(uni, specs, cfg, end=V["in_sample_end"], start_equity=eq0, prep=prep)
    r_oos = run(uni, specs, cfg, start=V["oos_start"], end=lock, start_equity=eq0, prep=prep)
    r_x2 = run(uni, specs, cfg, start=V["oos_start"], end=lock, start_equity=eq0, prep=prep, cost_mult=2.0)
    first = min(d.index[0] for d in uni.values()) + pd.Timedelta(days=60)
    first = max(first, pd.Timestamp(V.get("validation_start", "2021-01-01"), tz="UTC"))
    edges = pd.date_range(first, pd.Timestamp(lock, tz="UTC"),
                          periods=V["walk_forward_windows"] + 1)
    wf = [run(uni, specs, cfg, start=a, end=b, start_equity=eq0, prep=prep)["return_pct"] for a, b in zip(edges[:-1], edges[1:])]
    # survivorship / luck check: drop 30% of coins at random, 10 times
    rng = np.random.default_rng(seed)
    syms = [s for s in prep if not s.startswith("__")]
    sub = []
    if len(syms) > 3:
        for _ in range(10):
            keep = list(rng.choice(syms, size=max(2, int(len(syms) * 0.7)), replace=False))
            sub.append(run(uni, specs, cfg, start=V["oos_start"], end=lock, start_equity=eq0, prep=prep, symbols=keep)["return_pct"])
    checks = [
        ("In-sample profitable", r_is["return_pct"] > 0, f"{r_is['return_pct']:+.1f}% · DD {r_is['max_dd_pct']}%"),
        ("Out-of-sample profitable", r_oos["return_pct"] > 0, f"{r_oos['return_pct']:+.1f}% · {r_oos['trades']} trades"),
        ("Out-of-sample drawdown", r_oos["max_dd_pct"] <= V.get("portfolio_dd_p95_max_pct", 30),
         f"{r_oos['max_dd_pct']}% (limit {V.get('portfolio_dd_p95_max_pct', 30)}%)"),
        ("Costs × 2 stress", r_x2["return_pct"] > 0, f"{r_x2['return_pct']:+.1f}%"),
        (f"Walk-forward ({sum(x > 0 for x in wf)} of {len(wf)} windows)", sum(x > 0 for x in wf) >= len(wf) - 2,
         " ".join(f"{x:+.0f}%" for x in wf)),
    ]
    if sub:
        checks.append(("Random 70% coin subsets", np.mean([x > 0 for x in sub]) >= 0.7,
                       f"{sum(x > 0 for x in sub)}/10 profitable OOS"))
    ok = all(c[1] for c in checks)
    return {"approved": bool(ok), "checks": [{"name": a, "passed": bool(b), "detail": d} for a, b, d in checks],
            "in_sample": {k: r_is[k] for k in ("final_equity", "cagr_pct", "max_dd_pct", "trades")},
            "out_of_sample": {k: r_oos[k] for k in ("final_equity", "cagr_pct", "max_dd_pct", "trades")},
            "settings": dict(cfg["multi"]), "strategies": sorted(specs)}
