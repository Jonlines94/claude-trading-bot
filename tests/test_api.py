import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(monkeypatch):
    from engine.core import security
    from engine.desk import service
    service._SVC = service.Service(start_jobs=False)
    security.limiter.hits.clear()
    security.create_user("admin_user", "correct-horse-battery", "admin")
    security.create_user("view_user", "correct-horse-battery", "viewer")
    from engine.dashboard import app
    with TestClient(app, base_url="https://testserver") as c:
        yield c
    service._SVC = None


def login(c, user="admin_user"):
    r = c.post("/api/auth/login", json={"username": user, "password": "correct-horse-battery"})
    assert r.status_code == 200
    return {"X-CSRF-Token": c.cookies.get("hq_csrf")}


def test_requires_login(client):
    assert client.get("/api/hq/overview").status_code == 401
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert client.get("/healthz").status_code == 200


def test_bad_password_and_rate_limit(client):
    for _ in range(10):
        assert client.post("/api/auth/login", json={"username": "admin_user", "password": "nope-nope-nope"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "admin_user", "password": "correct-horse-battery"}).status_code == 429


def test_session_cookie_flags(client):
    r = client.post("/api/auth/login", json={"username": "admin_user", "password": "correct-horse-battery"})
    sc = r.headers.get_list("set-cookie")
    sess = next(c for c in sc if c.startswith("hq_session="))
    assert "HttpOnly" in sess and "SameSite=strict" in sess and "Secure" in sess


def test_csrf_required_for_writes(client):
    h = login(client)
    assert client.post("/api/risk/kill", json={"on": True}).status_code == 403
    assert client.post("/api/risk/kill", json={"on": True}, headers={"X-CSRF-Token": "wrong"}).status_code == 403
    r = client.post("/api/risk/kill", json={"on": True, "reason": "test"}, headers=h)
    assert r.status_code == 200 and r.json()["kill_switch"] is True
    client.post("/api/risk/kill", json={"on": False}, headers=h)


def test_roles(client):
    h = login(client, "view_user")
    assert client.get("/api/hq/overview").status_code == 200
    assert client.post("/api/risk/kill", json={"on": True}, headers=h).status_code == 403
    assert client.post("/api/scanner/run", json={}, headers=h).status_code == 403
    assert client.post("/api/execution/arm", json={"confirmation": "x"}, headers=h).status_code == 403
    assert client.get("/api/audit").status_code == 403


def test_live_cannot_be_armed_without_requirements(client):
    h = login(client)
    r = client.post("/api/execution/mode", json={"mode": "live"}, headers=h)
    assert r.status_code == 200 and r.json()["live_armed"] is False
    r = client.post("/api/execution/arm", json={"confirmation": "ARM LIVE 0000"}, headers=h)
    assert r.status_code == 400                    # no live keys / no capital limit → refused, nothing sent
    assert client.get("/api/execution").json()["live_armed"] is False
    assert client.post("/api/settings", json={"path": "execution.mode", "value": "live"}, headers=h).status_code == 400
    client.post("/api/execution/mode", json={"mode": "simulated"}, headers=h)


def test_overview_hq_state_and_no_secrets(client, monkeypatch):
    monkeypatch.setenv("ALPACA_PAPER_SECRET_KEY", "SUPERSECRETVALUE123")
    login(client)
    o = client.get("/api/hq/overview").json()
    for k in ("health", "market", "execution", "account", "positions", "departments", "opportunities", "alerts"):
        assert k in o
    st = client.get("/api/hq/state").json()
    assert [f["floor"] for f in st["floors"]] == [1, 2, 3, 4, 5, 6]
    assert all(a["state"] in ("IDLE", "ANALYSING", "RESEARCHING", "TRADING", "RISK_ALERT", "OFFLINE", "ERROR", "DISABLED")
               for f in st["floors"] for a in f["agents"])
    for path in ("/api/settings", "/api/execution", "/api/hq/overview", "/api/health"):
        assert "SUPERSECRETVALUE123" not in client.get(path).text


def test_agent_state_change_reaches_hq_and_websocket(client):
    from engine.core.agentstate import set_state
    login(client)
    ck = {"cookie": f"hq_session={client.cookies.get('hq_session')}"}
    with client.websocket_connect("/ws/events", headers={"origin": "https://testserver", **ck}) as ws:
        assert ws.receive_json()["type"] == "HELLO"
        set_state("scanner", "ANALYSING", "Scanning 500 US stocks")
        ev = json.loads(ws.receive_text())
        assert ev["type"] == "AGENT_STATE" and ev["payload"]["agent"] == "scanner" and ev["payload"]["floor"] == 2
    st = client.get("/api/hq/state").json()
    sc = next(a for f in st["floors"] for a in f["agents"] if a["agent"] == "scanner")
    assert sc["state"] == "ANALYSING" and sc["task"] == "Scanning 500 US stocks"


def test_websocket_rejects_anonymous_and_cross_origin(client):
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/events") as ws:
            ws.receive_json()
    login(client)
    ck = {"cookie": f"hq_session={client.cookies.get('hq_session')}"}
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/events", headers={"origin": "https://evil.example", **ck}) as ws:
            ws.receive_json()


def test_public_site_is_separate():
    site = ROOT / "site"
    text = "".join(p.read_text(errors="ignore") for p in site.rglob("*") if p.is_file() and p.suffix in (".html", ".js", ".json"))
    assert "/api/" not in text and "/ws/" not in text and "fetch(\"/" not in text
    assert not re.search(r"(?i)(apca-api|secret_key|api_key\s*[:=])", text)
    wf = (ROOT / ".github/workflows/deploy-pages.yml").read_text()
    assert "path: site" in wf and "secrets." not in wf


def test_env_example_has_placeholders_only():
    t = (ROOT / ".env.example").read_text()
    for line in t.splitlines():
        if "=" in line and not line.startswith("#"):
            v = line.split("=", 1)[1].strip()
            assert v == "" or v.startswith("<") or v in ("simulated", "paper", "1", "0", "/var/data", "8000", "http://localhost:11434", "12")


def test_public_site_is_up_to_date():
    """site/hq-scene.js must be the same renderer the private app uses."""
    assert (ROOT / "site/hq-scene.js").read_text() == (ROOT / "engine/static/hq-scene.js").read_text()
    demo = json.loads((ROOT / "site/hq-demo.json").read_text())
    assert "Sample data" in demo["note"] and demo["events"]
    assert "DEMO · sample data" in (ROOT / "site/hq-demo.js").read_text()


def test_accounts_value_and_pl(client):
    from engine import registry
    registry.set_state("multi_heartbeat_paper", {"time": "2026-12-10 10:00:00", "equity": 10512.5})
    registry.set_state("multi_positions_paper", {"BTCUSDT|trend_btc_v7": {"qty": 0.01, "entry": 90000, "last": 92000, "fee": 1.0, "sd": 1000,
                                                                     "stop": 87000, "target": 120000, "hi": 92000, "bars": 3, "t0": "2026-12-01"}})
    try:
        _accounts_checks(client)
    finally:
        registry.set_state("multi_heartbeat_paper", None)
        registry.set_state("multi_positions_paper", None)


def _accounts_checks(client):
    h = login(client)
    d = client.get("/api/accounts").json()
    c = next(a for a in d["accounts"] if a["id"] == "crypto-paper")
    assert c["value"] == 10512.5 and c["capital_in"] == 10000 and c["pl"] == 512.5 and abs(c["pl_pct"] - 5.125) < 0.01
    assert c["positions"][0]["unrealised"] == 19.0 and c["currency"] == "USDT"
    us = next(a for a in d["accounts"] if a["engine"] == "meridian")
    assert us["currency"] == "USD" and us["mode"] == "simulated"
    # money put in can be corrected by an admin, and is audited
    assert client.post("/api/accounts/crypto-paper/capital", json={"amount": 11000}, headers=h).status_code == 200
    c = next(a for a in client.get("/api/accounts").json()["accounts"] if a["id"] == "crypto-paper")
    assert c["pl"] == -487.5 and c["capital_entered"]
    # currencies are never added together
    assert len({(t["currency"], t["real_money"]) for t in d["totals"]}) == len(d["totals"])
    assert client.get("/accounts").status_code == 200


def test_accounts_capital_needs_admin(client):
    h = login(client, "view_user")
    assert client.post("/api/accounts/crypto-paper/capital", json={"amount": 5}, headers=h).status_code == 403
