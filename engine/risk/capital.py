"""Capital manager: how much of the account each strategy may use, what is already committed
(positions plus pending buys) and the remaining risk budget. Prevents over-allocation before an order
reaches the risk manager's per-order limits."""
from __future__ import annotations


def summary(equity: float, cash: float, buying_power: float, positions: list[dict], pending: list[dict], cfg: dict) -> dict:
    alloc = cfg["capital"]["allocations"]
    buf = cfg["capital"]["cash_buffer_pct"] / 100
    used: dict[str, float] = {}
    open_risk = 0.0
    for p in positions:
        v = abs(p["qty"]) * (p.get("market_price") or p["avg_price"])
        used[p.get("strategy") or "manual"] = used.get(p.get("strategy") or "manual", 0) + v
        if p.get("stop"):
            open_risk += max(0.0, ((p.get("market_price") or p["avg_price"]) - p["stop"]) * abs(p["qty"]))
    for o in pending:
        if o["side"] == "buy":
            v = o["qty"] * (o.get("limit_price") or o.get("decision_price") or 0)
            used[o.get("strategy") or "manual"] = used.get(o.get("strategy") or "manual", 0) + v
            if o.get("stop_loss"):
                open_risk += o["qty"] * max(0.0, (o.get("limit_price") or 0) - o["stop_loss"])
    deployable = equity * (1 - buf)
    strategies = []
    for s, w in alloc.items():
        cap = deployable * w
        strategies.append({"strategy": s, "weight": w, "allocated": round(cap, 2), "used": round(used.get(s, 0), 2),
                           "available": round(max(0.0, cap - used.get(s, 0)), 2)})
    risk_cap = equity * cfg["risk"]["risk_per_trade_pct"] / 100 * cfg["risk"]["max_positions"]
    total_used = sum(used.values())
    return {"equity": round(equity, 2), "cash": round(cash, 2), "buying_power": round(buying_power, 2),
            "deployable": round(deployable, 2), "allocated_total": round(total_used, 2),
            "exposure_pct": round(total_used / equity * 100, 2) if equity else 0,
            "open_risk": round(open_risk, 2), "risk_budget": round(risk_cap, 2),
            "risk_budget_left": round(max(0.0, risk_cap - open_risk), 2), "strategies": strategies,
            "positions": len(positions), "pending_buys": len([o for o in pending if o["side"] == "buy"])}


def check(strategy: str, notional: float, risk: float, summ: dict) -> tuple[bool, str]:
    s = next((x for x in summ["strategies"] if x["strategy"] == strategy), None)
    if s is None:
        return False, f"strategy '{strategy}' has no capital allocation"
    if notional > s["available"] + 1e-6:
        return False, f"{strategy} allocation: needs ${notional:,.0f}, ${s['available']:,.0f} available"
    if risk > summ["risk_budget_left"] + 1e-6:
        return False, f"risk budget: needs ${risk:,.0f}, ${summ['risk_budget_left']:,.0f} left"
    return True, "within allocation and risk budget"
