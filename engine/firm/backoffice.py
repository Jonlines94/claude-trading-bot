"""Back office: Operations (reconciliation), Internal audit (live vs expected), Reporting.
Run daily by the runners (and by `python cli.py firm daily`). Problems are escalated to the board (you)."""
from __future__ import annotations

from .. import registry
from .firm import Firm, daily_report, memo


def _expected_r(vids):
    vals = []
    for v in vids:
        rep = (registry.get_version(v) or {}).get("report") or {}
        o = rep.get("out_of_sample") or {}
        if "expectancy_r" in o:
            vals.append(o["expectancy_r"])
    return sum(vals) / len(vals) if vals else 0.1


def run_daily(cfg, crypto_mode="paper", stock_mode="demo", broker_crypto=None, client_stocks=None) -> dict:
    firm = Firm(cfg)
    out = {}
    # ---------- Operations: crypto book
    pos = registry.get_state(f"multi_positions_{crypto_mode}") or {}
    internal = {}
    for k, p in pos.items():
        s = k.split("|")[0]
        internal[s] = internal.get(s, 0) + p["qty"]
    if crypto_mode == "paper":
        acct = registry.get_state("multi_paper_account") or {"hold": {}}
        broker = acct.get("hold", {})
        stops = {s: True for s in internal}                 # paper stops are engine-managed
    else:
        broker, stops = {}, {}
        try:
            bal = broker_crypto.balances() if broker_crypto else {}
            broker = {a + "USDT": q for a, q in bal.items() if a != "USDT"}
            stops = {k.split("|")[0]: p.get("oco_id") is not None for k, p in pos.items()}
        except Exception as e:
            memo("operations", "reconciliation", "crypto: broker unreachable", "error", {"error": str(e)})
    out["crypto_breaks"] = firm.ops.reconcile("crypto", internal, broker, stops) if internal or broker else []
    # ---------- Operations: stocks book
    st = registry.get_state(f"stocks_{stock_mode}") or {"pos": {}}
    s_internal = {s: p["qty"] for s, p in st.get("pos", {}).items()}
    s_broker, s_stops = {}, {s: bool(p.get("stop_id")) for s, p in st.get("pos", {}).items()}
    if client_stocks is not None:
        try:
            for p in client_stocks.positions():
                t = p.get("ticker", "")
                s_broker[t.split("_")[0]] = float(p.get("quantity", 0))
        except Exception as e:
            memo("operations", "reconciliation", "stocks: broker unreachable", "error", {"error": str(e)})
    else:
        s_broker = dict(s_internal)
    out["stock_breaks"] = firm.ops.reconcile("stocks", s_internal, s_broker, s_stops) if s_internal else []
    # ---------- Internal audit: live vs expected, per book
    trades = registry.live_trades(5000)
    c_r = [t["record"]["r"] for t in trades if t["mode"] == crypto_mode and "r" in t["record"]]
    s_r = [t["record"]["r"] for t in trades if t["mode"].startswith("stocks") and "r" in t["record"]]
    deployed = [v["id"] for v in registry.deployed()]
    n = cfg.get("firm", {}).get("audit_min_trades", 20)
    out["audit_crypto"] = firm.audit.check("crypto", c_r, _expected_r(deployed), n)
    out["audit_stocks"] = firm.audit.check("stocks", s_r, _expected_r([cfg["stocks"].get("strategy", "ema_stocks_v1")]), n)
    # ---------- escalations
    for b in ("crypto_breaks", "stock_breaks"):
        if out[b]:
            firm.escalate(f"Operations found {len(out[b])} reconciliation break(s) in the {b.split('_')[0]} book",
                          {"breaks": out[b]})
    for b in ("audit_crypto", "audit_stocks"):
        if out[b]["status"] == "decay":
            firm.escalate(f"Internal audit: {b.split('_')[1]} strategy performing well below its tested edge",
                          out[b])
    # ---------- Reporting
    out["report"] = daily_report(cfg)
    return out


def org_status(cfg) -> list[dict]:
    """One line per department for the dashboard / CLI."""
    from .firm import memos
    m = memos(1000)

    def last(dept, kind=None):
        for x in m:
            if x["dept"] == dept and (kind is None or x["kind"] == kind):
                return x
        return None
    depts = [("board", "Board (you)", "escalations only"), ("data_ops", "Data ops", "price feeds & quality"),
             ("research", "Research", "signals + nightly research loop"), ("compliance", "Compliance", "hard rules"),
             ("risk", "Risk", "limits & sizing"), ("cio", "CIO / portfolio manager", "final allocation"),
             ("ai_committee", "AI investment committee", f"provider: {cfg.get('firm', {}).get('ai_provider', 'rules')}"),
             ("buy_desk", "Buy desk", "entries"), ("sell_desk", "Sell desk", "exits & stops"),
             ("operations", "Operations", "reconciliation"), ("internal_audit", "Internal audit", "live vs expected"),
             ("reporting", "Reporting", "daily / monthly")]
    tickets = registry.tickets(1)
    out = []
    for key, name, role in depts:
        x = last(key)
        if key == "research" and tickets:
            x = {"created": tickets[0]["created"], "subject": f"ticket #{tickets[0]['id']}: {tickets[0]['implementation']}",
                 "decision": tickets[0]["status"]}
        if key in ("compliance", "risk"):
            d = [y for y in m if y["kind"] == "trade_decision"]
            hits = [y for y in d if any(t[0] == key and t[1] in ("reject", "resize") for t in y["body"].get("trail", []))]
            x = {"created": d[0]["created"] if d else "", "subject": f"{len(hits)} of last {len(d)} ideas rejected/resized",
                 "decision": ""} if d else None
        out.append({"dept": key, "name": name, "role": role, "last": x})
    return out
