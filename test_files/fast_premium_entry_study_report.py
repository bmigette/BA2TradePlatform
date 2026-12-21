import pandas as pd,numpy as np,glob
d=pd.concat([pd.read_parquet(f) for f in glob.glob('es_*.parquet')]); d=d.drop_duplicates(['s','D','dte','K']); vol='PLTR MU NVDA AMD DELL INTC SMCI SNAP UBER TSLA COIN MSTR SOFI HOOD RIVN MARA AAL CCL ROKU DKNG ABNB SHOP CRWD NET DDOG'.split()
d['wk']=pd.to_datetime(d.D).dt.to_period('W').astype(str); n0=len(d); q=d.dropna(subset=['fb'])
def rep(name,x,px):
    r=(x[px]-x.pay)*100; c=(x[px]-x.pay)/x.K*100; w=c.groupby(x.wk).mean(); t=w.mean()/(w.std()/np.sqrt(len(w)))
    return dict(rule=name,n=len(x),fill=round(100*len(x)/n,0),usd=round(r.mean(),1),pct_strike=round(c.mean(),3),win=round(100*(r>0).mean()),worst=round(c.min(),1),r1=round(100*x.r1.mean(),2),t_week=round(t,1),keep=round(100*(1-x.pay.sum()/x[px].sum())))
for lab,z in (('ALL',d),('VOLATILE',d[d.s.isin(vol)]),('CALM',d[~d.s.isin(vol)])):
  for dl,zz in (('2-3',z[z.dte<=3]),('4-7',z[z.dte>=4]),('2-7',z)):
    n=len(zz); f=zz.dropna(subset=['fb'])
    R=[rep('A limit at D bid',f[f.fb>=f.bid-1e-9],'fb'),rep('A2 limit at D mid',f[f.fb>=f.mid-1e-9],'fb'),rep('B next-day bid, any',f,'fb'),rep('B10 next-day bid>=.10',f[f.fb>=.10-1e-9],'fb'),rep('C theta-adjusted limit',f[f.fb>=f.theta-1e-9],'fb'),rep('D sold at D close',zz,'bid')]
    if dl=='2-7' or lab=='VOLATILE': print(lab,dl,n); print(pd.DataFrame(R).to_string(index=False))
f=d[d.s.isin(vol)].dropna(subset=['fb']); 
for nme,x,px in (('A',f[f.fb>=f.bid-1e-9],'fb'),('B10',f[f.fb>=.1-1e-9],'fb'),('D',f,'bid')): print('volatile by year %strike',nme,((x[px]-x.pay)/x.K*100).groupby(x.y).mean().round(3).to_dict())
