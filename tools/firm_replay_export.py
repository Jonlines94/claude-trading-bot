# Replay both books through the firm and export Firm HQ data (memos, trades, book values) for an offline preview.
# usage: python tools/firm_replay_export.py data.json   → open engine/static/firm.html next to data.json
import sys, tempfile, pathlib, shutil, io, contextlib, json, time
sys.path.insert(0,str(__import__("pathlib").Path(__file__).resolve().parent.parent))
import pandas as pd, numpy as np
from engine import load_config, registry, multi, stocks
tmp=pathlib.Path(tempfile.mkdtemp())/"t.db"; shutil.copy(registry.DB,tmp); registry.DB=tmp
cfg=load_config(); cfg["risk"]["kill_switch_path"]=str(tmp.parent/"KILL")
import engine.firm.firm as FF
_now=[None]
FF.registry.now=lambda: _now[0] or time.strftime("%Y-%m-%dT%H:%M:%S")   # stamp memos with market time
registry.now=FF.registry.now
from engine.multi_live import MultiRunner
START="2025-12-01"
# ---------------- crypto book
uni=multi.load_universe(cfg=cfg); R=MultiRunner(cfg,"paper"); R.firm.data_ops.check=lambda *a,**k: []
clock=uni["BTCUSDT"].index; clock=clock[clock>=START]
ceq=[]
with contextlib.redirect_stdout(io.StringIO()):
    for t in clock:
        _now[0]=str(t)[:19].replace(" ","T")
        R.step({s:d[d.index<=t].iloc[-1100:] for s,d in uni.items()})
        a=registry.get_state("multi_paper_account"); ceq.append((str(t)[:10], a["usdt"]+sum(q*float(uni[s].close[uni[s].index<=t].iloc[-1]) for s,q in a["hold"].items())))
# ---------------- stocks book
import engine.stock_live as SL
from engine.t212 import SimT212, account_value_gbp
from engine.strategy import generate as real_gen
suni,masks=stocks.load(start="2023-06-01")
spec=registry.get_version("ema_stocks_v1")["spec"]
G={s:real_gen(d,spec) for s,d in suni.items()}
SL.generate=lambda d,sp: G[d.attrs["sym"]].loc[:d.index[-1]]
mem=pd.read_parquet(stocks.STOCK_DIR/"membership_intervals.parquet"); mem["end"]=mem.end.fillna(pd.Timestamp("2100-01-01"))
FX=1.27; S=SL.StockRunner(cfg,"sim",client=SimT212(start_gbp=10000/FX,fx=FX))
days=suni["SPY"].index[suni["SPY"].index>=START]; seq=[]
with contextlib.redirect_stdout(io.StringIO()):
    for n,t in enumerate(days):
        _now[0]=str(t)[:10]+"T07:05:00"
        if n>0:
            bars={f"{s}_US_EQ":dict(open=d.open.iloc[k],high=d.high.iloc[k],low=d.low.iloc[k],close=d.close.iloc[k]) for s,d in suni.items() if (k:=d.index.searchsorted(t))<len(d) and d.index[k]==t}
            S.client.advance(bars)
        today={}
        for s,d in suni.items():
            k=d.index.searchsorted(t,side="right")
            if k>0: x=d.iloc[max(0,k-400):k]; x.attrs["sym"]=s; today[s]=x
        members={r.ticker for r in mem.itertuples() if r.start<=t.tz_localize(None)<r.end and r.ticker in suni}
        S.step(today,members,asof=t)
        seq.append((str(t)[:10], account_value_gbp(S.client.summary())[0]*FX))
# ---------------- export
memos=FF.memos(100000)
trades=[{"mode":t["mode"],**t["record"]} for t in registry.live_trades(100000)]
cpos=[{"symbol":k.split("|")[0],"strategy":k.split("|")[1],"qty":p["qty"],"entry":p["entry"],"stop":p["stop"],"target":p["target"],"since":p["t0"][:10],"last":float(uni[k.split("|")[0]].close.iloc[-1])} for k,p in (registry.get_state("multi_positions_paper") or {}).items()]
spos=[{"symbol":s,"strategy":"ema_stocks_v1","qty":p["qty"],"entry":p["entry"],"stop":p["stop"],"target":p.get("target"),"since":p["t0"][:10],"last":float(suni[s].close.iloc[-1])} for s,p in S._st()["pos"].items()]
out={"generated":time.strftime("%Y-%m-%d"),"start":START,"memos":[{k:m[k] for k in ("id","dept","kind","book","subject","decision","body","created")} for m in memos],
     "trades":trades,"equity":{"crypto":ceq[::3],"stocks":seq},"positions":{"crypto":cpos,"stocks":spos},
     "config":{"ai_provider":cfg["firm"]["ai_provider"],"max_new":cfg["firm"]["max_new_positions_per_day"],"crypto_risk":cfg["firm"]["risk"]["crypto"],"stocks_risk":cfg["firm"]["risk"]["stocks"]}}
json.dump(out,open(sys.argv[1] if len(sys.argv)>1 else "firm_demo.json","w"),default=str)
import collections
print("memos",len(memos),dict(collections.Counter((m["dept"],m["decision"]) for m in memos).most_common(14)))
print("trades",len(trades),"crypto eq",round(ceq[-1][1]),"stocks eq",round(seq[-1][1]))
