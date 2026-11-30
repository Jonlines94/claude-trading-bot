#!/usr/bin/env python3
"""Replay history day by day through the Trading 212 runner (simulated broker) and compare with the backtest.
   usage: python tools/replay_stocks.py 2023-01-01 [2026-01-01]"""
import sys, tempfile, pathlib, shutil, io, contextlib, time
sys.path.insert(0,str(__import__("pathlib").Path(__file__).resolve().parent.parent))
import pandas as pd, numpy as np
from engine import load_config, registry, stocks, multi
src=registry.DB; tmp=pathlib.Path(tempfile.mkdtemp())/"t.db"; shutil.copy(src,tmp); registry.DB=tmp
import engine.stock_live as SL
from engine.t212 import SimT212
from engine.strategy import generate as real_gen
cfg=load_config(); cfg["risk"]["kill_switch_path"]=str(tmp.parent/"KILL")
uni,masks=stocks.load()
spec=registry.get_version("ema_stocks_v1")["spec"]
G={s:real_gen(d,spec) for s,d in uni.items()}
def fast_gen(d,sp): return G[d.attrs["sym"]].loc[:d.index[-1]]
SL.generate=fast_gen
mem=pd.read_parquet(stocks.STOCK_DIR / "membership_intervals.parquet"); mem["end"]=mem.end.fillna(pd.Timestamp("2100-01-01"))
start=pd.Timestamp(sys.argv[1] if len(sys.argv)>1 else "2023-01-01",tz="UTC")
days=uni["SPY"].index[(uni["SPY"].index>=start)&(uni["SPY"].index<pd.Timestamp(sys.argv[2] if len(sys.argv)>2 else "2100-01-01",tz="UTC"))]
FX=1.27
R=SL.StockRunner(cfg,"sim",client=SimT212(start_gbp=10000/FX,fx=FX,fee=0.0015,slip_bps=3.0))
t0=time.time()
with contextlib.redirect_stdout(io.StringIO()):
    for n,t in enumerate(days):
        if n>0:   # fills for orders placed yesterday happen at today's open / during today
            bars={f"{s}_US_EQ":dict(open=d.open.iloc[k],high=d.high.iloc[k],low=d.low.iloc[k],close=d.close.iloc[k]) for s,d in uni.items() if (k:=d.index.searchsorted(t))<len(d) and d.index[k]==t}
            R.client.advance(bars)
        today={}
        for s,d in uni.items():
            k=d.index.searchsorted(t,side="right")
            if k>0:
                x=d.iloc[max(0,k-400):k]; x.attrs["sym"]=s; today[s]=x
        members={r.ticker for r in mem.itertuples() if r.start<=t.tz_localize(None)<r.end and r.ticker in uni}
        R.step(today,members,asof=t)
from engine.t212 import account_value_gbp
v=account_value_gbp(R.client.summary())[0]*FX
c=stocks.stock_cfg(cfg); c["multi"]["_member_masks"]=masks
c["multi"]["protect_delay_bars"]=1; bt=multi.run(uni,{"ema_stocks_v1":spec},c,start=start,end=(sys.argv[2] if len(sys.argv)>2 else None),start_equity=10000)
tl=[t for t in registry.live_trades(5000) if t["mode"]=="stocks-sim"]
print(f"{start.date()} → {days[-1].date()}  ({time.time()-t0:.0f}s)")
print(f"Trading 212 runner (simulated broker): $10,000 → ${v:,.2f}  ({len(tl)} closed trades, {len(R._st()['pos'])} open)")
print(f"Backtest                              : $10,000 → ${bt['final_equity']:,.2f}  ({bt['trades']} closed trades)")
bs=set(bt["trade_log"].symbol); ls=set(t["record"]["symbol"] for t in tl); print("same stocks traded:",len(bs&ls),"of",len(bs|ls))
b=bt["trade_log"].copy(); b["entry_time"]=pd.to_datetime(b.entry_time).dt.date.astype(str)
L=pd.DataFrame([t["record"] for t in tl]); L["entry_d"]=pd.to_datetime(L.entry_time).dt.date.astype(str)
print("\nbacktest exits:",b.why.value_counts().to_dict(),"| runner exits:",L.exit_reason.value_counts().to_dict())
print("avg R backtest %.3f runner %.3f"%(b.r.mean(),L.r.mean()))
m=b.merge(L,left_on="symbol",right_on="symbol",suffixes=("_bt","_lv"))
m["dR"]=m.r_lv-m.r_bt
print(m.sort_values("dR").tail(6)[["symbol","entry_time_bt","entry_d","why","exit_reason","r_bt","r_lv"]].to_string())
print(m.sort_values("dR").head(4)[["symbol","entry_time_bt","entry_d","why","exit_reason","r_bt","r_lv"]].to_string())
print("\nOPEN at end — backtest:")
for s_,p in sorted(bt["open_positions"].items(), key=lambda x:-x[1]["value"]): print(f"  {s_:<6} since {p['t0']} qty {p['qty']:.2f} value ${p['value']:,.0f}")
print("  cash $%.0f"%bt["cash"])
print("OPEN at end — runner:")
st=R._st(); sim=registry.get_state("t212sim_sim")
for s_,p in sorted(st["pos"].items(), key=lambda x:-x[1]["qty"]*uni[x[0]].close.iloc[-1]): print(f"  {s_:<6} since {p['t0'][:10]} qty {p['qty']:.2f} value ${p['qty']*uni[s_].close.iloc[-1]:,.0f}")
print("  cash $%.0f"%(sim["cash"]*FX))
ev=[e for e in registry.events(20000)]
print("circuit breaker:",[e["created"][:10]+" "+e["message"][:80] for e in ev if "CIRCUIT" in e["message"]][:2])
print("errors/warnings:",len([e for e in ev if e["level"] in ("warn","error")]), [e["message"][:70] for e in ev if e["level"] in ("warn","error")][:4])
q=[e["message"] for e in ev if "queued BUY" in e["message"]]; print("buys queued:",len(q))
