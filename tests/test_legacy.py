"""Regression: the original engines and Firm HQ stay intact behind the new login."""
import importlib

import pytest
from fastapi.testclient import TestClient


def test_original_engine_modules_import():
    for m in ("engine.strategy", "engine.backtest", "engine.validate", "engine.execution", "engine.multi", "engine.multi_live",
              "engine.stocks", "engine.t212", "engine.stock_live", "engine.registry", "engine.agents", "engine.firm.firm",
              "engine.firm.backoffice", "engine.firm.telemetry"):
        importlib.import_module(m)


def test_crypto_backtest_runs_on_synthetic_bars():
    """Run the original crypto backtester end to end on synthetic hourly bars."""
    import numpy as np
    import pandas as pd
    from engine import backtest, load_config
    n = 1500
    idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    c = 100 * np.exp(np.cumsum(np.random.default_rng(1).normal(0.0003, 0.006, n)))
    df = pd.DataFrame({"open": c, "high": c * 1.003, "low": c * 0.997, "close": c, "volume": 1000.0}, index=idx)
    spec = {"family": "ema_trend", "params": {"fast": 12, "slow": 48, "stop_atr": 2.0, "target_r": 3.0, "atr_period": 14,
                                               "risk_per_trade": 0.01, "max_hold_bars": 200}, "filters": {}}
    try:
        r = backtest.run(df, spec, load_config(), name="regression")
    except KeyError as e:
        pytest.fail(f"crypto backtest needs parameter {e}")
    assert r is not None


@pytest.fixture
def client():
    from engine.core import security
    from engine.desk import service
    service._SVC = service.Service(start_jobs=False)
    security.limiter.hits.clear()
    security.create_user("legacy_admin", "correct-horse-battery", "admin")
    from engine.dashboard import app
    with TestClient(app, base_url="https://testserver") as c:
        c.post("/api/auth/login", json={"username": "legacy_admin", "password": "correct-horse-battery"})
        yield c
    service._SVC = None


@pytest.mark.parametrize("path", ["/dashboard", "/office", "/floor", "/floor-legacy", "/hq", "/", "/api/firm", "/api/firm/full",
                                  "/api/firm/runtime"])
def test_pages_and_firm_api_still_served(client, path):
    r = client.get(path)
    assert r.status_code == 200, (path, r.status_code, r.text[:200])


def test_legacy_kill_requires_admin_and_csrf(client):
    assert client.post("/api/kill/1").status_code == 403                    # no CSRF token
