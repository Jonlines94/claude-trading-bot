# Compare strategy portfolios across periods (dev tool). Run from the project root with PYTHONPATH=.
import sys, copy, itertools
sys.path.insert(0,"/home/claude/loop-engine")
import pandas as pd, numpy as np
from engine import load_config, data, registry, backtest
from engine.strategy import SEED_STRATEGIES as S
cfg0=load_config(); full=data.load(cfg0)
def mk(base,**kw):
    s=copy.deepcopy(base); s["params"].update(kw); return s
C={
 "donch_v10": registry.get_version("donchian_btc_v10")["spec"],
 "donch_55_30": mk(registry.get_version("donchian_btc_v10")["spec"],entry_period=55,exit_period=30,trend_sma=0),
 "boll_40_2_300": mk(registry.get_version("bollinger_btc_v15")["spec"],bb_period=40,bb_std=2.0,trend_sma=300),
 "ema_30_50": mk(registry.get_version("trend_btc_v7")["spec"],fast=30,slow=50,stop_atr=2.0),
 "ema_v7": registry.get_version("trend_btc_v7")["spec"],
}
def curve(spec,a,b,eq,r,p):
    cfg=load_config(); cfg["backtest"].update(start_equity=eq,risk_per_trade=r); cfg["risk"]["max_position_pct"]=p
    res=backtest.run(full,spec,cfg,start=a,end=b)
    idx=pd.date_range(pd.Timestamp(a,tz="UTC"),pd.Timestamp(b,tz="UTC") if b else full.index[-1],freq="1D")
    return res.equity.resample("1D").last().reindex(idx).ffill().fillna(eq)
def port(names,a,b,r,p,total=100):
    e=sum(curve(C[n],a,b,total/len(names),r,p) for n in names)
    dd=((e.cummax()-e)/e.cummax()).max()*100; ret=(e.iloc[-1]/total-1)*100
    yrs=(e.index[-1]-e.index[0]).days/365; cagr=((e.iloc[-1]/total)**(1/yrs)-1)*100
    return e.iloc[-1],dd,cagr
if __name__=="__main__":
    rows=[]
    names=list(C)
    for k in (1,2,3,4):
        for combo in itertools.combinations(names,k):
            fe,dd,cagr=port(combo,"2024-01-01","2026-01-01",0.02,0.5)
            rows.append((cagr/dd if dd else 0,combo,fe,dd,cagr))
    rows.sort(reverse=True)
    print("TOP by OOS (2024-25) return/drawdown, 2%/50% per sleeve:")
    for cal,combo,fe,dd,cagr in rows[:8]:
        lb=port(combo,"2026-01-01",None,0.02,0.5); fu=port(combo,"2021-01-01",None,0.02,0.5)
        print(f"  {'+'.join(combo):<45} OOS ${fe:6.2f} DD{dd:4.1f}% CAGR{cagr:5.1f}% | lockbox ${lb[0]:6.2f} DD{lb[1]:4.1f}% | 2021→now ${fu[0]:6.2f} DD{fu[1]:4.1f}%")
