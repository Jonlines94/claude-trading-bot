"""Congressional trading intelligence: public STOCK Act disclosures. These are reports filed up to 45
days (often later) after the trade. Every record keeps both dates and the disclosure delay, and the UI
always labels them as delayed disclosures, never as real-time activity.

Sources
* Financial Modeling Prep (FMP_API_KEY): Senate and House disclosure endpoints with tickers and
  amount ranges.
* House Clerk index (free, official): the yearly list of Periodic Transaction Report filings
  (member, filing date, link to the PDF). It does not include tickers — the PDF must be read for
  those — so these records are listed as filings without trade details.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import time
import zipfile
from datetime import date, datetime
from xml.etree import ElementTree

import requests

from ..core import db
from ..core.agentstate import working
from ..core.events import E, publish

FMP = "https://financialmodelingprep.com/stable"
NOTE = "Disclosed trades are reported up to 45+ days after they happen. This is not real-time trading activity."


def _amount(s: str | None) -> tuple[float | None, float | None]:
    nums = [float(x.replace(",", "")) for x in re.findall(r"[\d,]+", s or "") if x.replace(",", "")]
    return (nums[0], nums[1]) if len(nums) >= 2 else (nums[0], nums[0]) if nums else (None, None)


def _delay(tx: str | None, filed: str | None) -> int | None:
    try:
        return (date.fromisoformat(filed[:10]) - date.fromisoformat(tx[:10])).days
    except Exception:
        return None


def _store(r: dict, watch: set[str]) -> bool:
    if db.one("SELECT 1 FROM congress WHERE id=?", (r["id"],)):
        return False
    db.x("""INSERT INTO congress(id,provider,chamber,member,ticker,asset,tx_type,amount_low,amount_high,tx_date,filed_date,delay_days,url,fetched)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
         (r["id"], r["provider"], r["chamber"], r["member"], r.get("ticker"), r.get("asset"), r.get("tx_type"), r.get("amount_low"),
          r.get("amount_high"), r.get("tx_date"), r.get("filed_date"), r.get("delay_days"), r.get("url"), time.time()))
    if r.get("ticker") and r["ticker"] in watch:
        publish(E.CONGRESS_DISCLOSURE, "congress", {**{k: r.get(k) for k in ("member", "chamber", "ticker", "tx_type", "amount_low",
                                                                              "amount_high", "tx_date", "filed_date", "delay_days", "url")}, "note": NOTE})
    return True


def fetch_fmp(watch: set[str], pages: int = 2) -> int:
    key = os.environ.get("FMP_API_KEY")
    if not key:
        raise RuntimeError("FMP_API_KEY not set")
    n = 0
    for chamber, ep in (("Senate", "senate-latest"), ("House", "house-latest")):
        for page in range(pages):
            r = requests.get(f"{FMP}/{ep}", params={"page": page, "limit": 100, "apikey": key}, timeout=20)
            if r.status_code != 200:
                raise RuntimeError(f"FMP {ep} HTTP {r.status_code}")
            for x in r.json() or []:
                lo, hi = _amount(x.get("amount"))
                member = " ".join(filter(None, [x.get("firstName"), x.get("lastName")])) or x.get("office") or x.get("representative")
                tx, filed = x.get("transactionDate"), x.get("disclosureDate")
                rid = "fmp:" + hashlib.sha1(f"{chamber}|{member}|{x.get('symbol')}|{tx}|{x.get('type')}|{x.get('amount')}".encode()).hexdigest()[:20]
                n += _store({"id": rid, "provider": "fmp", "chamber": chamber, "member": member, "ticker": (x.get("symbol") or "").upper() or None,
                             "asset": x.get("assetDescription"), "tx_type": x.get("type"), "amount_low": lo, "amount_high": hi,
                             "tx_date": tx, "filed_date": filed, "delay_days": _delay(tx, filed), "url": x.get("link")}, watch)
    return n


def fetch_house_index(year: int | None = None) -> int:
    year = year or date.today().year
    r = requests.get(f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip", timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"House Clerk index HTTP {r.status_code}")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    xml = next(n for n in z.namelist() if n.endswith(".xml"))
    n = 0
    for m in ElementTree.fromstring(z.read(xml)).iter("Member"):
        g = {c.tag: (c.text or "").strip() for c in m}
        if g.get("FilingType") != "P":
            continue
        filed = datetime.strptime(g["FilingDate"], "%m/%d/%Y").date().isoformat() if g.get("FilingDate") else None
        doc = g.get("DocID")
        n += _store({"id": f"house-clerk:{doc}", "provider": "house-clerk", "chamber": "House",
                     "member": " ".join(filter(None, [g.get("Prefix"), g.get("First"), g.get("Last")])), "ticker": None,
                     "asset": "Periodic Transaction Report (details in PDF)", "tx_type": None, "filed_date": filed,
                     "url": f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc}.pdf"}, set())
    return n


def refresh(watch: set[str]) -> dict:
    out = {}
    with working("congress", "RESEARCHING", "Collecting congressional trade disclosures"):
        for name, fn in (("fmp", lambda: fetch_fmp(watch)), ("house-clerk", fetch_house_index)):
            try:
                out[name] = {"status": "ok", "new": fn()}
            except Exception as e:
                out[name] = {"status": "unavailable", "error": str(e)[:200]}
    return out


def latest(ticker: str | None = None, limit=200) -> list[dict]:
    if ticker:
        return db.q("SELECT * FROM congress WHERE ticker=? ORDER BY filed_date DESC LIMIT ?", (ticker, limit))
    return db.q("SELECT * FROM congress ORDER BY filed_date DESC LIMIT ?", (limit,))
