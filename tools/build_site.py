"""Build the PUBLIC preview in site/ (GitHub Pages). It contains no private code paths:

* site/index.html  — the 3D headquarters page with the demo adapter instead of the live one
* site/hq-scene.js — the same renderer the private app uses (no network code)
* site/hq-demo.js  — plays back site/hq-demo.json
* site/hq-demo.json — events recorded from a real run of the engine in SIMULATED mode on generated
                      sample prices (a temporary database; no account, no credentials, no real data)

Run: python tools/build_site.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SITE, STATIC = ROOT / "site", ROOT / "engine" / "static"


def record() -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="hq-demo-"))
    os.environ["DATA_DIR"] = str(tmp)
    os.environ["PLATFORM_DB"] = str(tmp / "platform.db")
    for k in [k for k in os.environ if k.startswith(("ALPACA_", "FMP_", "ANTHROPIC_"))]:
        del os.environ[k]
    sys.path.insert(0, str(ROOT))
    shutil.copy(ROOT / "data" / "calibration.json", tmp / "calibration.json")
    from engine.broker.oms import OrderManager
    from engine.broker.sim import SimBroker
    from engine.core import agentstate, events, settings
    from engine.desk import exits, pipeline, monitor
    from tests.fakes import FakeProvider, series
    frames = {"SPY": series(seed=2)}
    names = ["NVDA", "MSFT", "JPM", "XOM", "UNH", "COST"]
    for i, s in enumerate(names):
        frames[s] = series(end_shape="pullback" if i % 2 == 0 else None, seed=10 + i, start=80 + 40 * i)
    prov = FakeProvider(frames)
    quotes = {s: {"price": round(float(f.high.iloc[-1]) * 1.004, 2), "freshness": "fresh"} for s, f in frames.items()}
    b = SimBroker(cash=100_000, persist=False)
    m = OrderManager(b, "simulated", price_source=lambda s: quotes.get(s, {"price": None, "freshness": "missing"}), cfg=settings.load())
    m.reconcile("demo")
    pipeline.run_cycle(m, prov=prov, symbols=names, quotes=quotes)
    b.process({s: {"open": q["price"], "high": q["price"] * 1.01, "low": q["price"] * 0.995, "close": q["price"] * 1.004} for s, q in quotes.items()})
    m.sync()
    m.reconcile("demo")
    exits.plan_exits(m, prov=prov, act=False)
    evs = events.recent(2000)
    keep = [{"type": e["type"], "source": e["source"], "payload": _scrub(e["payload"])} for e in evs if e["type"] != "SYSTEM_HEALTH"]
    floors = {1: "Executive Operations", 2: "Market Intelligence", 3: "Trading Floor", 4: "Quantitative Research",
              5: "Risk and Control", 6: "Technology and Infrastructure"}
    snap = agentstate.snapshot()
    state = {"overall": "healthy", "market": {"state": "sample", "timezone": "America/New_York"},
             "execution": {"mode": "simulated", "live_armed": False, "kill_switch": False},
             "floors": [{"floor": f, "name": n, "health": "healthy",
                         "agents": [{"agent": a["agent"], "state": "IDLE", "task": None, "department": a["department"],
                                     "responsibility": a["responsibility"]} for a in snap if a["floor"] == f]} for f, n in floors.items()]}
    from engine.core import db as _db
    pos = [{"symbol": p.symbol, "qty": p.qty, "unrealised_pnl": round(((p.market_price or p.avg_entry_price) - p.avg_entry_price) * p.qty, 2)}
           for p in b.positions()]
    acct = b.account()
    state["screens"] = {"mode": "simulated", "account": {"equity": round(acct.equity), "buying_power": round(acct.buying_power),
                                                         "daily_pnl": 0, "cash": round(acct.cash)},
                        "positions": pos[:6], "orders": _db.q("SELECT symbol, side, qty, status FROM orders ORDER BY created DESC LIMIT 6"),
                        "opportunities": [{"symbol": o["symbol"], "setup": o["setup"], "confidence": o["confidence"], "price": o["price"]}
                                          for o in _db.q("SELECT symbol, setup, confidence, price FROM opportunities ORDER BY ts DESC LIMIT 6")],
                        "risk": {"kill_switch": False, "broker_state": m.broker_state, "rejections_24h": _db.one(
                            "SELECT COUNT(*) n FROM orders WHERE status IN ('risk_rejected','capital_rejected')")["n"], "live_armed": False},
                        "health": {"database": "healthy", "market_data": "healthy", "broker": "healthy", "scanner": "healthy"},
                        "research": {"last_backtest": "sample", "cagr_pct": None, "live_eligible": False}}
    return {"generated": time.strftime("%Y-%m-%d"), "note": "Sample data: events recorded from the engine running in simulated mode on generated prices. Not a real account, not real trades.",
            "state": state, "events": keep}


def _scrub(p):
    """Keep demo payloads small and generic (no ids, no account details)."""
    drop = {"client_order_id", "broker", "checks", "correlation_id", "proposal_id", "id", "scan_id", "components"}
    return {k: v for k, v in (p or {}).items() if k not in drop}


DEMO_JS = r"""/* Demo adapter for the public preview: replays hq-demo.json (sample data recorded from a simulated run).
   No network calls other than loading that file. */
let data = null, state = null, listeners = [], ready = null;
const clone = o => JSON.parse(JSON.stringify(o));
function init() {
  return ready ||= fetch("hq-demo.json").then(r => r.json()).then(d => { data = d; state = clone(d.state); play(); });
}
function play() {
  let i = 0;
  const step = () => {
    const ev = data.events[i % data.events.length];
    if (i % data.events.length === 0) state = clone(data.state);
    if (ev.type === "AGENT_STATE") {
      for (const f of state.floors) for (const a of f.agents) if (a.agent === ev.payload.agent) { a.state = ev.payload.state; a.task = ev.payload.task; }
    }
    const e = {...ev, ts: Date.now() / 1000};
    listeners.forEach(f => f(e));
    i++;
    setTimeout(step, ev.type === "AGENT_STATE" ? 900 : 1400);
  };
  setTimeout(step, 800);
}
export const adapter = {
  label: "DEMO · sample data", demo: true, assetBase: "assets/models/",
  async load() { await init(); return clone(state); },
  subscribe(f) { listeners.push(f); init(); return () => { listeners = listeners.filter(x => x !== f); }; }
};
"""


def build():
    SITE.mkdir(exist_ok=True)
    for f in SITE.iterdir():
        if f.is_file() and f.name != ".nojekyll":
            f.unlink()
    (SITE / ".nojekyll").touch()
    page = (STATIC / "hq.html").read_text()
    page = page.replace('import {mount} from "/assets/hq-scene.js";', 'import {mount} from "./hq-scene.js";')
    page = page.replace('import {adapter} from "/assets/hq-live.js";', 'import {adapter} from "./hq-demo.js";')
    page = page.replace('<a class="btn" id="back" href="/">Control centre</a>', '<a class="btn" id="back" href="#">Sample data</a>')
    page = page.replace("<title>Meridian HQ · Headquarters</title>", "<title>Meridian HQ · Public preview</title>")
    assert "/api/" not in page and "/assets/" not in page and "hq-live" not in page
    (SITE / "index.html").write_text(page)
    shutil.copy(STATIC / "hq-scene.js", SITE / "hq-scene.js")
    if (SITE / "assets").exists():
        shutil.rmtree(SITE / "assets")
    shutil.copytree(STATIC / "assets" / "models", SITE / "assets" / "models")
    (SITE / "hq-demo.js").write_text(DEMO_JS)
    (SITE / "hq-demo.json").write_text(json.dumps(record(), separators=(",", ":")))
    print("site built:", sorted(p.name for p in SITE.iterdir()))


if __name__ == "__main__":
    build()
