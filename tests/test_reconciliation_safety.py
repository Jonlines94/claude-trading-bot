"""Regression tests: every reconciliation discrepancy blocks new entries and disarms live trading;
a clean reconciliation restores eligibility but never re-arms."""
import copy

import pytest

from engine.broker.base import BrokerError, BrokerUnavailable, OrderIntent
from engine.broker.oms import OrderManager, client_order_id
from engine.broker.sim import SimBroker
from engine.core import db, events, settings


class LiveSim(SimBroker):
    """Simulated broker that presents itself as the live account (no network, no real money)."""
    mode = "live"


@pytest.fixture
def live(prices, request):
    from engine.core import db as _db
    _db.kv_set("live_eligibility", {"breakout": {"approved_by": "test", "approved": "now", "research": "test", "variant": "test"}})
    cfg = copy.deepcopy(settings.load())
    cfg["risk"]["live_capital_limit"] = 50_000
    b = LiveSim(cash=100_000)
    m = OrderManager(b, "live", price_source=lambda s: prices.get(s, {"price": None, "freshness": "missing"}), cfg=cfg)
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    prices["MSFT"] = {"price": 100.0, "freshness": "fresh"}
    assert m.reconcile("test")["ok"]
    m.arm_live("test", "ARM LIVE " + b.account().account_id[-4:])
    assert m.status()["live_armed"]
    return m


def buy(sym="AAPL", pid="p1", mode="live", purpose="entry"):
    return OrderIntent(symbol=sym, side="buy", qty=10, type="limit", limit_price=100, stop_loss=95, take_profit=110,
                       client_order_id=client_order_id(mode, pid), strategy="breakout", proposal_id=pid, purpose=purpose,
                       decision_price=100)


def blocked(m, pid):
    r = m.place(buy(pid=pid))
    return r["status"] == "risk_rejected" and "broker reconciled" in r["reasons"]


def test_position_mismatch_while_armed_blocks_and_disarms(live):
    live.broker.s["positions"]["XYZ"] = {"qty": 5.0, "avg": 10.0}        # appears at the broker, not from our fills
    rec = live.reconcile()
    assert not rec["ok"] and rec["broker_state"] == "blocked"
    assert any(b["kind"] == "position_mismatch" and b["symbol"] == "XYZ" for b in rec["breaks"])
    assert not live.status()["live_armed"]
    assert blocked(live, "p2")


def test_position_mismatch_detected_by_routine_sync(live):
    live.broker.s["positions"]["XYZ"] = {"qty": 5.0, "avg": 10.0}
    live.sync()
    assert live.broker_state == "blocked" and not live.status()["live_armed"]
    assert blocked(live, "p2b")


def test_unknown_broker_order_while_armed_blocks_and_disarms(live):
    outside = OrderIntent(symbol="MSFT", side="buy", qty=1, type="limit", limit_price=99, client_order_id="placed-elsewhere-01")
    live.broker.submit(outside)                                            # order placed outside the platform
    rec = live.reconcile()
    assert rec["broker_state"] == "blocked" and any(b["kind"] == "unknown_broker_order" for b in rec["breaks"])
    assert not live.status()["live_armed"] and blocked(live, "p3")


def test_broker_unavailable_while_armed_blocks_and_disarms(live):
    live.broker.offline = True
    with pytest.raises(BrokerUnavailable):
        live.sync()
    assert live.broker_state == "unavailable" and not live.status()["live_armed"]
    live.broker.offline = False
    assert blocked(live, "p4")                                             # reachable again is not enough


def test_uncertain_order_while_armed_blocks_and_disarms(live, monkeypatch):
    real = live.broker.submit

    def lost(it):
        real(it)
        raise BrokerUnavailable("timeout")
    monkeypatch.setattr(live.broker, "submit", lost)
    assert live.place(buy(pid="p5"))["status"] == "uncertain"
    assert live.broker_state == "uncertain" and not live.status()["live_armed"]
    monkeypatch.setattr(live.broker, "submit", real)
    assert blocked(live, "p6")


def test_reconciliation_failure_prevents_entries(live, monkeypatch):
    monkeypatch.setattr(live.broker, "open_orders", lambda: (_ for _ in ()).throw(RuntimeError("bad payload")))
    rec = live.reconcile()
    assert not rec["ok"] and rec["broker_state"] == "blocked" and rec["breaks"][0]["kind"] == "reconciliation_error"
    assert not live.status()["live_armed"] and blocked(live, "p7")


def test_clean_reconciliation_restores_eligibility_but_never_rearms(live):
    live.broker.offline = True
    with pytest.raises(BrokerUnavailable):
        live.sync()
    live.broker.offline = False
    rec = live.reconcile()
    assert rec["ok"] and live.broker_state == "ok"
    assert live.status()["live_armed"] is False                           # eligible, not armed
    r = live.place(buy(pid="p8"))
    assert r["status"] == "risk_rejected" and "live execution armed" in r["reasons"]
    live.arm_live("test", "ARM LIVE " + live.broker.account().account_id[-4:])   # explicit operator action
    assert live.place(buy(pid="p9"))["status"] == "accepted"


def test_arming_refused_while_differences_exist(live):
    live.broker.s["positions"]["XYZ"] = {"qty": 5.0, "avg": 10.0}
    with pytest.raises(PermissionError, match="reconciliation not clean"):
        live.arm_live("test", "ARM LIVE " + live.broker.account().account_id[-4:])
    assert not live.status()["live_armed"]


def test_capital_check_cannot_be_bypassed_by_purpose(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    it = buy(pid="m1", mode="simulated", purpose="manual").model_copy(update={"strategy": "no_such_strategy"})
    r = sim_oms.place(it)
    assert r["status"] == "capital_rejected"


def test_failed_cancellation_is_reported(sim_oms, prices, monkeypatch):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    sim_oms.place(buy(pid="c1", mode="simulated"))
    monkeypatch.setattr(sim_oms.broker, "cancel", lambda oid: (_ for _ in ()).throw(BrokerError("order is pending_replace")))
    res = sim_oms.set_kill(True, "test", "drill")
    assert res["cancelled_orders"] == 0 and len(res["cancel_failures"]) == 1
    assert "not performed" in res["liquidation"]
    types = [e["type"] for e in events.recent(100)]
    assert "ORDER_CANCEL_FAILED" in types and "KILL_SWITCH" in types
    assert db.one("SELECT COUNT(*) n FROM audit WHERE action='order_cancel_failed'")["n"] == 1


def test_kill_switch_does_not_sell_positions(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    sim_oms.place(buy(pid="k1", mode="simulated"))
    sim_oms.broker.process({"AAPL": {"open": 100, "high": 100.5, "low": 99.5, "close": 100}})
    sim_oms.sync()
    sim_oms.set_kill(True, "test")
    assert sim_oms.broker.positions()[0].qty == 10                          # position kept
    assert any(o.type == "stop" for o in sim_oms.broker.open_orders())     # protective stop kept


def test_order_state_changes_are_audited(sim_oms, prices):
    prices["AAPL"] = {"price": 100.0, "freshness": "fresh"}
    r = sim_oms.place(buy(pid="a1", mode="simulated"))
    sim_oms.broker.process({"AAPL": {"open": 100, "high": 100.5, "low": 99.5, "close": 100}})
    sim_oms.sync()
    acts = [a["action"] for a in db.q("SELECT action FROM audit WHERE target=?", (r["order"]["client_order_id"],))]
    assert "order_submit" in acts and acts.count("order_update") >= 2


def test_live_refuses_strategies_without_eligibility(live):
    from engine.core import db as _db
    _db.kv_set("live_eligibility", {})
    r = live.place(buy(pid="e1"))
    assert r["status"] == "risk_rejected" and "live-eligibility" in r["reasons"][0]
    r = live.place(buy(pid="e2").model_copy(update={"strategy": "manual", "purpose": "manual"}))
    assert r["status"] == "risk_rejected"                      # manual buys can't bypass it either


def test_eligibility_cannot_be_granted_from_a_failing_run():
    import json
    from pathlib import Path
    from engine.desk import strategies
    research = json.loads((Path(__file__).resolve().parents[1] / "data" / "strategy_research.json").read_text())
    with pytest.raises(ValueError, match="does not meet the criteria"):
        strategies.grant_live_eligibility("breakout", research, "test")
