import pytest

from engine.broker.base import BrokerUnavailable, OrderIntent
from engine.broker.oms import client_order_id
from engine.core import db, events


def intent(sym="AAPL", qty=500, px=100.0, stop=95.0, tp=110.0, pid="p1", **kw):
    return OrderIntent(symbol=sym, side="buy", qty=qty, type="limit", limit_price=px, stop_loss=stop, take_profit=tp,
                       client_order_id=client_order_id("simulated", pid), strategy="breakout", proposal_id=pid,
                       decision_price=px, **kw)


def test_paper_flow_fill_position_and_performance(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    r = sim_oms.place(intent())
    assert r["status"] == "accepted"
    # risk allows 200 (1% of 100k / $5), the 10% position cap allows 100 → 100, not the 500 asked
    assert r["order"]["qty"] == 100
    # accepted is not filled
    assert db.one("SELECT COUNT(*) n FROM fills")["n"] == 0
    sim_oms.broker.process({"AAPL": {"open": 99.5, "high": 101, "low": 99, "close": 100.5}})
    sim_oms.sync()
    row = db.one("SELECT * FROM orders WHERE client_order_id=?", (r["order"]["client_order_id"],))
    assert row["status"] == "filled" and row["filled_qty"] == 100
    assert db.one("SELECT qty FROM positions WHERE symbol='AAPL'")["qty"] == 100
    # protective stop leg exists at the broker
    assert any(o.type == "stop" for o in sim_oms.broker.open_orders())
    # stop is hit → position closed, trade recorded from fills
    sim_oms.broker.process({"AAPL": {"open": 96, "high": 96, "low": 94, "close": 94.5}})
    sim_oms.sync()
    from engine.desk import performance
    t = db.q("SELECT * FROM trades WHERE mode='simulated'")
    assert len(t) == 1 and t[0]["pnl"] < 0 and t[0]["r_multiple"] == pytest.approx(-1.0, abs=0.12)
    m = performance.metrics("simulated")
    assert m["trades"] == 1 and m["win_rate"] == 0
    types = [e["type"] for e in events.recent(200)]
    for need in ("RISK_APPROVED", "ORDER_SUBMITTED", "ORDER_ACCEPTED", "ORDER_FILLED", "POSITION_UPDATED", "TRADE_CLOSED"):
        assert need in types


def test_duplicate_order_prevented(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    assert sim_oms.place(intent())["status"] == "accepted"
    assert sim_oms.place(intent())["status"] == "duplicate"
    assert len(sim_oms.broker.open_orders()) == 1


def test_stale_data_blocks_trade(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "stale"}
    r = sim_oms.place(intent())
    assert r["status"] == "risk_rejected" and "fresh market price" in r["reasons"]
    assert not sim_oms.broker.open_orders()


def test_risk_limit_breach_blocks_trade(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    r = sim_oms.place(intent(stop=None, tp=None))
    assert r["status"] == "risk_rejected" and "protective stop present" in r["reasons"]
    r = sim_oms.place(intent(px=100, stop=95, tp=102, pid="p2"))        # reward/risk 0.4 < 1.5
    assert r["status"] == "risk_rejected" and "reward/risk" in r["reasons"]


def test_kill_switch_blocks_entries(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    sim_oms.set_kill(True, "test")
    r = sim_oms.place(intent())
    assert r["status"] == "risk_rejected" and "kill switch off" in r["reasons"]


def test_broker_unavailable_suspends_execution(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    sim_oms.broker.offline = True
    r = sim_oms.place(intent())
    assert r["status"] == "risk_rejected"
    assert sim_oms.broker_state == "unavailable"
    sim_oms.broker.offline = False
    r = sim_oms.place(intent(pid="p3"))
    assert r["status"] == "risk_rejected" and "broker state known" in r["reasons"]   # still blocked
    assert sim_oms.reconcile()["broker_state"] == "ok"
    assert sim_oms.place(intent(pid="p4"))["status"] == "accepted"


def test_uncertain_submit_then_reconcile(sim_oms, prices, monkeypatch):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    real = sim_oms.broker.submit

    def lost_reply(it):                 # order reaches the broker but the reply is lost
        real(it)
        raise BrokerUnavailable("timeout")
    monkeypatch.setattr(sim_oms.broker, "submit", lost_reply)
    r = sim_oms.place(intent())
    assert r["status"] == "uncertain" and sim_oms.broker_state == "uncertain"
    monkeypatch.setattr(sim_oms.broker, "submit", real)
    assert sim_oms.place(intent(pid="p9"))["status"] == "risk_rejected"      # suspended
    rec = sim_oms.reconcile()
    row = db.one("SELECT status FROM orders WHERE proposal_id='p1'")
    assert row["status"] == "accepted" and rec["broker_state"] == "ok"
    assert len(sim_oms.broker.open_orders()) == 1                             # still exactly one order


def test_partial_fill(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    sim_oms.broker.partial_ratio = 0.5
    r = sim_oms.place(intent())
    sim_oms.broker.process({"AAPL": {"open": 99.8, "high": 100.2, "low": 99.5, "close": 100}})
    sim_oms.sync()
    row = db.one("SELECT status, filled_qty FROM orders WHERE client_order_id=?", (r["order"]["client_order_id"],))
    assert row["status"] == "partially_filled" and row["filled_qty"] == 50
    assert "ORDER_PARTIALLY_FILLED" in [e["type"] for e in events.recent(100)]


def test_restart_reconciles_positions(sim_oms, prices):
    from engine.broker.oms import OrderManager
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    sim_oms.place(intent())
    sim_oms.broker.process({"AAPL": {"open": 100, "high": 100.5, "low": 99.5, "close": 100}})
    db.x("DELETE FROM positions")                                    # local state lost
    m2 = OrderManager(sim_oms.broker, "simulated", price_source=sim_oms.price_source, cfg=sim_oms.cfg)
    assert m2.broker_state == "uncertain" and not m2.live_armed     # restart: uncertain, never armed
    rec = m2.reconcile()
    assert rec["ok"] and db.one("SELECT qty FROM positions WHERE symbol='AAPL'")["qty"] == 100


def test_exit_cannot_oversell(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    it = OrderIntent(symbol="AAPL", side="sell", qty=10, type="limit", limit_price=100, client_order_id="hq-s-exit-000000001",
                     purpose="exit")
    r = sim_oms.place(it)
    assert r["status"] == "risk_rejected" and "sell no more than held" in r["reasons"]


def test_intent_schema_rejects_bad_input():
    with pytest.raises(Exception):
        OrderIntent(symbol="AAPL; DROP", side="buy", qty=1, limit_price=1, client_order_id="abcdefgh1")
    with pytest.raises(Exception):
        OrderIntent(symbol="AAPL", side="buy", qty=1, limit_price=10, stop_loss=11, client_order_id="abcdefgh1")
    with pytest.raises(Exception):
        OrderIntent(symbol="AAPL", side="buy", qty=1, type="limit", client_order_id="abcdefgh1", extra_field=1)
