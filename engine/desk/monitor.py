"""Operations monitor: one health verdict per component — healthy, degraded, offline, error or
maintenance — from real checks. The 3D headquarters colours each floor from these verdicts."""
from __future__ import annotations

import time

from ..core import db, events, settings
from ..core.agentstate import set_state, snapshot
from ..core.events import E, publish
from ..market import data as md
from . import agents as A

ORDER = {"healthy": 0, "maintenance": 1, "degraded": 2, "offline": 3, "error": 4}
_last = {"overall": None}


def check(svc=None) -> dict:
    cfg = settings.load()
    comps = {}
    t0 = time.time()
    try:
        db.one("SELECT 1")
        comps["database"] = {"status": "healthy", "latency_ms": round((time.time() - t0) * 1000, 1)}
    except Exception as e:
        comps["database"] = {"status": "error", "error": str(e)[:200]}
    comps["backend"] = {"status": "healthy", "uptime_sec": round(time.time() - (svc.started if svc else t0))}
    prov = md.provider(cfg)
    ps = prov.status()
    last_scan = db.one("SELECT * FROM scans ORDER BY id DESC LIMIT 1")
    fresh = last_scan["freshness"] if last_scan else None
    comps["market_data"] = {"status": "healthy" if fresh == "fresh" else "degraded" if fresh else ps.get("status", "unknown"),
                            "provider": prov.name, "feed": getattr(prov, "feed", "eod"), "freshness": fresh,
                            "note": "end-of-day research data only — trading blocked" if prov.name == "local-eod" else None,
                            **{k: ps.get(k) for k in ("last_ok", "last_error", "latency_ms", "failures")}}
    if comps["market_data"]["status"] == "unknown":
        comps["market_data"]["status"] = "degraded"
    if svc and svc.oms:
        st = svc.oms.status()
        b = {"healthy": "ok", "degraded": "uncertain", "offline": "unavailable"}
        comps["broker"] = {"status": next((k for k, v in b.items() if v == st["broker_state"]), "error"),
                           "note": st.get("broker_state_reason"), **st}
        unc = db.one("SELECT COUNT(*) n FROM orders WHERE mode=? AND status='uncertain'", (svc.oms.mode,))["n"]
        age = time.time() - (st["last_sync"] or 0)
        comps["order_processing"] = {"status": "error" if unc else "healthy" if age < 180 else "degraded",
                                     "uncertain_orders": unc, "last_sync_sec": round(age) if st["last_sync"] else None}
    else:
        comps["broker"] = {"status": "offline", "note": "no broker started"}
    ai = A.llm_status(cfg)
    comps["ai_provider"] = {"status": ai["status"] if ai["status"] in ORDER else "degraded", **ai}
    comps["scanner"] = {"status": "error" if last_scan and last_scan["status"] == "error" else "healthy" if last_scan else "degraded",
                        "last_scan": last_scan["finished"] if last_scan else None, "found": last_scan["found"] if last_scan else None}
    ag = snapshot()
    errs = [a["agent"] for a in ag if a["state"] == "ERROR"]
    comps["agents"] = {"status": "degraded" if errs else "healthy", "in_error": errs,
                       "working": [a["agent"] for a in ag if a["state"] not in ("IDLE", "ERROR", "OFFLINE", "DISABLED")]}
    comps["websocket"] = {"status": "healthy", "clients": events.subscriber_count()}
    if svc:
        jobs = {}
        for name, j in svc.jobs.items():
            late = j["last_ok"] and time.time() - j["last_ok"] > j["every"] * 3 + 60
            jobs[name] = {"status": "error" if j["errors"] >= 3 else "degraded" if (j["errors"] or late) else "healthy",
                          "last_ok": j["last_ok"], "errors": j["errors"], "last_error": j["last_error"]}
        comps["background_jobs"] = {"status": max((v["status"] for v in jobs.values()), key=ORDER.get, default="healthy"), "jobs": jobs}
    try:
        db.one("SELECT MAX(id) FROM events")
        comps["event_queue"] = {"status": "healthy"}
    except Exception as e:
        comps["event_queue"] = {"status": "error", "error": str(e)[:100]}
    maint = db.kv_get("maintenance", False)
    if maint:
        for c in comps.values():
            c["status"] = "maintenance" if c["status"] == "healthy" else c["status"]
    overall = max((c["status"] for c in comps.values()), key=ORDER.get)
    out = {"overall": overall, "ts": time.time(), "components": comps, "maintenance": bool(maint)}
    if overall != _last["overall"]:
        _last["overall"] = overall
        publish(E.SYSTEM_HEALTH, "monitor", {"overall": overall, "components": {k: v["status"] for k, v in comps.items()}})
        set_state("monitor", "RISK_ALERT" if ORDER[overall] >= 3 else "IDLE", f"System {overall}" if ORDER[overall] >= 3 else None)
    return out
