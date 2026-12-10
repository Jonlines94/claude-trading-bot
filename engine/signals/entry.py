"""Entry timer: decides whether a planned setup's entry conditions are met right now.

States: WAITING (conditions not met yet), TRIGGERED (price through the trigger with confirmation),
INVALIDATED (stop breached before entry, gap beyond the allowed chase, or setup expired)."""
from __future__ import annotations

from datetime import datetime, timezone

from ..market import calendar as cal

MAX_CHASE = 0.02          # don't buy more than 2% above the trigger
EXPIRY_SESSIONS = 3


def evaluate(opp: dict, quote: dict | None, session_bar: dict | None = None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    trig, stop = float(opp.get("trigger") or opp["entry"]), float(opp["stop"])
    reasons, checks = [], {}
    asof = datetime.fromisoformat(str(opp["data_asof"]).replace("Z", "+00:00")).date()
    sessions = 0
    d = asof
    while d < cal.last_completed_session(now):
        d = cal.next_trading_day(d)
        sessions += 1
    if sessions > EXPIRY_SESSIONS:
        return {"state": "INVALIDATED", "reasons": [f"setup is {sessions} sessions old (max {EXPIRY_SESSIONS})"], "checks": {}}
    if not quote or quote.get("freshness") not in ("fresh",):
        return {"state": "WAITING", "reasons": [f"no fresh price (status: {quote.get('freshness') if quote else 'missing'})"],
                "checks": {}}
    px = float(quote["price"])
    checks["price"] = px
    if px <= stop:
        return {"state": "INVALIDATED", "reasons": [f"price {px:.2f} at/below stop {stop:.2f} before entry"], "checks": checks}
    if session_bar and session_bar.get("open") and session_bar["open"] > trig * (1 + MAX_CHASE):
        return {"state": "INVALIDATED", "reasons": [f"opened {session_bar['open']:.2f}, more than {MAX_CHASE:.0%} above trigger"],
                "checks": checks}
    checks["above_trigger"] = px >= trig
    checks["within_chase"] = px <= trig * (1 + MAX_CHASE)
    if session_bar and session_bar.get("volume") and opp.get("indicators", {}).get("dollar_vol20"):
        frac = cal_fraction(now)
        exp_vol = opp["indicators"]["dollar_vol20"] / max(px, 1e-9) * frac
        checks["volume_pace"] = round(session_bar["volume"] / max(exp_vol, 1), 2)
        checks["volume_ok"] = checks["volume_pace"] >= 0.8
    else:
        checks["volume_ok"] = None            # unknown — not counted as confirmation
    if session_bar and session_bar.get("open"):
        checks["momentum_ok"] = px > session_bar["open"]
    if not checks["above_trigger"]:
        reasons.append(f"price {px:.2f} below trigger {trig:.2f}")
    if not checks["within_chase"]:
        reasons.append(f"price more than {MAX_CHASE:.0%} above trigger")
    if checks.get("volume_ok") is False:
        reasons.append("volume pace below 80% of normal")
    if checks.get("momentum_ok") is False:
        reasons.append("trading below today's open")
    state = "TRIGGERED" if not reasons else "WAITING"
    risk = px - stop
    return {"state": state, "reasons": reasons or ["all entry conditions met"], "checks": checks,
            "entry": round(px, 2), "stop": round(stop, 2), "risk_per_share": round(risk, 4),
            "targets": [round(px + k * risk, 2) for k in (1, 2, 3)],
            "rr_at_target": round((float(opp["targets"][-1]) - px) / risk, 2) if opp.get("targets") and risk > 0 else None}


def cal_fraction(now: datetime) -> float:
    """Share of the regular session elapsed (for volume pace)."""
    ny = now.astimezone(cal.NY)
    o = ny.replace(hour=9, minute=30, second=0, microsecond=0)
    c = ny.replace(hour=cal.close_time(ny.date()).hour, minute=0, second=0, microsecond=0)
    return min(1.0, max(0.05, (ny - o).total_seconds() / max((c - o).total_seconds(), 1)))
