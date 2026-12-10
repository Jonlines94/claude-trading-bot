"""Platform settings: defaults here, overridable in config.yaml under `platform:`, then by admin
changes stored in the database (audited). Credentials never live here: they come from the
environment only and are never returned by the API.
"""
from __future__ import annotations

import copy
import os
from pathlib import Path

import yaml

from . import db

DEFAULTS = {
    "timezone": "America/New_York",
    "currency": "USD",
    "universe": "sp500",            # sp500 | watchlist
    "watchlist": [],
    "data": {"provider": "auto",     # auto | alpaca | local
             "alpaca_feed": "iex",   # iex (free, real-time, IEX venue only) | sip (paid) | delayed_sip
             "max_daily_age_sessions": 1,
             "max_intraday_age_sec": 120},
    "execution": {"mode": "simulated",   # simulated | paper | live
                  "order_type": "limit", "limit_slippage_bps": 20, "tif": "day",
                  "commission_per_share": 0.0, "sim_slippage_bps": 5},
    "risk": {"risk_per_trade_pct": 1.0, "max_position_pct": 10.0, "max_positions": 10,
             "max_gross_exposure_pct": 100.0, "max_sector_pct": 30.0, "max_correlated": 3,
             "correlation_threshold": 0.8, "daily_loss_limit_pct": 3.0, "max_drawdown_pct": 25.0,
             "min_rr": 1.5, "max_price_deviation_pct": 3.0, "min_price": 5.0, "min_avg_dollar_volume": 20e6,
             "max_order_notional": 50000.0, "live_capital_limit": 0.0},
    "capital": {"allocations": {"ema_trend": 0.6, "breakout": 0.25, "pullback": 0.15}, "cash_buffer_pct": 2.0},
    "scanner": {"setups": ["ema_trend", "breakout", "pullback"], "min_price": 5.0,
                "min_avg_dollar_volume": 20e6, "lookback_days": 400, "max_results": 40,
                "regime_filter": True},
    "exits": {"trail_atr": 3.0, "partial_at_r": 2.0, "partial_fraction": 0.5, "time_stop_days": 60},
    "alerts": {"webhook_url_env": "ALERT_WEBHOOK_URL"},
    "ai": {"provider": "rules", "timeout_sec": 30},
}


def _deep(a: dict, b: dict) -> dict:
    out = copy.deepcopy(a)
    for k, v in (b or {}).items():
        out[k] = _deep(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load() -> dict:
    p = Path(os.environ.get("CONFIG", Path(__file__).resolve().parents[2] / "config.yaml"))
    base = DEFAULTS
    if p.exists():
        base = _deep(DEFAULTS, (yaml.safe_load(p.read_text()) or {}).get("platform") or {})
    try:
        base = _deep(base, db.kv_get("platform_overrides", {}) or {})
    except Exception:
        pass
    env_mode = os.environ.get("EXECUTION_MODE")
    if env_mode in ("simulated", "paper", "live"):
        base["execution"]["mode"] = env_mode
    return base


def set_override(path: str, value, actor: str) -> dict:
    """Admin change of one setting, e.g. ('risk.daily_loss_limit_pct', 2.0). Audited."""
    allowed_roots = {"risk", "capital", "scanner", "exits", "data", "execution", "universe", "watchlist", "ai"}
    root = path.split(".")[0]
    if root not in allowed_roots:
        raise ValueError(f"{root} cannot be changed here")
    if path == "execution.mode" and value == "live":
        raise ValueError("live mode is switched on by arming, not by settings")
    ov = db.kv_get("platform_overrides", {}) or {}
    cur = ov
    parts = path.split(".")
    for k in parts[:-1]:
        cur = cur.setdefault(k, {})
    old = cur.get(parts[-1])
    cur[parts[-1]] = value
    db.kv_set("platform_overrides", ov)
    db.audit(actor, "setting", path, {"old": old, "new": value})
    return load()


def credentials_present() -> dict:
    """Which credentials are configured — names only, never values."""
    names = ["ALPACA_PAPER_KEY_ID", "ALPACA_PAPER_SECRET_KEY", "ALPACA_LIVE_KEY_ID", "ALPACA_LIVE_SECRET_KEY",
             "ALPACA_DATA_KEY_ID", "ALPACA_DATA_SECRET_KEY", "FMP_API_KEY", "SEC_USER_AGENT", "ANTHROPIC_API_KEY",
             "OLLAMA_URL", "ALERT_WEBHOOK_URL", "SMTP_HOST"]
    return {n: bool(os.environ.get(n)) for n in names}
