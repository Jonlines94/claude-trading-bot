"""Chart scanner department: scans the US equity universe on daily bars, detects the tested setups and
optional custom screens, and records each opportunity with its indicators, plan and measured
confidence. Data provenance and freshness are stored with every scan."""
from __future__ import annotations

import hashlib
import json
import time

import numpy as np
import pandas as pd

from ..core import db, settings
from ..core.agentstate import working
from ..core.events import E, publish
from ..market import data as md
from . import calibrate, indicators as ind, setups as S

FILTERS = {  # custom screen keys → (column, op)
    "rsi14_min": ("rsi14", ">="), "rsi14_max": ("rsi14", "<="), "vol_z_min": ("vol_z", ">="),
    "adx_min": ("adx14", ">="), "atr_pct_max": ("atr_pct", "<="), "rs63_min": ("rs63", ">="),
    "bb_width_max": ("bb_width", "<="), "change_pct_min": ("ret1", ">="), "change_pct_max": ("ret1", "<="),
}


def _num(v):
    return None if v is None or (isinstance(v, float) and not np.isfinite(v)) else round(float(v), 4)


def observations(df: pd.DataFrame, f: pd.DataFrame) -> dict:
    """Everything the technical department reports for one chart at the last bar."""
    r, p = f.iloc[-1], f.iloc[-2]
    sr = ind.support_resistance(df)
    obs = {
        "trend": "up" if r.ema20 > r.ema50 > r.sma200 else "down" if r.ema20 < r.ema50 < r.sma200 else "mixed",
        "above_sma200": bool(r.close > r.sma200) if np.isfinite(r.sma200) else None,
        "ema_cross": "up" if (r.ema20 > r.ema100 and p.ema20 <= p.ema100) else "down" if (r.ema20 < r.ema100 and p.ema20 >= p.ema100) else None,
        "macd_cross": "up" if (r.macd > r.macd_signal and p.macd <= p.macd_signal) else "down" if (r.macd < r.macd_signal and p.macd >= p.macd_signal) else None,
        "breakout_55d": bool(r.close > r.hh55) if np.isfinite(r.hh55) else False,
        "breakout_20d": bool(r.close > r.hh20) if np.isfinite(r.hh20) else False,
        "volume_spike": bool(r.vol_z > 2) if np.isfinite(r.vol_z) else False,
        "rsi_state": "overbought" if r.rsi14 > 70 else "oversold" if r.rsi14 < 30 else "neutral",
        "bb_squeeze": bool(r.bb_width <= f.bb_width.iloc[-120:].quantile(0.1)) if f.bb_width.iloc[-120:].notna().sum() > 60 else False,
        "above_vwap20": bool(r.close > r.vwap20) if np.isfinite(r.vwap20) else None,
        "patterns": ind.candles(df), **sr,
    }
    return obs


def indicator_values(r: pd.Series) -> dict:
    keys = ["close", "ema20", "ema50", "ema100", "sma200", "rsi14", "rsi2", "macd", "macd_signal", "macd_hist",
            "bb_upper", "bb_lower", "bb_width", "bb_pctb", "atr14", "atr_pct", "vwap20", "vol_z", "adx14", "rs63", "dollar_vol20"]
    return {k: _num(r[k]) if k in r.index else None for k in keys}


def run(criteria: dict | None = None, symbols: list[str] | None = None, prov: md.Provider | None = None,
        correlation_id: str | None = None) -> dict:
    cfg = settings.load()
    crit = {**cfg["scanner"], **(criteria or {})}
    prov = prov or md.provider(cfg)
    syms = symbols or md.universe(cfg)
    started = time.time()
    scan_id = db.x("INSERT INTO scans(started,provider,symbols,criteria,status) VALUES(?,?,?,?,?)",
                   (started, prov.name, len(syms), db.j(crit), "running"))
    publish(E.SCAN_STARTED, "scanner", {"scan_id": scan_id, "symbols": len(syms), "provider": prov.name,
                                        "setups": crit["setups"]}, correlation_id=correlation_id)
    found = []
    try:
        with working("scanner", "ANALYSING", f"Scanning {len(syms)} US stocks ({prov.name})", correlation_id):
            frames = prov.daily(sorted(set(syms) | {"SPY"}), int(crit["lookback_days"]))
            spy = frames.get("SPY")
            reg = None
            if spy is not None and crit.get("regime_filter", True):
                reg = spy.df.close > ind.sma(spy.df.close, 200)
            regime_on = bool(reg.iloc[-1]) if reg is not None and len(reg) else None
            fresh = [md.freshness(fr) for fr in frames.values()]
            freshness = max(set(fresh), key=fresh.count) if fresh else "missing"
            for sym in syms:
                fr = frames.get(sym)
                if fr is None or len(fr.df) < 210:
                    continue
                df = fr.df
                f = ind.features(df, spy.df.close if spy is not None else None)
                r = f.iloc[-1]
                if not (r.close >= crit["min_price"] and (r.dollar_vol20 or 0) >= crit["min_avg_dollar_volume"]):
                    continue
                hits = [s for s in crit["setups"] if s in S.SETUPS and bool(S.signals(f.iloc[-2:], s, reg).iloc[-1])]
                custom = crit.get("filters") or {}
                if custom:
                    ok = all(_pass(r, k, v) for k, v in custom.items())
                    if ok and not hits:
                        hits = ["custom"]
                    elif not ok:
                        hits = []
                for setup in hits:
                    found.append(_record(scan_id, sym, fr, df, f, setup, correlation_id))
            found.sort(key=lambda o: (o["confidence"] or 0, o["rr"] or 0), reverse=True)
            found = found[: int(crit["max_results"])]
            for o in found:
                db.x("""INSERT OR REPLACE INTO opportunities(id,scan_id,ts,symbol,company,setup,price,change_pct,volume,entry,stop,
                        targets,rr,confidence,confidence_n,evidence,indicators,status,data_asof,provider)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (o["id"], scan_id, o["ts"], o["symbol"], o["company"], o["setup"], o["price"], o["change_pct"],
                      o["volume"], o["entry"], o["stop"], db.j(o["targets"]), o["rr"], o["confidence"], o["confidence_n"],
                      db.j(o["evidence"]), db.j(o["indicators"]), "new", o["data_asof"], o["provider"]))
                publish(E.OPPORTUNITY_IDENTIFIED, "scanner", {k: o[k] for k in ("id", "symbol", "setup", "price", "confidence", "rr")},
                        correlation_id=correlation_id)
        db.x("UPDATE scans SET finished=?, found=?, status='done', freshness=? WHERE id=?",
             (time.time(), len(found), freshness, scan_id))
        res = {"scan_id": scan_id, "found": len(found), "freshness": freshness, "regime_on": regime_on,
               "provider": prov.name, "opportunities": found}
        publish(E.SCAN_COMPLETED, "scanner", {k: res[k] for k in ("scan_id", "found", "freshness", "regime_on", "provider")},
                correlation_id=correlation_id)
        if freshness != "fresh":
            publish(E.MARKET_DATA_STALE, "scanner", {"provider": prov.name, "freshness": freshness,
                                                     "note": "scan ran for research; trading is blocked on this data"})
        return res
    except Exception as e:
        db.x("UPDATE scans SET finished=?, status='error', error=? WHERE id=?", (time.time(), str(e)[:300], scan_id))
        publish(E.SCAN_COMPLETED, "scanner", {"scan_id": scan_id, "error": str(e)[:200]}, correlation_id=correlation_id)
        raise


def _pass(r, key, val) -> bool:
    if key == "above_sma200":
        return bool(r.close > r.sma200) == bool(val)
    if key in FILTERS:
        col, op = FILTERS[key]
        v = r.get(col)
        if v is None or not np.isfinite(v):
            return False
        v = v * 100 if col == "ret1" else v
        return v >= val if op == ">=" else v <= val
    return True


def _record(scan_id, sym, fr, df, f, setup, corr) -> dict:
    r = f.iloc[-1]
    obs = observations(df, f)
    if setup == "custom":
        pl = {"entry": round(float(r.close), 2), "stop": round(float(r.close - 2 * r.atr14), 2),
              "risk_per_share": float(2 * r.atr14), "targets": [], "rr": None, "max_days": None}
        conf = {"confidence": None, "n": 0, "note": "custom screen: no measured history"}
        label = "Custom screen match"
    else:
        pl = S.plan(r, setup)
        if obs.get("resistance") and setup != "pullback":
            pl["resistance"] = obs["resistance"]
        conf = calibrate.confidence(setup, S.score_bucket(r, setup))
        label = S.SETUPS[setup]["label"]
    oid = hashlib.sha1(f"{sym}|{setup}|{fr.asof}".encode()).hexdigest()[:16]
    evidence = {"setup": label, "observations": obs, "calibration": conf,
                "entry_rule": "Buy next session if price trades above the signal-day high with volume confirmation; "
                              "skip if it opens beyond the max chase or below the stop",
                "data": fr.meta(), "trigger": round(float(df.high.iloc[-1]), 2)}
    return {"id": oid, "scan_id": scan_id, "ts": time.time(), "symbol": sym, "company": md.company(sym),
            "sector": md.sector(sym), "setup": setup, "price": round(float(r.close), 2),
            "change_pct": round(float(r.ret1) * 100, 2) if np.isfinite(r.ret1) else None,
            "volume": float(df.volume.iloc[-1]), "entry": pl["entry"], "trigger": round(float(df.high.iloc[-1]), 2),
            "stop": pl["stop"], "targets": pl["targets"], "rr": pl["rr"], "confidence": conf.get("confidence"),
            "confidence_n": conf.get("n", 0), "evidence": evidence, "indicators": indicator_values(r),
            "data_asof": str(fr.asof), "provider": fr.provider, "freshness": md.freshness(fr)}


def latest(limit=50) -> list[dict]:
    rows = db.q("SELECT * FROM opportunities ORDER BY ts DESC LIMIT ?", (limit,))
    for r in rows:
        for k in ("targets", "evidence", "indicators"):
            r[k] = json.loads(r[k] or "null")
    return rows
