import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="hq-tests-"))
os.environ["DATA_DIR"] = str(_TMP)
os.environ.setdefault("CONFIG", str(_TMP / "none.yaml"))
PAPER_RUN = os.environ.get("RUN_ALPACA_PAPER") == "1"
for k in list(os.environ):
    # live credentials are never visible to tests; paper keys only for the opt-in paper validation run
    if k.startswith("ALPACA_LIVE") or (k.startswith(("ALPACA_", "FMP_", "ANTHROPIC_")) and not PAPER_RUN):
        del os.environ[k]

import pytest


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("PLATFORM_DB", str(tmp_path / "platform.db"))
    from engine.broker import oms
    oms.KILL_FILE.unlink(missing_ok=True)
    yield
    oms.KILL_FILE.unlink(missing_ok=True)


@pytest.fixture
def prices():
    """Controllable price feed: {symbol: {price, freshness}}."""
    return {}


@pytest.fixture
def sim_oms(prices):
    from engine.broker.sim import SimBroker
    from engine.broker.oms import OrderManager
    from engine.core import settings
    b = SimBroker(cash=100_000, persist=True)
    m = OrderManager(b, "simulated", price_source=lambda s: prices.get(s, {"price": None, "freshness": "missing"}),
                     cfg=settings.load())
    m.reconcile("test")
    return m
