"""Background service: runs each department on its schedule in supervised threads.

Safe jobs (sync, monitor, news, congress, alerts, scans) restart themselves with back-off after an
error. Execution never resumes on its own: after any restart the order manager starts 'uncertain'
(no orders until a clean reconciliation) and live trading starts disarmed."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

from ..broker.alpaca import AlpacaBroker
from ..broker.oms import OrderManager
from ..broker.sim import SimBroker
from ..core import db, security, settings
from ..core.events import E, publish
from ..market import calendar as cal
from ..market import data as md

log = logging.getLogger("service")


def make_broker(mode: str, cfg: dict):
    if mode == "simulated":
        return SimBroker(slippage_bps=cfg["execution"]["sim_slippage_bps"], commission_per_share=cfg["execution"]["commission_per_share"])
    return AlpacaBroker(mode)


class Service:
    def __init__(self, start_jobs: bool = True):
        db.migrate()
        security.bootstrap_admin()
        from .strategies import seed
        seed()
        self.cfg = settings.load()
        self.started = time.time()
        self.mode = db.kv_get("execution_mode") or self.cfg["execution"]["mode"]
        self.oms = OrderManager(make_broker(self.mode, self.cfg), self.mode, cfg=self.cfg)
        self.jobs: dict[str, dict] = {}
        self.stop = threading.Event()
        from ..intel import alerts
        alerts.start()
        publish(E.EXECUTION_MODE, "operations", {"mode": self.mode, "armed": False, "event": "service started",
                                                 "broker": self.oms.broker.describe()}, mode=self.mode)
        if start_jobs:
            self._schedule("reconcile", 3600, self._reconcile, first=0)
            self._schedule("sync", 30, self._sync, first=20)
            self._schedule("monitor", 30, self._monitor, first=5)
            self._schedule("daily_cycle", 300, self._daily, first=60)
            self._schedule("entries", 120, self._entries, first=90)
            self._schedule("news", 900, self._news, first=120)
            self._schedule("congress", 6 * 3600, self._congress, first=300)
            self._schedule("alerts", 300, self._alerts, first=150)

    # ---------------------------------------------------------------- supervision
    def _schedule(self, name, every, fn, first=0):
        self.jobs[name] = {"every": every, "last_ok": None, "errors": 0, "last_error": None, "running": False}

        def loop():
            if self.stop.wait(first):
                return
            backoff = every
            while not self.stop.is_set():
                j = self.jobs[name]
                j["running"] = True
                try:
                    fn()
                    j.update(last_ok=time.time(), errors=0, last_error=None)
                    backoff = every
                except Exception as e:
                    j["errors"] += 1
                    j["last_error"] = f"{type(e).__name__}: {e}"[:300]
                    backoff = min(every * 2 ** j["errors"], 3600)
                    log.warning("job %s failed (%s), retry in %ss", name, e, backoff)
                finally:
                    j["running"] = False
                if self.stop.wait(backoff):
                    return
        threading.Thread(target=loop, name=f"job-{name}", daemon=True).start()

    def switch_mode(self, mode: str, actor: str) -> dict:
        """Change account. The new order manager starts disarmed and uncertain until reconciled."""
        if mode not in ("simulated", "paper", "live"):
            raise ValueError("mode must be simulated, paper or live")
        self.oms.disarm(actor, "mode change")
        new = OrderManager(make_broker(mode, self.cfg), mode, cfg=self.cfg)
        self.oms, self.mode = new, mode
        db.kv_set("execution_mode", mode)
        db.audit(actor, "execution_mode", mode)
        publish(E.EXECUTION_MODE, "operations", {"mode": mode, "armed": False, "actor": actor, "broker": new.broker.describe()}, mode=mode)
        try:
            new.reconcile(actor)
        except Exception:
            pass
        return new.status()

    def shutdown(self):
        self.stop.set()

    # ---------------------------------------------------------------- jobs
    def _reconcile(self):
        self.oms.reconcile("service")

    def _sync(self):
        if self.oms.broker_state == "ok" or self.mode == "simulated":
            self.oms.sync()
        if self.oms.broker_state != "ok":
            self.oms.reconcile("service")

    def _monitor(self):
        from . import monitor
        monitor.check(self)

    def _daily(self):
        """After the close on trading days: scan, evaluate, plan (entries are placed when triggered next session); exits."""
        now = datetime.now(cal.NY)
        today = now.date()
        if not cal.is_trading_day(today) or now.time() < cal.close_time(today).replace(minute=20):
            return
        if db.kv_get("last_daily_cycle") == today.isoformat():
            return
        from . import exits, pipeline
        pipeline.run_cycle(self.oms, place_orders=False)
        exits.plan_exits(self.oms)
        db.kv_set("last_daily_cycle", today.isoformat())

    def _entries(self):
        if cal.session()["state"] != "regular":
            return
        from . import pipeline
        pipeline.check_entries(self.oms)

    def _watch(self) -> set[str]:
        held = {r["symbol"] for r in db.q("SELECT symbol FROM positions WHERE mode=?", (self.mode,))}
        recent = {r["symbol"] for r in db.q("SELECT symbol FROM opportunities WHERE ts>?", (time.time() - 5 * 86400,))}
        return held | recent | set(self.cfg.get("watchlist") or [])

    def _news(self):
        from ..intel import news
        w = self._watch()
        news.refresh(sorted(w) or md.universe(self.cfg)[:40], w)

    def _congress(self):
        from ..intel import congress, earnings
        congress.refresh(self._watch())
        try:
            earnings.refresh()
        except Exception:
            pass

    def _alerts(self):
        from ..intel import alerts
        syms = sorted({r["symbol"] for r in alerts.rules() if r["symbol"]})
        if syms:
            alerts.evaluate_market(md.provider(self.cfg).daily(syms, 120))


_SVC: Service | None = None
_LOCK = threading.Lock()


def get(start_jobs: bool = True) -> Service:
    global _SVC
    with _LOCK:
        if _SVC is None:
            _SVC = Service(start_jobs=start_jobs)
        return _SVC
