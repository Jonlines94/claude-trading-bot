"""Real Alpaca PAPER account validation (opt-in).

Runs only with RUN_ALPACA_PAPER=1 and ALPACA_PAPER_KEY_ID / ALPACA_PAPER_SECRET_KEY set:
    RUN_ALPACA_PAPER=1 python -m pytest -v tests/integration
or  python cli.py hq paper-validate

Safety: the broker is constructed in 'paper' mode, the endpoint is asserted to be paper-api, live keys are
removed from the environment by conftest, and every order is for 1 share. Orders that could fill are placed
only while the market is open; otherwise limit orders are placed far from the market and cancelled.
"""
import os
import time
import uuid

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_ALPACA_PAPER") != "1" or not os.environ.get("ALPACA_PAPER_KEY_ID"),
    reason="paper validation is opt-in: set RUN_ALPACA_PAPER=1 and ALPACA_PAPER_* keys")

SYM = os.environ.get("PAPER_TEST_SYMBOL", "SPY")


@pytest.fixture(scope="module")
def broker():
    from engine.broker.alpaca import AlpacaBroker
    b = AlpacaBroker("paper")
    assert "paper-api.alpaca.markets" in b.base, "refusing to run: not the paper endpoint"
    assert not any(k.startswith("ALPACA_LIVE") for k in os.environ), "refusing to run with live keys in the environment"
    return b


@pytest.fixture(scope="module")
def last_price():
    from engine.market.data import AlpacaData
    q = AlpacaData(feed=os.environ.get("ALPACA_FEED", "iex")).latest([SYM])
    assert SYM in q, "no market data returned"
    return q[SYM]


def cid(tag):
    return f"hq-val-{tag}-{uuid.uuid4().hex[:10]}"


def wait_status(broker, c, want, secs=20):
    for _ in range(secs * 2):
        o = broker.get_by_client_id(c)
        if o and o.status in want:
            return o
        time.sleep(0.5)
    return broker.get_by_client_id(c)


def test_authentication_account_and_buying_power(broker):
    a = broker.account()
    assert a.account_id and a.currency == "USD" and a.buying_power >= 0 and a.equity > 0
    assert not a.trading_blocked


def test_positions_and_clock(broker):
    assert isinstance(broker.positions(), list)
    c = broker.clock()
    assert "is_open" in c and "next_open" in c


def test_market_data(last_price):
    assert last_price["price"] > 0 and last_price["provider"] == "alpaca" and last_price["feed"]


def test_limit_order_accept_recover_and_cancel(broker, last_price):
    from engine.broker.base import OrderIntent
    c = cid("lim")
    it = OrderIntent(symbol=SYM, side="buy", qty=1, type="limit", tif="day",
                     limit_price=round(last_price["price"] * 0.7, 2), client_order_id=c)
    o = broker.submit(it)
    assert o.client_order_id == c and o.status in ("accepted", "submitted") and o.filled_qty == 0
    again = broker.submit(it)                                   # same client id: must return the same order
    assert again.broker_order_id == o.broker_order_id
    assert broker.get_by_client_id(c).broker_order_id == o.broker_order_id
    broker.cancel(o.broker_order_id)
    assert wait_status(broker, c, {"cancelled"}).status == "cancelled"


def test_bracket_order_accepted_then_cancelled(broker, last_price):
    from engine.broker.base import OrderIntent
    px = last_price["price"]
    c = cid("brk")
    o = broker.submit(OrderIntent(symbol=SYM, side="buy", qty=1, type="limit", tif="day", limit_price=round(px * 0.7, 2),
                                  stop_loss=round(px * 0.65, 2), take_profit=round(px * 0.8, 2), client_order_id=c))
    assert o.raw.get("order_class") == "bracket" and len(o.legs) == 2
    broker.cancel(o.broker_order_id)
    assert wait_status(broker, c, {"cancelled"}).status == "cancelled"


def test_market_order_fill_and_flatten(broker):
    from engine.broker.base import OrderIntent
    if not broker.clock().get("is_open"):
        pytest.skip("market closed: market-order fill validation needs regular hours")
    c = cid("mkt")
    broker.submit(OrderIntent(symbol=SYM, side="buy", qty=1, type="market", tif="day", client_order_id=c))
    o = wait_status(broker, c, {"filled"}, 30)
    assert o.status == "filled" and o.filled_qty == 1 and o.filled_avg_price > 0
    fills = [f for f in broker.fills() if f.broker_order_id == o.broker_order_id]
    assert sum(f.qty for f in fills) == 1                        # fill recorded by the broker's activity feed
    c2 = cid("flat")
    broker.submit(OrderIntent(symbol=SYM, side="sell", qty=1, type="market", tif="day", client_order_id=c2, purpose="exit"))
    assert wait_status(broker, c2, {"filled"}, 30).status == "filled"


def test_partial_fills_not_reproducible():
    pytest.skip("partial fills cannot be forced on Alpaca paper; covered by simulated-broker tests")


def test_reconciliation_and_restart_recovery(broker, tmp_path, monkeypatch):
    from engine.broker.oms import OrderManager
    m1 = OrderManager(broker, "paper", price_source=lambda s: {"price": None, "freshness": "missing"})
    r1 = m1.reconcile("paper-validation")
    # an account with positions opened outside the platform reports them as differences — that is correct behaviour
    assert r1["broker_state"] in ("ok", "blocked") and all("kind" in b for b in r1["breaks"])
    m2 = OrderManager(broker, "paper", price_source=m1.price_source)     # "restart"
    assert m2.broker_state == "uncertain" and not m2.live_armed
    r2 = m2.reconcile("paper-validation")
    assert r2["broker_state"] == r1["broker_state"]
