# Research script: monthly top-N momentum rotation on the S&P 500 (tested 30 Nov 2026 — rejected, see README).
import sys, itertools
sys.path.insert(0,str(__import__("pathlib").Path(__file__).resolve().parent.parent))
import pandas as pd, numpy as np
from engine import stocks
uni,masks=stocks.load()
C=pd.DataFrame({s:d.close for s,d in uni.items()}); C.index=C.index.tz_localize(None)
QV=pd.DataFrame({s:d.quote_volume for s,d in uni.items()}); QV.index=C.index
MEM=pd.DataFrame({s:pd.Series(masks[s],index=uni[s].index.tz_localize(None)) for s in uni}).reindex(C.index).fillna(False).astype(bool)
for e in stocks.ETFS: 
    if e in MEM: MEM[e]=False
R=C.pct_change(fill_method=None).fillna(0.0)
ADV=QV.rolling(30,min_periods=20).mean()
spy=C["SPY"]; risk_on=(spy>spy.rolling(200).mean())
month_first=C.index.to_series().groupby(C.index.to_period("M")).first().values
def run(N,lb,skip,reg,start,end,cost=0.0015+0.0003,check_daily=False):
    idx=C.index[(C.index>=start)&(C.index<(end or "2100"))]
    w=pd.Series(0.0,index=C.columns); eq=1.0; curve=[]; rebal=set(month_first)
    for t in idx:
        i=C.index.get_loc(t)
        pr=float((w*R.iloc[i]).sum())
        eq*=1+pr
        if w.sum()>0:
            w=w*(1+R.iloc[i])/(1+pr)        # weights stay fractions of equity (cash earns 0)
        assert w.sum()<=1.0001
        if t in rebal or (check_daily and reg and not risk_on.iloc[i] and w.sum()>0):
            nw=pd.Series(0.0,index=C.columns)
            if (not reg) or risk_on.iloc[i]:
                mom=C.iloc[i-skip]/C.iloc[i-lb]-1
                ok=MEM.iloc[i] & (ADV.iloc[i]>=20e6) & C.iloc[i-lb].notna() & C.iloc[i].notna()
                top=mom[ok].dropna().nlargest(N).index
                nw[top]=1.0/N
            turn=float((nw-w).abs().sum())
            eq*=1-turn*cost
            w=nw
        curve.append((t,eq))
    e=pd.Series(dict(curve))*10000
    y=(e.index[-1]-e.index[0]).days/365
    return e.iloc[-1], ((e.iloc[-1]/10000)**(1/y)-1)*100, ((e.cummax()-e)/e.cummax()).max()*100
