"""News intelligence: collects news and SEC filings, links them to tickers, and labels each item
bullish / bearish / neutral with a transparent word-list score (the matched words are stored), so a
label can always be checked. News informs; it never triggers a trade on its own.

Sources
* Alpaca news API (Benzinga feed) — needs Alpaca data keys.
* SEC EDGAR submissions API — free; SEC requires a descriptive User-Agent with contact e-mail
  (SEC_USER_AGENT). Filings carry their form type (8-K, 10-Q, 10-K, 4 …) and the original link.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from datetime import datetime, timezone

import requests

from ..core import db
from ..core.agentstate import working
from ..core.events import E, publish
from ..market import data as md

POS = {"beats", "beat", "raises", "raised", "upgrade", "upgraded", "record", "surges", "soars", "jumps", "approval", "approved",
       "buyback", "repurchase", "outperform", "growth", "profit", "wins", "awarded", "expands", "strong", "exceeds", "tops"}
NEG = {"misses", "miss", "cuts", "cut", "downgrade", "downgraded", "plunges", "falls", "drops", "lawsuit", "probe", "investigation",
       "recall", "bankruptcy", "fraud", "delist", "layoffs", "warning", "weak", "loss", "halt", "subpoena", "resigns", "lowers", "slumps"}
FORMS = {"8-K": "Material event", "10-Q": "Quarterly report", "10-K": "Annual report", "4": "Insider transaction",
         "S-1": "Registration", "SC 13D": "Activist stake", "13F-HR": "Institutional holdings", "DEF 14A": "Proxy"}


def score(text: str) -> tuple[str, float, list[str]]:
    words = re.findall(r"[a-z']+", (text or "").lower())
    p = [w for w in words if w in POS]
    n = [w for w in words if w in NEG]
    s = (len(p) - len(n)) / max(1, len(p) + len(n))
    return ("bullish" if s > 0.2 else "bearish" if s < -0.2 else "neutral"), round(s, 3), p + n


def _store(item: dict, watch: set[str]) -> bool:
    if db.one("SELECT 1 FROM news WHERE id=?", (item["id"],)):
        return False
    db.x("""INSERT INTO news(id,provider,published,headline,summary,url,source,tickers,sentiment,score,kind,fetched)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
         (item["id"], item["provider"], item["published"], item["headline"], item.get("summary"), item.get("url"), item.get("source"),
          db.j(item["tickers"]), item["sentiment"], item["score"], item["kind"], time.time()))
    hit = sorted(set(item["tickers"]) & watch)
    if hit:
        publish(E.NEWS_ALERT_RECEIVED, "news", {"tickers": hit, "headline": item["headline"], "sentiment": item["sentiment"],
                                               "source": item.get("source"), "url": item.get("url"), "kind": item["kind"],
                                               "published": item["published"]})
    return True


def fetch_alpaca(symbols: list[str] | None, watch: set[str]) -> int:
    a = md.AlpacaData()
    if not a.configured:
        raise md.DataError("Alpaca news needs ALPACA_DATA_KEY_ID / ALPACA_DATA_SECRET_KEY")
    n = 0
    for it in a.news(symbols[:50] if symbols else None, limit=50):
        sent, sc, words = score(f"{it.get('headline', '')} {it.get('summary', '')}")
        n += _store({"id": f"alpaca:{it['id']}", "provider": "alpaca/benzinga", "headline": it.get("headline"),
                     "summary": it.get("summary"), "url": it.get("url"), "source": it.get("source") or it.get("author"),
                     "published": datetime.fromisoformat(it["created_at"].replace("Z", "+00:00")).timestamp(),
                     "tickers": it.get("symbols") or [], "sentiment": sent, "score": sc, "kind": "news"}, watch)
    return n


def fetch_sec(symbols: list[str], watch: set[str], per_symbol: int = 10) -> int:
    ua = os.environ.get("SEC_USER_AGENT")
    if not ua or "@" not in ua:
        raise md.DataError("SEC EDGAR needs SEC_USER_AGENT like 'Your Name your@email.com'")
    ref = md.reference()
    n = 0
    for s in symbols:
        if s not in ref.index or not str(ref.loc[s, "cik"]).strip():
            continue
        cik = f"{int(ref.loc[s, 'cik']):010d}"
        r = requests.get(f"https://data.sec.gov/submissions/CIK{cik}.json", headers={"User-Agent": ua}, timeout=20)
        time.sleep(0.12)                              # SEC fair-access: ≤10 requests/second
        if r.status_code != 200:
            continue
        rec = r.json().get("filings", {}).get("recent", {})
        for form, acc, date, doc in list(zip(rec.get("form", []), rec.get("accessionNumber", []), rec.get("filingDate", []),
                                             rec.get("primaryDocument", [])))[:per_symbol]:
            if form not in FORMS:
                continue
            url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/{doc}"
            n += _store({"id": f"sec:{acc}", "provider": "sec-edgar", "headline": f"{s} filed {form} ({FORMS[form]})",
                         "summary": None, "url": url, "source": "SEC EDGAR",
                         "published": datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp(),
                         "tickers": [s], "sentiment": "neutral", "score": 0.0, "kind": f"filing:{form}"}, watch)
    return n


def refresh(symbols: list[str], watch: set[str]) -> dict:
    out = {}
    with working("news", "RESEARCHING", f"Collecting news and filings for {len(symbols)} tickers"):
        for name, fn in (("alpaca", lambda: fetch_alpaca(symbols, watch)), ("sec", lambda: fetch_sec(symbols[:40], watch))):
            try:
                out[name] = {"status": "ok", "new": fn()}
            except Exception as e:
                out[name] = {"status": "unavailable", "error": str(e)[:200]}
    return out


def latest(symbol: str | None = None, limit=100) -> list[dict]:
    import json
    if symbol:
        rows = db.q("SELECT * FROM news WHERE tickers LIKE ? ORDER BY published DESC LIMIT ?", (f'%"{symbol}"%', limit))
    else:
        rows = db.q("SELECT * FROM news ORDER BY published DESC LIMIT ?", (limit,))
    for r in rows:
        r["tickers"] = json.loads(r["tickers"] or "[]")
    return rows
