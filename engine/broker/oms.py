"""Order manager: the only code path from a decision to a broker.

place():   OrderIntent → duplicate guard (unique client_order_id) → risk manager → capital manager →
           broker submit → state tracking.  Nothing is recorded as filled until the broker reports it.
sync():    pulls order status, fills and positions from the broker (authoritative).
reconcile(): compares local state with the broker after restarts or errors; until it succeeds the
           broker state is 'uncertain' and new orders are refused.

Execution modes are separate accounts: simulated (local), paper (Alpaca paper), live (Alpaca live).
Live starts DISARMED on every start; arming needs an admin, configured limits, a clean reconciliation
and a typed confirmation that names the account. The kill switch blocks entries in every mode.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone

from .. import DATA_DIR
from ..core import db, settings
from ..core.agentstate import set_state
from ..core.events import E, publish
from ..market import calendar as cal
from ..market import data as md
from ..risk import capital
from ..risk.manager import RiskContext, RiskManager
from .base import TERMINAL, Broker, BrokerError, BrokerUnavailable, OrderIntent

KILL_FILE = DATA_DIR / "KILL"


def client_order_id(mode: str, proposal_id: str, leg: str = "entry") -> str:
    """Deterministic id: the same proposal can never produce two orders."""
    h = hashlib.sha256(f"{mode}|{proposal_id}|{leg}".encode()).hexdigest()[:24]
    return f"hq-{mode[0]}-{leg[:5]}-{h}"


class OrderManager:
    def __init__(self, broker: Broker, mode: str, price_source=None, cfg: dict | None = None):
        assert mode in ("simulated", "paper", "live")
        if broker.mode != mode:
            raise ValueError(f"broker is {broker.mode}, manager is {mode}")
        self.broker, self.mode = broker, mode
        self.cfg = cfg or settings.load()
        self.price_source = price_source or self._provider_price
        self.lock = threading.RLock()
        self.broker_state = "uncertain"            # until the first successful reconciliation
        self.live_armed = False                    # never persisted: a restart always disarms
        self.armed_until: float | None = None
        self.last_sync = None

    # ---------------------------------------------------------------- state
    @property
    def kill_switch(self) -> bool:
        return KILL_FILE.exists()

    def set_kill(self, on: bool, actor: str, reason: str = "") -> None:
        if on:
            KILL_FILE.parent.mkdir(parents=True, exist_ok=True)
            KILL_FILE.write_text(f"{actor} {datetime.now(timezone.utc).isoformat()} {reason}")
            self.disarm(actor, "kill switch")
            cancelled = self.cancel_all(actor, entries_only=True)
        else:
            KILL_FILE.unlink(missing_ok=True)
            cancelled = 0
        db.audit(actor, "kill_switch", "on" if on else "off", {"reason": reason, "cancelled": cancelled})
        publish(E.KILL_SWITCH, "risk", {"on": on, "actor": actor, "reason": reason, "cancelled_orders": cancelled}, mode=self.mode)

    def status(self) -> dict:
        armed = self.live_armed and (self.armed_until or 0) > time.time()
        return {"mode": self.mode, "broker": self.broker.describe(), "broker_state": self.broker_state,
                "live_armed": armed, "armed_until": self.armed_until if armed else None,
                "kill_switch": self.kill_switch, "last_sync": self.last_sync}

    def arm_live(self, actor: str, confirmation: str) -> dict:
        if self.mode != "live":
            raise PermissionError("this manager is not the live account")
        lim = self.cfg["risk"]
        problems = []
        if self.kill_switch:
            problems.append("kill switch is on")
        if not lim.get("live_capital_limit", 0) > 0:
            problems.append("risk.live_capital_limit is not set")
        if not (lim.get("daily_loss_limit_pct", 0) > 0 and lim.get("max_position_pct", 0) > 0):
            problems.append("daily loss and position limits must be set")
        try:
            acct = self.broker.account()
        except Exception as e:
            raise PermissionError(f"cannot reach the live account: {e}")
        if acct.trading_blocked:
            problems.append("broker reports trading blocked")
        rec = self.reconcile(actor)
        if rec["breaks"]:
            problems.append(f"reconciliation has {len(rec['breaks'])} unresolved differences")
        need = f"ARM LIVE {acct.account_id[-4:]}"
        if confirmation.strip() != need:
            problems.append(f"confirmation must be exactly '{need}'")
        if problems:
            db.audit(actor, "arm_live_refused", acct.account_id[-4:], {"problems": problems})
            raise PermissionError("; ".join(problems))
        self.live_armed = True
        close = datetime.fromisoformat(cal.session()["next_close"])
        self.armed_until = close.timestamp()
        db.audit(actor, "arm_live", acct.account_id[-4:], {"until": close.isoformat(), "capital_limit": lim["live_capital_limit"]})
        publish(E.EXECUTION_MODE, "execution", {"mode": "live", "armed": True, "until": close.isoformat(), "actor": actor}, mode="live")
        return self.status()

    def disarm(self, actor: str, reason: str = "") -> None:
        if self.live_armed:
            self.live_armed, self.armed_until = False, None
            db.audit(actor, "disarm_live", reason)
            publish(E.EXECUTION_MODE, "execution", {"mode": self.mode, "armed": False, "reason": reason, "actor": actor}, mode=self.mode)

    # ---------------------------------------------------------------- risk context
    def _provider_price(self, sym: str) -> dict:
        try:
            return md.provider(self.cfg).latest([sym]).get(sym) or {"price": None, "freshness": "missing"}
        except Exception as e:
            return {"price": None, "freshness": "missing", "error": str(e)}

    def _equity_marks(self, equity: float, last_equity: float | None) -> tuple[float, float]:
        today = cal.session()["date"]
        rows = db.q("SELECT ts, equity FROM equity WHERE mode=? ORDER BY ts", (self.mode,))
        peak = max([r["equity"] for r in rows] + [equity])
        sod = last_equity
        if not sod:
            t0 = datetime.fromisoformat(today + "T00:00:00").replace(tzinfo=cal.NY).timestamp()
            first = [r["equity"] for r in rows if r["ts"] >= t0]
            sod = first[0] if first else equity
        return sod, peak

    def context(self, it: OrderIntent) -> RiskContext:
        acct = self.broker.account()
        pos = {}
        for p in self.broker.positions():
            local = db.one("SELECT stop, strategy FROM positions WHERE mode=? AND symbol=?", (self.mode, p.symbol)) or {}
            pos[p.symbol] = {"qty": p.qty, "avg_price": p.avg_entry_price, "market_price": p.market_price,
                             "stop": local.get("stop"), "strategy": local.get("strategy"), "sector": md.sector(p.symbol)}
        oo = [dict(o) for o in db.q(f"SELECT symbol, side, qty-filled_qty AS qty, limit_price, stop_loss, purpose, strategy, decision_price "
                                    f"FROM orders WHERE mode=? AND status IN ('new','submitted','accepted','partially_filled','uncertain') AND client_order_id<>?",
                                    (self.mode, it.client_order_id))]
        q = self.price_source(it.symbol)
        sod, peak = self._equity_marks(acct.equity, acct.last_equity)
        corr = self._correlations(it.symbol, [s for s in pos])
        adv = None
        try:
            fr = md.LocalEOD().daily([it.symbol], 30).get(it.symbol)
            if fr is not None:
                adv = float((fr.df.close * fr.df.volume).tail(20).mean())
        except Exception:
            pass
        tradable = True
        try:
            a = self.broker.asset(it.symbol)
            tradable = bool(a and a.get("tradable", True) and a.get("status", "active") == "active")
        except Exception:
            pass
        return RiskContext(mode=self.mode, equity=acct.equity, buying_power=acct.buying_power, start_of_day_equity=sod,
                           peak_equity=peak, positions=pos, open_orders=oo, price=q.get("price"),
                           price_freshness=q.get("freshness", "missing"), broker_state=self.broker_state,
                           kill_switch=self.kill_switch, live_armed=self.status()["live_armed"], sector=md.sector(it.symbol),
                           avg_dollar_volume=adv, correlations=corr, tradable=tradable and not acct.trading_blocked)

    def _correlations(self, sym: str, held: list[str]) -> dict:
        if not held:
            return {}
        try:
            fr = md.LocalEOD().daily([sym] + held, 70)
            r = {s: f.df.close.pct_change().tail(60) for s, f in fr.items()}
            return {h: round(float(r[sym].corr(r[h])), 3) for h in held if h in r and sym in r}
        except Exception:
            return {}

    # ---------------------------------------------------------------- placing orders
    def place(self, it: OrderIntent, actor: str = "system", correlation_id: str | None = None) -> dict:
        with self.lock:
            now = time.time()
            try:
                db.x("""INSERT INTO orders(client_order_id,mode,symbol,side,qty,type,tif,limit_price,stop_price,take_profit,
                        stop_loss,status,decision_price,proposal_id,strategy,purpose,created,updated)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (it.client_order_id, self.mode, it.symbol, it.side, it.qty, it.type, it.tif, it.limit_price, it.stop_price,
                      it.take_profit, it.stop_loss, "new", it.decision_price, it.proposal_id, it.strategy, it.purpose, now, now))
            except sqlite3.IntegrityError:
                existing = db.one("SELECT * FROM orders WHERE client_order_id=?", (it.client_order_id,))
                publish(E.ORDER_REJECTED, "execution", {"client_order_id": it.client_order_id, "reason": "duplicate order request prevented",
                                                        "existing_status": existing["status"]}, mode=self.mode, correlation_id=correlation_id)
                return {"status": "duplicate", "order": existing}
            set_state("risk", "ANALYSING", f"Checking {it.side} {it.qty} {it.symbol}", correlation_id)
            try:
                ctx = self.context(it)
                dec = RiskManager(self.cfg["risk"]).evaluate(it, ctx)
            except BrokerUnavailable as e:
                self.broker_state = "unavailable"
                dec = None
                err = f"broker unavailable: {e}"
            except Exception as e:
                dec = None
                err = f"risk context failed: {type(e).__name__}: {e}"
            if dec is None:
                self._update(it.client_order_id, status="risk_rejected", last_error=err)
                set_state("risk", "RISK_ALERT", err, correlation_id)
                publish(E.RISK_REJECTED, "risk", {"client_order_id": it.client_order_id, "symbol": it.symbol, "reasons": [err]},
                        mode=self.mode, correlation_id=correlation_id)
                return {"status": "risk_rejected", "reasons": [err]}
            if not dec.approved:
                self._update(it.client_order_id, status="risk_rejected", last_error="; ".join(dec.reasons), raw=json.dumps(dec.as_dict()))
                set_state("risk", "RISK_ALERT", f"Rejected {it.symbol}: {dec.reasons[0]}", correlation_id)
                publish(E.RISK_REJECTED, "risk", {"client_order_id": it.client_order_id, "symbol": it.symbol, "reasons": dec.reasons,
                                                  "checks": dec.checks}, mode=self.mode, correlation_id=correlation_id)
                set_state("risk", "IDLE")
                return {"status": "risk_rejected", "reasons": dec.reasons, "checks": dec.checks}
            if dec.qty != it.qty:
                it = it.model_copy(update={"qty": dec.qty})
                self._update(it.client_order_id, qty=dec.qty)
            publish(E.RISK_APPROVED, "risk", {"client_order_id": it.client_order_id, "symbol": it.symbol, "qty": it.qty,
                                              "checks": dec.checks}, mode=self.mode, correlation_id=correlation_id)
            set_state("risk", "IDLE")
            if it.purpose == "entry":
                acct = self.broker.account()
                pend = db.q("SELECT side, qty-filled_qty AS qty, limit_price, stop_loss, strategy, decision_price FROM orders "
                            "WHERE mode=? AND status IN ('submitted','accepted','partially_filled','uncertain') AND client_order_id<>?",
                            (self.mode, it.client_order_id))
                summ = capital.summary(acct.equity, acct.cash, acct.buying_power, list(ctx.positions.values()), pend, self.cfg)
                ref = it.limit_price or ctx.price
                ok, why = capital.check(it.strategy, it.qty * ref, it.qty * max(ref - (it.stop_loss or 0), 0), summ)
                if not ok:
                    self._update(it.client_order_id, status="capital_rejected", last_error=why)
                    publish(E.CAPITAL_REJECTED, "capital", {"client_order_id": it.client_order_id, "symbol": it.symbol, "reason": why},
                            mode=self.mode, correlation_id=correlation_id)
                    return {"status": "capital_rejected", "reasons": [why]}
                publish(E.CAPITAL_RESERVED, "capital", {"client_order_id": it.client_order_id, "notional": round(it.qty * ref, 2),
                                                        "strategy": it.strategy}, mode=self.mode, correlation_id=correlation_id)
            return self._submit(it, actor, correlation_id)

    def _submit(self, it: OrderIntent, actor: str, corr) -> dict:
        set_state("execution", "TRADING", f"Sending {it.side} {it.qty} {it.symbol} to {self.broker.name}", corr)
        self._update(it.client_order_id, status="submitted")
        publish(E.ORDER_SUBMITTED, "execution", {"client_order_id": it.client_order_id, "symbol": it.symbol, "side": it.side,
                                                 "qty": it.qty, "type": it.type, "limit_price": it.limit_price}, mode=self.mode, correlation_id=corr)
        db.audit(actor, "order_submit", it.client_order_id, {"mode": self.mode, **it.model_dump()})
        try:
            bo = self.broker.submit(it)
        except BrokerUnavailable as e:
            self.broker_state = "uncertain"
            self._update(it.client_order_id, status="uncertain", last_error=str(e))
            publish(E.ORDER_UNCERTAIN, "execution", {"client_order_id": it.client_order_id, "error": str(e),
                                                     "note": "new orders suspended until reconciliation"}, mode=self.mode, correlation_id=corr)
            set_state("execution", "ERROR", f"Broker outcome unknown for {it.symbol}", corr, error=str(e))
            return {"status": "uncertain", "error": str(e)}
        except BrokerError as e:
            self._update(it.client_order_id, status="rejected", last_error=str(e))
            publish(E.ORDER_REJECTED, "execution", {"client_order_id": it.client_order_id, "reason": str(e)}, mode=self.mode, correlation_id=corr)
            set_state("execution", "IDLE")
            return {"status": "rejected", "error": str(e)}
        self._apply(bo, corr)
        set_state("execution", "IDLE")
        return {"status": self._row(it.client_order_id)["status"], "order": self._row(it.client_order_id)}

    def cancel(self, cid: str, actor: str) -> dict:
        r = self._row(cid)
        if not r or not r["broker_order_id"]:
            raise BrokerError("unknown order")
        self.broker.cancel(r["broker_order_id"])
        db.audit(actor, "order_cancel", cid)
        self.sync()
        return self._row(cid)

    def cancel_all(self, actor: str, entries_only: bool = True) -> int:
        n = 0
        for r in db.q("SELECT * FROM orders WHERE mode=? AND status IN ('accepted','partially_filled','submitted')", (self.mode,)):
            if entries_only and r["purpose"] != "entry":
                continue
            try:
                if r["broker_order_id"]:
                    self.broker.cancel(r["broker_order_id"])
                    n += 1
            except Exception:
                pass
        try:
            self.sync()
        except Exception:
            pass
        return n

    # ---------------------------------------------------------------- broker → local
    def _row(self, cid):
        return db.one("SELECT * FROM orders WHERE client_order_id=?", (cid,))

    def _update(self, cid, **kw):
        kw["updated"] = time.time()
        db.x(f"UPDATE orders SET {', '.join(f'{k}=?' for k in kw)} WHERE client_order_id=?", (*kw.values(), cid))

    def _apply(self, bo, corr=None):
        r = self._row(bo.client_order_id)
        if not r:
            return
        prev_status, prev_filled = r["status"], r["filled_qty"] or 0
        self._update(bo.client_order_id, broker_order_id=bo.broker_order_id, status=bo.status, filled_qty=bo.filled_qty,
                     filled_avg_price=bo.filled_avg_price, raw=json.dumps(bo.raw, default=str)[:4000])
        base = {"client_order_id": bo.client_order_id, "symbol": bo.symbol, "side": bo.side, "qty": bo.qty,
                "filled_qty": bo.filled_qty, "avg_price": bo.filled_avg_price, "strategy": r["strategy"]}
        if prev_status in ("submitted", "new", "uncertain") and bo.status in ("accepted", "partially_filled", "filled"):
            publish(E.ORDER_ACCEPTED, "execution", base, mode=self.mode, correlation_id=corr)
        if bo.filled_qty > prev_filled + 1e-9:
            publish(E.ORDER_FILLED if bo.status == "filled" else E.ORDER_PARTIALLY_FILLED, "execution", base, mode=self.mode, correlation_id=corr)
        if bo.status in ("cancelled", "expired") and prev_status != bo.status:
            publish(E.ORDER_CANCELLED, "execution", base, mode=self.mode, correlation_id=corr)
        if bo.status == "rejected" and prev_status != "rejected":
            publish(E.ORDER_REJECTED, "execution", {**base, "reason": "broker rejected"}, mode=self.mode, correlation_id=corr)

    def sync(self) -> dict:
        """Authoritative refresh from the broker: orders, fills, positions, equity."""
        with self.lock:
            try:
                for r in db.q("SELECT client_order_id FROM orders WHERE mode=? AND status IN ('submitted','accepted','partially_filled','pending_cancel','uncertain')", (self.mode,)):
                    bo = self.broker.get_by_client_id(r["client_order_id"])
                    if bo:
                        self._apply(bo)
                    elif self._row(r["client_order_id"])["status"] in ("uncertain", "submitted"):
                        # broker has no such order: it never arrived
                        self._update(r["client_order_id"], status="rejected", last_error="not found at broker after submit")
                self._record_fills()
                acct = self.broker.account()
                bpos = self.broker.positions()
            except BrokerUnavailable as e:
                self.broker_state = "unavailable"
                set_state("reconciler", "ERROR", "Broker unreachable", error=str(e))
                raise
            seen = set()
            for p in bpos:
                seen.add(p.symbol)
                prev = db.one("SELECT qty FROM positions WHERE mode=? AND symbol=?", (self.mode, p.symbol))
                db.x("""INSERT INTO positions(mode,symbol,qty,avg_price,market_price,opened,updated) VALUES(?,?,?,?,?,?,?)
                        ON CONFLICT(mode,symbol) DO UPDATE SET qty=excluded.qty, avg_price=excluded.avg_price,
                        market_price=excluded.market_price, updated=excluded.updated""",
                     (self.mode, p.symbol, p.qty, p.avg_entry_price, p.market_price, time.time(), time.time()))
                if not prev or abs(prev["qty"] - p.qty) > 1e-9:
                    publish(E.POSITION_UPDATED, "execution", {"symbol": p.symbol, "qty": p.qty, "avg_price": p.avg_entry_price}, mode=self.mode)
            for r in db.q("SELECT symbol FROM positions WHERE mode=?", (self.mode,)):
                if r["symbol"] not in seen:
                    db.x("DELETE FROM positions WHERE mode=? AND symbol=?", (self.mode, r["symbol"]))
                    publish(E.POSITION_UPDATED, "execution", {"symbol": r["symbol"], "qty": 0}, mode=self.mode)
                    from ..desk import performance
                    performance.rebuild_trades(self.mode)
            db.x("INSERT OR REPLACE INTO equity(mode,ts,equity,cash,buying_power,source) VALUES(?,?,?,?,?,?)",
                 (self.mode, time.time(), acct.equity, acct.cash, acct.buying_power, self.broker.name))
            self.last_sync = time.time()
            if self.broker_state == "unavailable":
                self.broker_state = "uncertain"
            return {"equity": acct.equity, "positions": len(bpos)}

    def _record_fills(self):
        since = db.one("SELECT MAX(ts) AS t FROM fills WHERE mode=? AND source=?", (self.mode, self.broker.name))["t"]
        since_iso = datetime.fromtimestamp(since - 1, timezone.utc).isoformat() if since else None
        for f in self.broker.fills(since_iso):
            cid = f.client_order_id
            if not cid:
                r = db.one("SELECT client_order_id FROM orders WHERE broker_order_id=?", (f.broker_order_id,))
                cid = r["client_order_id"] if r else f"external:{f.broker_order_id}"
            strat = (db.one("SELECT strategy FROM orders WHERE client_order_id=?", (cid,)) or {}).get("strategy")
            db.x("""INSERT OR IGNORE INTO fills(id,client_order_id,mode,symbol,side,qty,price,ts,strategy,source)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                 (f.id, cid, self.mode, f.symbol, f.side, f.qty, f.price,
                  datetime.fromisoformat(f.ts.replace("Z", "+00:00")).timestamp(), strat, self.broker.name))

    def reconcile(self, actor: str = "system") -> dict:
        """Compare local orders/positions with the broker. Broker is the source of truth; differences
        are recorded as breaks. Clean → broker_state 'ok'."""
        set_state("reconciler", "ANALYSING", f"Reconciling {self.mode} account with {self.broker.name}")
        breaks = []
        try:
            self.sync()
            broker_open = {o.client_order_id: o for o in self.broker.open_orders()}
            for cid, o in broker_open.items():
                if not self._row(cid) and not (cid or "").endswith("-sl"):
                    breaks.append({"kind": "unknown_broker_order", "client_order_id": cid, "symbol": o.symbol})
            for r in db.q("SELECT * FROM orders WHERE mode=? AND status='uncertain'", (self.mode,)):
                breaks.append({"kind": "uncertain_order", "client_order_id": r["client_order_id"], "symbol": r["symbol"]})
            local_net: dict[str, float] = {}
            for f in db.q("SELECT symbol, side, qty FROM fills WHERE mode=?", (self.mode,)):
                local_net[f["symbol"]] = local_net.get(f["symbol"], 0) + (f["qty"] if f["side"] == "buy" else -f["qty"])
            bpos = {p.symbol: p.qty for p in self.broker.positions()}
            for s in set(local_net) | set(bpos):
                if abs(local_net.get(s, 0) - bpos.get(s, 0)) > 1e-6:
                    breaks.append({"kind": "position_mismatch", "symbol": s, "fills_net": local_net.get(s, 0), "broker": bpos.get(s, 0)})
        except BrokerUnavailable as e:
            self.broker_state = "unavailable"
            publish(E.RECONCILIATION_BREAK, "reconciler", {"error": str(e)}, mode=self.mode)
            set_state("reconciler", "ERROR", "Broker unreachable during reconciliation", error=str(e))
            return {"ok": False, "breaks": [{"kind": "broker_unavailable", "error": str(e)}]}
        self.broker_state = "ok" if not [b for b in breaks if b["kind"] == "uncertain_order"] else "uncertain"
        db.audit(actor, "reconcile", self.mode, {"breaks": breaks})
        publish(E.RECONCILIATION_BREAK if breaks else E.RECONCILED, "reconciler", {"breaks": breaks, "broker_state": self.broker_state}, mode=self.mode)
        set_state("reconciler", "RISK_ALERT" if breaks else "IDLE", f"{len(breaks)} reconciliation differences" if breaks else None)
        return {"ok": not breaks, "breaks": breaks, "broker_state": self.broker_state}
