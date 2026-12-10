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
