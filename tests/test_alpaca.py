"""Alpaca adapter against mocked HTTP responses (no network, no real orders)."""
import pytest
import requests

from engine.broker.alpaca import AlpacaBroker
from engine.broker.base import BrokerError, BrokerUnavailable, OrderIntent


class Resp:
    def __init__(self, code, js=None):
        self.status_code, self._js = code, js
        self.content = b"x" if js is not None else b""
        self.text = str(js)

    def json(self):
        return self._js


ORDER = {"id": "o1", "client_order_id": "hq-p-entry-abc12345", "symbol": "AAPL", "side": "buy", "qty": "10", "type": "limit",
         "status": "new", "filled_qty": "0", "filled_avg_price": None, "limit_price": "100", "legs": []}


class Sess:
    def __init__(self, script):
        self.script, self.calls = list(script), []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        r = self.script.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def it():
    return OrderIntent(symbol="AAPL", side="buy", qty=10, type="limit", limit_price=100, stop_loss=95, take_profit=110,
                       client_order_id="hq-p-entry-abc12345")


def test_paper_and_live_are_separate():
    assert "paper-api" in AlpacaBroker("paper", "k", "s").base and AlpacaBroker("live", "k", "s").base == "https://api.alpaca.markets"
    with pytest.raises(BrokerError):
        AlpacaBroker("paper").account()                 # no credentials → refused, no request made


def test_bracket_order_body_and_auth_headers():
    s = Sess([Resp(200, ORDER)])
    o = AlpacaBroker("paper", "KEY", "SECRET", session=s).submit(it())
    m, url, kw = s.calls[0]
    assert m == "POST" and url.endswith("/v2/orders")
    assert kw["json"]["order_class"] == "bracket" and kw["json"]["stop_loss"] == {"stop_price": "95.00"}
    assert kw["json"]["client_order_id"] == "hq-p-entry-abc12345" and kw["headers"]["APCA-API-KEY-ID"] == "KEY"
    assert o.status == "accepted" and o.filled_qty == 0          # accepted ≠ filled


def test_timeout_then_found_by_client_id_is_not_resubmitted(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    s = Sess([requests.Timeout(), Resp(200, ORDER)])
    o = AlpacaBroker("paper", "K", "S", session=s).submit(it())
    assert o.broker_order_id == "o1"
    assert [c[0] for c in s.calls] == ["POST", "GET"]             # looked up, never posted twice


def test_timeout_and_unknown_outcome_raises_unavailable(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    s = Sess([requests.ConnectionError(), requests.Timeout(), requests.Timeout(), requests.Timeout()])
    with pytest.raises(BrokerUnavailable):
        AlpacaBroker("paper", "K", "S", session=s).submit(it())
    assert [c[0] for c in s.calls].count("POST") == 1


def test_duplicate_client_order_id_returns_existing():
    s = Sess([Resp(422, {"message": "client_order_id must be unique"}), Resp(200, {**ORDER, "status": "partially_filled", "filled_qty": "4"})])
    o = AlpacaBroker("paper", "K", "S", session=s).submit(it())
    assert o.status == "partially_filled" and o.filled_qty == 4


def test_rejection_and_server_errors():
    with pytest.raises(BrokerError):
        AlpacaBroker("paper", "K", "S", session=Sess([Resp(403, {"message": "insufficient buying power"})])).submit(it())
    with pytest.raises(BrokerUnavailable):
        AlpacaBroker("paper", "K", "S", session=Sess([Resp(503, {})])).account()


# ---------------------------------------------------------------- fill pagination
def _fills(n, start=0):
    return [{"id": f"f{i:05d}", "order_id": "o1", "symbol": "AAPL", "side": "buy", "qty": "1", "price": "100.0",
             "transaction_time": f"2026-12-0{1 + i // 200}T15:{(i // 60) % 60:02d}:{i % 60:02d}Z"} for i in range(start, start + n)]


class PagedSess:
    """Fake activities endpoint: pages of 100 using page_token = last id; optional failures."""
    def __init__(self, items, fail_at=None, fail_times=0):
        self.items, self.calls, self.fail_at, self.fail_times = items, [], fail_at, fail_times

    def request(self, method, url, params=None, **kw):
        self.calls.append(dict(params or {}))
        tok = (params or {}).get("page_token")
        start = 0 if not tok else next(i for i, x in enumerate(self.items) if x["id"] == tok) + 1
        if self.fail_at is not None and start == self.fail_at and self.fail_times:
            self.fail_times -= 1
            raise requests.Timeout()
        return Resp(200, self.items[start:start + params["page_size"]])


def test_fills_paginate_beyond_100(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    s = PagedSess(_fills(357))
    got = AlpacaBroker("paper", "K", "S", session=s).fills()
    assert len(got) == 357 and len({f.id for f in got}) == 357
    assert len(s.calls) == 4 and s.calls[1]["page_token"] == "f00099"


def test_fills_exact_multiple_of_page_size(monkeypatch):
    s = PagedSess(_fills(200))
    assert len(AlpacaBroker("paper", "K", "S", session=s).fills()) == 200
    assert len(s.calls) == 3                       # last call returns an empty page


def test_fills_retry_transient_page_failure(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    s = PagedSess(_fills(250), fail_at=200, fail_times=2)
    assert len(AlpacaBroker("paper", "K", "S", session=s).fills()) == 250


def test_fills_never_truncate_on_persistent_failure(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda s: None)
    s = PagedSess(_fills(250), fail_at=100, fail_times=99)
    with pytest.raises(BrokerUnavailable):
        AlpacaBroker("paper", "K", "S", session=s).fills()


def test_outage_recovery_records_every_fill_once(monkeypatch):
    """OMS + Alpaca adapter: an outage mid-history leaves the cursor unchanged; the next sync recovers all fills, no duplicates."""
    monkeypatch.setattr("time.sleep", lambda s: None)
    from engine.broker.oms import OrderManager
    from engine.core import db as pdb
    items = _fills(430)
    b = AlpacaBroker("paper", "K", "S", session=PagedSess(items, fail_at=300, fail_times=99))
    m = OrderManager(b, "paper", price_source=lambda s: {"price": None, "freshness": "missing"})
    with pytest.raises(BrokerUnavailable):
        m._record_fills()
    assert pdb.kv_get("fill_cursor:paper:alpaca") is None          # cursor not advanced on a partial fetch
    b.http = PagedSess(items)
    m._record_fills()
    m._record_fills()                                                # repeated sync: no duplicates
    assert pdb.one("SELECT COUNT(*) n FROM fills WHERE mode='paper'")["n"] == 430
