"""Entry-rule study for fast_premium: short puts, 2..7 DTE at fill, delta ~-0.20, held to expiry. Read-only on the AV store.
Decision on session D (closing chain), fill on D+1 (closing-snapshot chain = the only quote that day), settle at expiry close.
Rules: A current (sell limit = D bid..mid, fills at D+1 mark-half if >= limit); B market (always D+1 bid);
C theta limit (D premium re-priced one day later at unchanged spot & IV, minus half spread); D same close (sell D bid at D)."""
import glob,os,sys,math,random
import numpy as np,pandas as pd
AV='C:/Users/basti/Documents/ba2/common/cache/AlphaVantageOptionsProvider/'; PX='C:/Users/basti/Documents/ba2/common/cache/AlpacaHistoryOHLCVProvider/'
from math import log,sqrt,erf,exp
N=lambda x:.5*(1+erf(x/sqrt(2)))
def put(S,K,T,v,r=.04):
    if T<=0 or v<=0: return max(K-S,0)
    a=(log(S/K)+(r+v*v/2)*T)/(v*sqrt(T)); b=a-v*sqrt(T); return K*exp(-r*T)*N(-b)-S*N(-a)
syms=sys.argv[1].split(','); out=[]
for s in syms:
    u=pd.read_parquet(PX+s+'_1d.parquet'); u['Date']=pd.to_datetime(u['Date']); days=list(u['Date'].dt.strftime('%Y-%m-%d')); idx={d:i for i,d in enumerate(days)}
    for ed in sorted(glob.glob(AV+s+'/exp=*')):
        e=ed[-10:]
        if not '2020-01-10'<=e<='2025-12-31' or e not in idx: continue
        f=glob.glob(ed+'/*.parquet')
        if not f: continue
        d=pd.read_parquet(f[0],columns=['occ_symbol','option_type','strike','bar_date','bid','ask','iv','delta','volume'])
        d=d[(d.option_type=='put')&(d.bid>0)&(d.ask>=d.bid)]
        ei=idx[e]; settle_chain=None
        for back in (6,5,4,3,2):                       # decision sessions; fill the next one
            di=ei-back
            if di<1: continue
            D,F=days[di],days[di+1]; dte=(pd.Timestamp(e)-pd.Timestamp(F)).days
            if not 2<=dte<=7: continue
            c=d[(d.bar_date==D)&(d.delta<-.02)&(d.delta>-.45)&(d.bid>=.10)&(d.volume>0)]
            if c.empty: continue
            c=c.assign(k=(c.delta+.20).abs()).sort_values('k').iloc[0]
            if c.k>.08: continue
            g=d[(d.bar_date==F)&(d.occ_symbol==c.occ_symbol)]
            # spot in the chain's own (as-traded) basis from put-call-free inversion: use adjusted moves instead
            r1=u.Close[di+1]/u.Close[di]; rE=u.Close[ei]/u.Close[di]
            # as-traded spot solved from delta/iv of the chosen contract
            T=max((pd.Timestamp(e)-pd.Timestamp(D)).days,1)/365
            lo,hi=c.strike*.6,c.strike*2.2; mid=(c.bid+c.ask)/2
            for _ in range(50):
                m=(lo+hi)/2
                if put(m,c.strike,T,c.iv)>mid: lo=m
                else: hi=m
            S=(lo+hi)/2
            if not 1.0<S/c.strike<1.6: continue
            pay=max(c.strike-S*rE,0); half=(c.ask-c.bid)/2
            fb=float(g.bid.iloc[0]) if len(g) else None; fa=float(g.ask.iloc[0]) if len(g) else None
            theta=put(S,c.strike,max(T-1/365*(pd.Timestamp(F)-pd.Timestamp(D)).days,1/730),c.iv)-half
            out.append(dict(s=s,y=D[:4],D=D,dte=dte,K=c.strike,mid=mid,half=half,r1=r1-1,pay=pay,fb=fb,fa=fa,theta=max(theta,.05),bid=c.bid))
pd.DataFrame(out).to_parquet(sys.argv[2]); print(len(out))
