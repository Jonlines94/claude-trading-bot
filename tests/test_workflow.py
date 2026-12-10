import json
import shutil
from pathlib import Path

import pytest

from engine.core import db, events
from engine.desk import pipeline
from engine.signals import calibrate

from .fakes import FakeProvider, series

REAL_CAL = Path(__file__).resolve().parents[1] / "data" / "calibration.json"


@pytest.fixture
def calibration():
    if not REAL_CAL.exists():
        pytest.skip("calibration.json not built")
    shutil.copy(REAL_CAL, calibrate.PATH)


def test_scanner_finds_pullback_with_measured_confidence(calibration):
    from engine.signals import scanner
    prov = FakeProvider({"SPY": series(seed=2), "TEST": series(end_shape="pullback", seed=3)})
    r = scanner.run(symbols=["TEST"], prov=prov)
    assert r["freshness"] == "fresh" and r["regime_on"] is True
    o = next(o for o in r["opportunities"] if o["setup"] == "pullback")
    assert o["confidence_n"] > 1000 and 0.4 < o["confidence"] < 0.7          # measured, with its sample size
    assert o["stop"] < o["price"] and o["targets"] and o["evidence"]["data"]["provider"] == "fake"
    assert {"rsi14", "macd", "bb_upper", "vwap20", "atr14", "vol_z"} <= set(o["indicators"])


def test_full_workflow_to_paper_execution_and_performance(calibration, sim_oms, prices):
    spy, tst = series(seed=2), series(end_shape="pullback", seed=3)
    prov = FakeProvider({"SPY": spy, "TEST": tst})
    trigger = float(tst.high.iloc[-1])
    q = {"price": round(trigger * 1.004, 2), "freshness": "fresh"}
    prices["TEST"] = q
    res = pipeline.run_cycle(sim_oms, prov=prov, symbols=["TEST"], quotes={"TEST": q})
    p = res["proposals"][0]
    assert p["status"] == "accepted", p
    types = [e["type"] for e in events.recent(500, correlation_id=res["correlation_id"])]
    for need in ("SCAN_STARTED", "OPPORTUNITY_IDENTIFIED", "SCAN_COMPLETED", "TRADE_PROPOSED", "RISK_APPROVED",
                 "CAPITAL_RESERVED", "ORDER_SUBMITTED", "ORDER_ACCEPTED"):
        assert need in types, need
    # nothing is "filled" until the broker fills it
    assert db.one("SELECT COUNT(*) n FROM fills")["n"] == 0
    sim_oms.broker.process({"TEST": {"open": q["price"], "high": q["price"] * 1.01, "low": q["price"] * 0.999, "close": q["price"]}})
    sim_oms.sync()
    assert db.one("SELECT qty FROM positions WHERE symbol='TEST'")["qty"] > 0
    runs = {r["agent"] for r in db.q("SELECT agent FROM agent_runs WHERE correlation_id=?", (res["correlation_id"],))}
    assert {"market", "technical", "news", "strategy", "planner", "performance"} <= runs
    from engine.core import agentstate
    assert all(a["state"] == "IDLE" for a in agentstate.snapshot() if a["agent"] in runs)   # states reflect finished work


def test_waiting_entry_then_triggered(calibration, sim_oms, prices):
    spy, tst = series(seed=2), series(end_shape="pullback", seed=3)
    prov = FakeProvider({"SPY": spy, "TEST": tst})
    low = {"price": round(float(tst.close.iloc[-1]) * 1.001, 2), "freshness": "fresh"}
    res = pipeline.run_cycle(sim_oms, prov=prov, symbols=["TEST"], quotes={"TEST": low})
    assert res["proposals"][0]["status"] == "waiting"
    hi = {"price": round(float(tst.high.iloc[-1]) * 1.003, 2), "freshness": "fresh"}
    prices["TEST"] = hi
    out = pipeline.check_entries(sim_oms, quotes={"TEST": hi})
    assert out and out[0]["status"] == "accepted"


def test_stale_data_workflow_blocks_trade(calibration, sim_oms, prices):
    spy, tst = series(seed=2), series(end_shape="pullback", seed=3)
    prov = FakeProvider({"SPY": spy, "TEST": tst})
    q = {"price": round(float(tst.high.iloc[-1]) * 1.004, 2), "freshness": "stale"}
    prices["TEST"] = q
    res = pipeline.run_cycle(sim_oms, prov=prov, symbols=["TEST"], quotes={"TEST": q})
    assert res["proposals"][0]["status"] in ("waiting", "risk_rejected")
    assert not sim_oms.broker.open_orders()


def test_llm_cannot_reach_broker():
    """Agents only return Out schemas; none of them hold a broker or call submit."""
    import inspect
    from engine.desk import agents
    src = inspect.getsource(agents)
    for forbidden in ("OrderManager", ".place(", "AlpacaBroker", "SimBroker", "/v2/orders", "oms"):
        assert forbidden not in src, forbidden
