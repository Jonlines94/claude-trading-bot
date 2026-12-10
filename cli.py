#!/usr/bin/env python3
"""Loop Engine CLI.

  python cli.py fetch                       download / update Binance history
  python cli.py demo                        use synthetic data instead (offline test)
  python cli.py seed                        register + validate the starting strategies
  python cli.py research [--line L] [--n 3] run one self-improvement loop
  python cli.py nightly                     fetch + research every line (what the scheduler runs)
  python cli.py status                      versions, statuses and key numbers
  python cli.py report <version>            full validation report
  python cli.py promote <version> --to paper|live
  python cli.py run --mode paper|testnet|live
  python cli.py dashboard                   web dashboard on :8787
  python cli.py kill | resume               halt / un-pause live trading
"""
import argparse
import json
import sys
from pathlib import Path

from engine import load_config, data, registry, validate, agents
from engine.strategy import SEED_STRATEGIES


def _df(cfg, lockbox=False):
    """Research/validation data stops at lockbox_start. The lockbox is only opened
    by `promote --to live`."""
    df = data.load(cfg)
    return df if lockbox else df[df.index < cfg["validation"]["lockbox_start"]]


def cmd_fetch(cfg, a):
    data.download(cfg)


def cmd_demo(cfg, a):
    df = data.synthetic()
    df.to_parquet(data.cache_path(cfg["market"]["symbol"], cfg["market"]["interval"]))
    print(f"wrote {len(df):,} synthetic bars (offline demo — no real edge in this data)")


def cmd_seed(cfg, a):
    df = _df(cfg)
    for line, spec in SEED_STRATEGIES.items():
        if registry.versions(line):
            print(f"{line}: already seeded"); continue
        vid = registry.add_version(line, spec, None, "validating", change_note="seed", hypothesis="baseline")
        rep = validate.validate(df, spec, cfg, vid)
        registry.set_report(vid, rep)
        registry.set_status(vid, "approved" if rep["status"] == "APPROVED" else "champion")
        print(f"{vid}: {rep['status']}  (baseline — research builds from here)")
        _print_checks(rep)


def cmd_research(cfg, a):
    df = _df(cfg)
    lines = [a.line] if a.line else list(SEED_STRATEGIES)
    for line in lines:
        print(f"\n=== research loop: {line} ===")
        for t in agents.research_round(df, cfg, line, a.n):
            print(f"#{t['id']} [{t['status']}] {t['implementation']}\n    {t['hypothesis']}")


def cmd_nightly(cfg, a):
    try:
        data.download(cfg, verbose=False)
    except Exception as e:
        registry.event("warn", "nightly", f"data update failed: {e}")
    a.line, a.n = None, None
    cmd_research(cfg, a)


def cmd_status(cfg, a):
    print(f"{'version':<16}{'status':<16}{'OOS trades':>11}{'OOS PF':>8}{'OOS R':>8}{'DD%':>7}  change")
    for v in registry.versions():
        o = (v.get("report") or {}).get("out_of_sample") or {}
        print(f"{v['id']:<16}{v['status']:<16}{o.get('trades', '-'):>11}{o.get('profit_factor', '-'):>8}"
              f"{o.get('expectancy_r', '-'):>8}{o.get('max_dd_pct', '-'):>7}  {v['change_note']}")


def _print_checks(rep):
    for c in rep["checks"]:
        print(f"   {'PASS' if c['passed'] else 'FAIL'}  {c['name']:<34} {c['detail']}")


def cmd_report(cfg, a):
    v = registry.get_version(a.version)
    if not v:
        sys.exit(f"unknown version {a.version}")
    rep = v["report"] or {}
    print(f"{v['id']}  parent={v['parent']}  status={v['status']}\nchange: {v['change_note']}\n"
          f"hypothesis: {v['hypothesis']}\nspec: {json.dumps(v['spec'])}\n")
    if rep:
        _print_checks(rep)
        print(f"\nFINAL STATUS: {rep['status']}")
        print("\nin-sample:     ", rep["in_sample"])
        print("out-of-sample: ", rep["out_of_sample"])
        print("weaknesses:    ", json.dumps(rep["weaknesses"], indent=1))


def cmd_promote(cfg, a):
    v = registry.get_version(a.version)
    if not v:
        sys.exit(f"unknown version {a.version}")
    if (v.get("report") or {}).get("status") != "APPROVED":
        sys.exit(f"REFUSED: {a.version} did not pass validation. Only APPROVED versions can be deployed.")
    target = "deployed_live" if a.to == "live" else "deployed_paper"
    if a.to == "live":
        from engine import backtest, evaluate
        lb = cfg["validation"]["lockbox_start"]
        m = evaluate.metrics(backtest.run(_df(cfg, lockbox=True), v["spec"], cfg, name=v["id"], start=lb))
        print(f"LOCKBOX ({lb} → now, never seen before): {m['trades']} trades · PF {m['profit_factor']} · "
              f"{m['expectancy_r']:+.3f}R · DD {m['max_dd_pct']}%")
        registry.event("info", "lockbox", f"{a.version}: {m}")
        if m["trades"] < 10 or m["expectancy_r"] <= 0:
            sys.exit("REFUSED: failed the lockbox test. Keep it on paper.")
        paper = [t for t in registry.live_trades(1000) if t["version"] == a.version and t["mode"] == "paper"]
        if len(paper) < 20 and not a.force:
            sys.exit(f"REFUSED: only {len(paper)} paper trades for {a.version} (need 20). "
                     "Run it on paper first, or pass --force if you really mean it.")
    if target == "deployed_paper":
        for d in registry.deployed():
            if d["status"] == target:
                registry.set_status(d["id"], "approved")
        registry.set_state("allocations_paper", {a.version: 1.0})
    registry.set_status(a.version, target)
    registry.event("info", "promote", f"{a.version} → {target}")


def cmd_run(cfg, a):
    if a.stocks:
        from engine.stock_live import daily_loop
        daily_loop(cfg, {"paper": "demo", "testnet": "demo"}.get(a.mode, a.mode))
        return
    if a.multi:
        from engine.multi_live import MultiRunner
        MultiRunner(cfg, a.mode).loop()
    else:
        from engine.execution import Portfolio
        Portfolio(cfg, a.mode).loop()


def _multi_inputs(cfg):
    from engine import multi
    specs = {v["id"]: v["spec"] for v in registry.deployed() if v["status"] == "deployed_paper"}
    if not specs:
        sys.exit("Deploy strategies first: python cli.py portfolio <v1> <v2> …")
    uni = multi.load_universe(cfg=cfg)
    if not uni:
        sys.exit("No multi-coin data — run: python tools/import_universe.py binance")
    return multi, specs, uni


def _stock_inputs(cfg):
    from engine import multi, stocks
    if not (stocks.STOCK_DIR / "prices.parquet").exists():
        sys.exit("No stock data — run: python tools/import_stocks.py")
    c = stocks.stock_cfg(cfg)
    uni, masks = stocks.load()
    c["multi"]["_member_masks"] = masks
    v = registry.get_version(cfg["stocks"].get("strategy", "ema_stocks_v1"))
    return multi, stocks, c, uni, masks, {v["id"]: v["spec"]}


def cmd_stocks_backtest(cfg, a):
    multi, stocks, c, uni, masks, specs = _stock_inputs(cfg)
    prep = multi.prepare(uni, specs, c)
    V = c["validation"]
    print(f"{len(uni)} US stocks (S&P 500, point-in-time) · {sorted(specs)} · up to {c['multi']['max_positions']} held")
    for st, en, n in [("1998-01-01", V["in_sample_end"], "in-sample 1998–2012"),
                      (V["oos_start"], V["lockbox_start"], "out-of-sample 2013–22"),
                      (V["lockbox_start"], None, "lockbox 2023 → now"), ("1998-01-01", None, "1998 → now")]:
        r = multi.run(uni, specs, c, start=st, end=en, prep=prep, start_equity=10000)
        print(f"  {n:<22} $10,000 → ${r['final_equity']:,.2f}  ({r['cagr_pct']}%/yr) worst drop {r['max_dd_pct']}% · {r['trades']} trades")


def cmd_stocks_validate(cfg, a):
    multi, stocks, c, uni, masks, specs = _stock_inputs(cfg)
    lock = c["validation"]["lockbox_start"]
    pre = {k: v[v.index < lock] for k, v in uni.items() if (v.index < lock).sum() > 300}
    c["multi"]["_member_masks"] = {k: masks[k][:len(pre[k])] for k in pre}
    rep = multi.validate_config(pre, specs, c)
    for ch in rep["checks"]:
        print(f"   {'PASS' if ch['passed'] else 'FAIL'}  {ch['name']:<36} {ch['detail']}")
    print("FINAL:", "APPROVED" if rep["approved"] else "REJECTED")
    rep["settings"] = {k: v for k, v in rep["settings"].items() if not k.startswith("_")}
    registry.set_state("stocks_approved", rep)


def cmd_multi_backtest(cfg, a):
    multi, specs, uni = _multi_inputs(cfg)
    prep = multi.prepare(uni, specs, cfg)
    print(f"{len(uni)} coins · strategies {sorted(specs)} · settings {cfg['multi']}")
    for st, en, n in [("2021-01-01", cfg["validation"]["in_sample_end"], "in-sample"),
                      (cfg["validation"]["oos_start"], cfg["validation"]["lockbox_start"], "out-of-sample"),
                      (cfg["validation"]["lockbox_start"], None, "lockbox"), ("2021-01-01", None, "2021 → now")]:
        r = multi.run(uni, specs, cfg, start=st, end=en, prep=prep)
        print(f"  {n:<14} ${cfg['backtest']['start_equity']:,.0f} → ${r['final_equity']:,.2f}  ({r['cagr_pct']}%/yr) "
              f"worst drop {r['max_dd_pct']}% · {r['trades']} trades · {r['coins_traded']} coins")


def cmd_multi_validate(cfg, a):
    multi, specs, uni = _multi_inputs(cfg)
    lock = cfg["validation"]["lockbox_start"]
    uni = {k: v[v.index < lock] for k, v in uni.items() if (v.index < lock).sum() > 300}
    rep = multi.validate_config(uni, specs, cfg)
    for c in rep["checks"]:
        print(f"   {'PASS' if c['passed'] else 'FAIL'}  {c['name']:<36} {c['detail']}")
    print("FINAL:", "APPROVED" if rep["approved"] else "REJECTED")
    registry.set_state("multi_approved", rep)


def cmd_portfolio(cfg, a):
    """Deploy several APPROVED versions together, each with its own share of the account."""
    vs = [registry.get_version(v) for v in a.versions]
    for vid, v in zip(a.versions, vs):
        if not v or (v.get("report") or {}).get("status") != "APPROVED":
            sys.exit(f"REFUSED: {vid} is not an APPROVED version")
    if a.mode == "live":
        sys.exit("Promote each version with `promote <v> --to live` (lockbox check) — then run --mode live.")
    for d in registry.deployed():
        if d["status"] == "deployed_paper" and d["id"] not in a.versions:
            registry.set_status(d["id"], "approved")
    w = a.weights or [1 / len(vs)] * len(vs)
    df = _df(cfg)
    pc = validate.portfolio_check(df, {v["id"]: v["spec"] for v in vs}, dict(zip(a.versions, w)), cfg)
    print(f"portfolio check (deployment sizing, pre-lockbox data): CAGR {pc['cagr_pct']}% · "
          f"historical DD {pc['historical_dd']}% · Monte Carlo p95 DD {pc['dd_p95']}% (limit {pc['limit']}%)")
    if not pc["passed"]:
        sys.exit("REFUSED: portfolio drawdown risk too high at this sizing — lower risk_per_trade / max_position_pct.")
    registry.set_state("portfolio_check_paper", pc)
    for v in vs:
        registry.set_status(v["id"], "deployed_paper")
    registry.set_state("allocations_paper", dict(zip(a.versions, w)))
    registry.event("info", "portfolio", f"paper portfolio: {dict(zip(a.versions, w))}")


def cmd_dashboard(cfg, a):
    import uvicorn
    from engine.dashboard import app
    import os
    port = int(os.environ.get("PORT", cfg["dashboard"]["port"]))
    uvicorn.run(app, host="0.0.0.0", port=port)


def cmd_firm(cfg, a):
    from engine.firm.backoffice import org_status, run_daily
    from engine.firm.firm import memos
    if a.action == "daily":
        out = run_daily(cfg)
        print(out["report"]); return
    if a.action == "memos":
        for m in memos(a.n):
            print(f"{m['created'][5:16]} [{m['dept']:<15}] {m['kind']:<16} {m['decision']:<8} {m['subject']}")
        return
    for d in org_status(cfg):
        l = d["last"]
        print(f"{d['name']:<26} {d['role']:<34} {(l or {}).get('created', '')[5:16]:<12} {(l or {}).get('subject', '—')}")


def cmd_kill(cfg, a):
    Path(cfg["risk"]["kill_switch_path"]).touch()
    registry.event("warn", "risk", "KILL switch engaged")


def cmd_resume(cfg, a):
    Path(cfg["risk"]["kill_switch_path"]).unlink(missing_ok=True)
    from engine import registry as R
    with R.conn() as c:
        c.execute("UPDATE state SET value='0' WHERE key LIKE 'loss_streak%'")
    registry.event("info", "risk", "resumed: kill switch cleared, loss streak reset")


# ---------------------------------------------------------------- US equities platform (Meridian HQ)
def cmd_hq(cfg, a):
    """Operator commands for the US equities platform."""
    import json as _j
    from engine.core import db as pdb, security
    if a.action == "migrate":
        print("applied migrations:", pdb.migrate() or "none (up to date)")
    elif a.action == "create-user":
        import getpass
        pw = getpass.getpass("password (12+ characters): ")
        print("user id", security.create_user(a.user, pw, a.role))
    elif a.action == "calibrate":
        from engine.signals import calibrate
        calibrate.build()
    elif a.action == "scan":
        from engine.signals import scanner
        r = scanner.run()
        print(f"{r['found']} setups · data {r['freshness']} via {r['provider']}")
        for o in r["opportunities"][:20]:
            print(f"  {o['symbol']:6} {o['setup']:10} {o['price']:>9} stop {o['stop']:>9} conf {o['confidence']} (n={o['confidence_n']})")
    elif a.action == "backtest":
        from engine.desk import timemachine
        r = timemachine.run()
        print(_j.dumps({k: r[k] for k in ("total_return_pct", "cagr_pct", "max_drawdown_pct", "sharpe", "trades", "win_rate", "expectancy_r")}, indent=1))
        print("out of sample:", _j.dumps({k: r["oos"].get(k) for k in ("cagr_pct", "max_drawdown_pct", "trades", "expectancy_r")}))
    elif a.action == "cycle":
        from engine.desk import pipeline, service
        print(_j.dumps(pipeline.run_cycle(service.get(start_jobs=False).oms, place_orders=not a.no_orders), indent=1, default=str))
    elif a.action == "reconcile":
        from engine.desk import service
        print(_j.dumps(service.get(start_jobs=False).oms.reconcile("cli"), indent=1, default=str))
    elif a.action == "health":
        from engine.desk import monitor, service
        print(_j.dumps(monitor.check(service.get(start_jobs=False)), indent=1, default=str))
    elif a.action == "build-site":
        import subprocess, sys
        subprocess.check_call([sys.executable, "tools/build_site.py"])
    elif a.action == "paper-validate":
        import os, subprocess, sys, json as _json, time as _t
        if not (os.environ.get("ALPACA_PAPER_KEY_ID") and os.environ.get("ALPACA_PAPER_SECRET_KEY")):
            sys.exit("ALPACA_PAPER_KEY_ID / ALPACA_PAPER_SECRET_KEY not set — nothing to validate")
        env = {k: v for k, v in os.environ.items() if not k.startswith("ALPACA_LIVE")}
        env["RUN_ALPACA_PAPER"] = "1"
        out = Path("data") / "paper_validation.xml"
        rc = subprocess.call([sys.executable, "-m", "pytest", "-v", "tests/integration", f"--junitxml={out}"], env=env)
        print(f"paper validation finished (exit {rc}); JUnit report: {out}")
        sys.exit(rc)
    elif a.action == "backup":
        import sqlite3, time as _t
        src = pdb.db_path()
        dst = src.with_name(f"platform-backup-{_t.strftime('%Y%m%d-%H%M%S')}.db")
        with sqlite3.connect(src) as s_, sqlite3.connect(dst) as d_:
            s_.backup(d_)
        print("backup written:", dst)


def main():
    p = argparse.ArgumentParser(description="Loop Engine")
    p.add_argument("--config")
    sp = p.add_subparsers(dest="cmd", required=True)
    for name in ("fetch", "demo", "seed", "nightly", "status", "dashboard", "kill", "resume"):
        sp.add_parser(name)
    r = sp.add_parser("research"); r.add_argument("--line"); r.add_argument("--n", type=int)
    r = sp.add_parser("report"); r.add_argument("version")
    r = sp.add_parser("promote"); r.add_argument("version"); r.add_argument("--to", choices=["paper", "live"], required=True)
    r.add_argument("--force", action="store_true")
    r = sp.add_parser("portfolio"); r.add_argument("versions", nargs="+")
    r.add_argument("--weights", nargs="+", type=float); r.add_argument("--mode", default="paper", choices=["paper", "live"])
    r = sp.add_parser("run"); r.add_argument("--mode", choices=["paper", "testnet", "live", "sim"], default="paper")
    r.add_argument("--multi", action="store_true", help="trade the multi-coin universe (config: multi)")
    r.add_argument("--stocks", action="store_true", help="Trading 212 stocks (modes: sim | paper=T212 practice | live)")
    sp.add_parser("multi-backtest"); sp.add_parser("multi-validate")
    sp.add_parser("stocks-backtest"); sp.add_parser("stocks-validate")
    r = sp.add_parser("firm", help="the AI investment firm: status | memos | daily")
    r.add_argument("action", nargs="?", default="status", choices=["status", "memos", "daily"])
    r.add_argument("--n", type=int, default=40)
    r = sp.add_parser("hq", help="US equities platform: migrate | create-user | calibrate | scan | backtest | cycle | reconcile | health | build-site | backup | paper-validate")
    r.add_argument("action", choices=["migrate", "create-user", "calibrate", "scan", "backtest", "cycle", "reconcile", "health", "build-site", "backup", "paper-validate"])
    r.add_argument("--user"); r.add_argument("--role", default="viewer", choices=["viewer", "trader", "admin"])
    r.add_argument("--no-orders", action="store_true", help="cycle: plan only, place nothing")
    a = p.parse_args()
    cfg = load_config(a.config)
    globals()[f"cmd_{a.cmd.replace('-', '_')}"](cfg, a)


if __name__ == "__main__":
    main()
