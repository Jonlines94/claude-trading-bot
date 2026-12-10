"""Market data layer: provider adapters behind one interface, every result carrying its provenance
(provider, feed, timeframe, instrument, currency, as-of time, fetch time) and a freshness verdict.
Trading code asks `tradeable(frame)`; stale or missing data blocks orders.

Providers
* AlpacaData — Alpaca Market Data API v2. The free plan gives real-time data from the IEX venue
  only (a small share of US volume) and 15-minute-delayed consolidated (SIP) data; real-time SIP needs
  the paid plan. The feed is recorded on every frame, so IEX-only or delayed data is never shown as
  consolidated real-time.
* LocalEOD — the survivorship-bias-free S&P 500 daily dataset already used for research
  (data/stocks/prices.parquet). End-of-day only; used for research, backtests and when no
  live provider is configured.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from . import calendar as cal

REF = Path(__file__).resolve().parents[2] / "data" / "ref" / "sp500_constituents.csv"


class DataError(RuntimeError):
    pass


@dataclass
class Frame:
    symbol: str
    df: pd.DataFrame                     # UTC index; open high low close volume
    provider: str
    feed: str
    timeframe: str                       # "1Day" | "1Min" ...
    currency: str = "USD"
    fetched: float = field(default_factory=time.time)
    delayed_minutes: int = 0

    @property
    def asof(self) -> pd.Timestamp | None:
        return self.df.index[-1] if len(self.df) else None

    def meta(self, now: datetime | None = None) -> dict:
        return {"symbol": self.symbol, "provider": self.provider, "feed": self.feed, "timeframe": self.timeframe,
                "currency": self.currency, "asof": self.asof.isoformat() if self.asof is not None else None,
                "fetched": datetime.fromtimestamp(self.fetched, timezone.utc).isoformat(),
                "delayed_minutes": self.delayed_minutes, "freshness": freshness(self, now)}


def freshness(fr: Frame, now: datetime | None = None, max_sessions: int = 1, max_intraday_sec: int = 120) -> str:
    """'fresh' | 'delayed' | 'stale' | 'missing'.
    Daily bars are fresh when they include the last completed session (within `max_sessions`).
    Intraday bars are fresh during the regular session only if the latest bar is recent enough."""
    if fr is None or fr.df is None or not len(fr.df):
        return "missing"
    now = now or datetime.now(timezone.utc)
    if fr.timeframe == "1Day":
        need = cal.last_completed_session(now)
        d = fr.asof.tz_convert("UTC").date() if fr.asof.tzinfo else fr.asof.date()   # daily bars are labelled by session date
        ok_day = need
        for _ in range(max_sessions - 1):
            ok_day = cal.prev_trading_day(ok_day)
        return "fresh" if d >= ok_day else "stale"
    age = (now - fr.asof.to_pydatetime()).total_seconds()
    if cal.session(now)["state"] != "regular":
        return "fresh" if age < 20 * 3600 else "stale"
    if fr.delayed_minutes:
        return "delayed" if age <= fr.delayed_minutes * 60 + max_intraday_sec else "stale"
    return "fresh" if age <= max_intraday_sec else "stale"


# ---------------------------------------------------------------- health bookkeeping
class Health:
    def __init__(self):
        self.lock = threading.Lock()
        self.s: dict[str, dict] = {}

    def ok(self, name, latency):
        with self.lock:
            h = self.s.setdefault(name, {"failures": 0})
            h.update(last_ok=time.time(), latency_ms=round(latency * 1000), failures=0, status="healthy")

    def fail(self, name, err):
        with self.lock:
            h = self.s.setdefault(name, {"failures": 0})
            h["failures"] += 1
            h.update(last_error=str(err)[:300], last_error_ts=time.time(),
                     status="offline" if h["failures"] >= 3 else "degraded")

    def get(self):
        with self.lock:
            return {k: dict(v) for k, v in self.s.items()}


HEALTH = Health()


# ---------------------------------------------------------------- reference data
_ref_cache = None


def reference() -> pd.DataFrame:
    global _ref_cache
    if _ref_cache is None:
        r = pd.read_csv(REF) if REF.exists() else pd.DataFrame(columns=["Symbol", "Security", "GICS Sector", "CIK"])
        r = r.rename(columns={"Symbol": "symbol", "Security": "company", "GICS Sector": "sector",
                              "GICS Sub-Industry": "industry", "CIK": "cik"})
        r["symbol"] = r["symbol"].str.replace(".", "-", regex=False)
        _ref_cache = r.set_index("symbol")
    return _ref_cache


def company(sym: str) -> str:
    r = reference()
    return str(r.loc[sym, "company"]) if sym in r.index else sym


def sector(sym: str) -> str:
    r = reference()
    return str(r.loc[sym, "sector"]) if sym in r.index else "Unknown"


# ---------------------------------------------------------------- providers
class Provider:
    name = "base"

    def daily(self, symbols: list[str], days: int = 400) -> dict[str, Frame]:
        raise NotImplementedError

    def latest(self, symbols: list[str]) -> dict[str, dict]:
        raise NotImplementedError

    def status(self) -> dict:
        return {"provider": self.name, **HEALTH.get().get(self.name, {"status": "unknown"})}


class LocalEOD(Provider):
    """Daily bars from the research dataset. Clearly end-of-day; never presented as live."""
    name = "local-eod"
    source = "github.com/Johnbrick123/sp500-data (split/dividend adjusted, point-in-time S&P 500 membership)"
    _lock = threading.Lock()
    _uni = None

    def _load(self):
        with self._lock:
            if LocalEOD._uni is None:
                from .. import stocks
                t0 = time.time()
                uni, _ = stocks.load(start=(pd.Timestamp.now() - pd.Timedelta(days=900)).strftime("%Y-%m-%d"))
                LocalEOD._uni = uni
                HEALTH.ok(self.name, time.time() - t0)
        return LocalEOD._uni

    def members(self) -> list[str]:
        from .. import stocks
        m = pd.read_parquet(stocks.STOCK_DIR / "membership_intervals.parquet")
        return sorted(set(m[m.end.isna()].ticker) & set(self._load()))

    def daily(self, symbols, days=400):
        try:
            uni = self._load()
        except Exception as e:
            HEALTH.fail(self.name, e)
            raise DataError(f"local dataset unavailable: {e}")
        out = {}
        for s in symbols:
            d = uni.get(s)
            if d is not None and len(d):
                out[s] = Frame(s, d[["open", "high", "low", "close", "volume"]].iloc[-days:], self.name, "eod", "1Day")
        return out

    def latest(self, symbols):
        fr = self.daily(symbols, 2)
        return {s: {"price": float(f.df.close.iloc[-1]), "ts": f.asof.isoformat(), "provider": self.name,
                    "feed": "eod", "freshness": freshness(f)} for s, f in fr.items()}


class AlpacaData(Provider):
    name = "alpaca"
    BASE = "https://data.alpaca.markets"

    def __init__(self, key=None, secret=None, feed="iex", session=None):
        self.key = key or os.environ.get("ALPACA_DATA_KEY_ID") or os.environ.get("ALPACA_PAPER_KEY_ID")
        self.secret = secret or os.environ.get("ALPACA_DATA_SECRET_KEY") or os.environ.get("ALPACA_PAPER_SECRET_KEY")
        self.feed = feed
        self.http = session or requests.Session()

    @property
    def configured(self) -> bool:
        return bool(self.key and self.secret)

    def _get(self, path, params):
        if not self.configured:
            raise DataError("Alpaca data credentials not configured (ALPACA_DATA_KEY_ID / ALPACA_DATA_SECRET_KEY)")
        t0 = time.time()
        try:
            r = self.http.get(self.BASE + path, params=params, timeout=20,
                              headers={"APCA-API-KEY-ID": self.key, "APCA-API-SECRET-KEY": self.secret})
        except requests.RequestException as e:
            HEALTH.fail(self.name, e)
            raise DataError(f"Alpaca data unreachable: {type(e).__name__}")
        if r.status_code == 429:
            HEALTH.fail(self.name, "rate limited")
            raise DataError("Alpaca data rate limit hit")
        if r.status_code >= 400:
            HEALTH.fail(self.name, f"HTTP {r.status_code}")
            raise DataError(f"Alpaca data HTTP {r.status_code}: {r.text[:200]}")
        HEALTH.ok(self.name, time.time() - t0)
        return r.json()

    def daily(self, symbols, days=400):
        start = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=int(days * 1.5) + 10)).strftime("%Y-%m-%d")
        rows: dict[str, list] = {}
        for i in range(0, len(symbols), 100):
            params = {"symbols": ",".join(symbols[i:i + 100]), "timeframe": "1Day", "start": start,
                      "adjustment": "all", "feed": "sip" if self.feed == "delayed_sip" else self.feed, "limit": 10000}
            while True:
                js = self._get("/v2/stocks/bars", params)
                for s, bars in (js.get("bars") or {}).items():
                    rows.setdefault(s, []).extend(bars)
                tok = js.get("next_page_token")
                if not tok:
                    break
                params["page_token"] = tok
        out = {}
        for s, bars in rows.items():
            df = pd.DataFrame(bars)
            df.index = pd.to_datetime(df.t, utc=True)
            df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
            out[s] = Frame(s, df[["open", "high", "low", "close", "volume"]].astype(float).iloc[-days:],
                           self.name, self.feed, "1Day", delayed_minutes=15 if self.feed == "delayed_sip" else 0)
        return out

    def latest(self, symbols):
        out = {}
        for i in range(0, len(symbols), 200):
            feed = "sip" if self.feed == "delayed_sip" else self.feed
            js = self._get("/v2/stocks/trades/latest", {"symbols": ",".join(symbols[i:i + 200]), "feed": feed})
            for s, t in (js.get("trades") or {}).items():
                ts = pd.Timestamp(t["t"])
                fr = Frame(s, pd.DataFrame({"close": [t["p"]]}, index=[ts]), self.name, self.feed, "trade",
                           delayed_minutes=15 if self.feed == "delayed_sip" else 0)
                out[s] = {"price": float(t["p"]), "ts": ts.isoformat(), "provider": self.name, "feed": self.feed,
                          "freshness": freshness(fr)}
        return out

    def news(self, symbols: list[str] | None = None, limit: int = 50, start: str | None = None) -> list[dict]:
        params = {"limit": min(limit, 50), "sort": "desc"}
        if symbols:
            params["symbols"] = ",".join(symbols)
        if start:
            params["start"] = start
        return (self._get("/v1beta1/news", params) or {}).get("news", [])


def provider(cfg: dict | None = None) -> Provider:
    from ..core import settings
    cfg = cfg or settings.load()
    want = cfg["data"]["provider"]
    a = AlpacaData(feed=cfg["data"]["alpaca_feed"])
    if want == "alpaca" or (want == "auto" and a.configured):
        return a
    return LocalEOD()


def universe(cfg: dict | None = None) -> list[str]:
    from ..core import settings
    cfg = cfg or settings.load()
    if cfg["universe"] == "watchlist" and cfg["watchlist"]:
        return [s.upper() for s in cfg["watchlist"]]
    try:
        return LocalEOD().members()
    except Exception:
        return sorted(reference().index)


def tradeable(fr: Frame | None, cfg: dict | None = None) -> tuple[bool, str]:
    from ..core import settings
    cfg = cfg or settings.load()
    if fr is None:
        return False, "missing"
    f = freshness(fr, max_sessions=cfg["data"]["max_daily_age_sessions"], max_intraday_sec=cfg["data"]["max_intraday_age_sec"])
    last = fr.df["close"].iloc[-1] if len(fr.df) else np.nan
    if f == "fresh" and np.isfinite(last) and last > 0:
        return True, f
    return False, f if f != "fresh" else "invalid price"
