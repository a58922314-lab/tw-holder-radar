"""Daily US market bottom watch. Missing or mismatched observations never pass."""
import csv, datetime as dt, io, json, math, pathlib, urllib.request, re, html
from concurrent.futures import ThreadPoolExecutor
from statistics import mean
from zoneinfo import ZoneInfo

FRED="https://fred.stlouisfed.org/graph/fredgraph.csv?id="
FRED_TABLE="https://fred.stlouisfed.org/data/"
VIX_CSV="https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
SPX_JSON="https://cdn.cboe.com/api/global/delayed_quotes/charts/historical/_SPX.json"
YAHOO_CHART="https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=2y&interval=1d"
CACHE=pathlib.Path(".us-bottom-cache/last.json")
SEED=pathlib.Path("us-bottom-seed.json")
CBOE="https://cdn.cboe.com/data/us/options/market_statistics/daily/"
OUT=pathlib.Path("data/us_bottom.json")
def get(url):
    req=urllib.request.Request(url,headers={"User-Agent":"Mozilla/5.0","Accept":"*/*"})
    with urllib.request.urlopen(req,timeout=12) as r:
        return r.read().decode("utf-8-sig")
def number(x):
    try:
        v=float(str(x).replace(",",""))
        return v if math.isfinite(v) and v>0 else None
    except (TypeError,ValueError): return None
def parse_options(data):
    ratios={r["name"]:number(r["value"]) for r in data["ratios"]}
    name=next((k for k in ("SPX + SPXW + SPXO","SPX + SPXW") if k in data),None)
    total=ratios.get("TOTAL PUT/CALL RATIO")
    if not total: raise ValueError("missing total PCR")
    oi=next((r for r in data.get(name,[]) if r.get("name")=="OPEN INTEREST"),{})
    c,p=number(oi.get("call")),number(oi.get("put"))
    return {"pcr":total,"equityPCR":ratios.get("EQUITY PUT/CALL RATIO"),"spxPCR":ratios.get(str(name)+" PUT/CALL RATIO"),"oi":p/c if c and p else None,"oiCall":c,"oiPut":p,"oiScope":name}
def evaluate(rows):
    n=len(rows)
    if not n: return None
    r=rows[-1]; price=r["spx"]; v=r.get("vix")
    def vals(key,k):
        a=[x.get(key) for x in rows[-k:]]
        return a if len(a)==k and all(x is not None for x in a) else None
    v20=vals("vix",20); v3=vals("vix",3); p20=vals("pcr",20); p11=vals("pcr",11); oi3=vals("oi",3)
    scope_ok=len({x.get("oiScope") for x in rows[-3:]})==1
    peak=max(v20) if v20 else None
    # Prior 20 completed sessions, excluding today. A confirmed rebound requires
    # three closes above the prior 20-session low (known before those closes).
    prior=rows[-23:-3]; low=min(x["spx"] for x in prior) if len(prior)==20 else None
    ma=mean(x["spx"] for x in rows[-20:]) if n>=20 else None
    pma=mean(p11[-10:]) if p11 else None
    prevma=mean(p11[:10]) if p11 else None
    drawdown=100*(price/max(x["spx"] for x in rows[-252:])-1) if n>=252 else None
    def test(available,condition): return bool(condition) if available else None
    rules=[
      ("VIX 近20日收盤曾達35",15,test(v20,peak is not None and peak>=35)),
      ("VIX 自高點回落至30以下",10,test(v20 and v,peak is not None and v is not None and peak>=35 and v<30)),
      ("VIX 連續3日低於25",15,test(v3,v3 is not None and max(v3)<25)),
      ("整體PCR近20日曾達1.1",10,test(p20,p20 is not None and max(p20)>=1.1)),
      ("PCR 10日均線高檔反轉",15,test(p20 and p11,p20 is not None and p11 is not None and max(mean(p20[i:i+10]) for i in range(11))>=1.1 and pma<prevma)),
      ("SPX系列OI比連續下降",10,test(oi3 and scope_ok,oi3 is not None and oi3[0]>oi3[1]>oi3[2])),
      ("近3日收盤守住此前20日低點",15,test(low is not None,low is not None and min(x["spx"] for x in rows[-3:])>low)),
      ("S&P 500 收盤站上MA20",10,test(ma is not None,ma is not None and price>ma))]
    score=sum(w for _,w,s in rules if s is True)
    coverage=sum(w for _,w,s in rules if s is not None)
    gate=None if n<271 else min(100*(x["spx"]/max(y["spx"] for y in rows[max(0,j-251):j+1])-1) for j,x in enumerate(rows) if j>=max(251,n-20))<=-10
    return {"date":r["date"],"score":score,"coverage":coverage,"drawdown":drawdown,"correctionGate":gate,"ma20":ma,"priorLow":low,"pcrMA10":pma,"vixPeak20":peak,"rules":[{"name":a,"weight":b,"pass":c} for a,b,c in rules],"latest":r}
def parse_yahoo_spx(data):
    """Read unadjusted S&P index closes; never substitute an ETF or live quote."""
    result=data["chart"]["result"][0]
    meta=result["meta"]
    if meta.get("symbol")!="^GSPC" or meta.get("instrumentType")!="INDEX":
        raise ValueError("unexpected S&P 500 instrument")
    if meta.get("exchangeTimezoneName")!="America/New_York":
        raise ValueError("unexpected exchange timezone")
    timestamps=result["timestamp"]
    closes=result["indicators"]["quote"][0]["close"]
    if len(timestamps)!=len(closes): raise ValueError("mismatched chart observations")
    rows={}
    for stamp,close in zip(timestamps,closes):
        value=number(close)
        if value is not None and stamp is not None:
            day=dt.datetime.fromtimestamp(stamp,ZoneInfo("America/New_York")).date().isoformat()
            rows[day]=value
    return rows


def fred_series(symbol, cutoff=None):
    # Try another provider when a source succeeds but returns stale history.
    cutoff=cutoff or dt.datetime.now(ZoneInfo("America/New_York")).date()
    errors=[]
    available=[]
    def accept(rows,url):
        rows={d:v for d,v in rows.items() if d<=cutoff.isoformat()}
        if len(rows)<271: raise ValueError("insufficient completed observations: "+str(len(rows)))
        available.append((rows,url))
        return (cutoff-dt.date.fromisoformat(max(rows))).days<=4
    def fred_csv():
        rows={}
        for r in csv.DictReader(io.StringIO(get(FRED+symbol))):
            date=r.get("observation_date") or r.get("DATE") or r.get("date")
            value=number(r.get(symbol))
            if date and value: rows[date]=value
        return rows
    def fred_table():
        raw=html.unescape(re.sub(r"<[^>]*>"," ",get(FRED_TABLE+symbol)))
        rows={d:number(v) for d,v in re.findall(r"(\d{4}-\d{2}-\d{2})\s+([0-9]+(?:\.[0-9]+)?)(?=\s|$)",raw)}
        return {d:v for d,v in rows.items() if v is not None}
    def cboe_vix():
        rows={}
        for r in csv.DictReader(io.StringIO(get(VIX_CSV))):
            d=dt.datetime.strptime(r["DATE"],"%m/%d/%Y").date().isoformat()
            v=number(r["CLOSE"])
            if v: rows[d]=v
        return rows
    def cboe_spx():
        rows={}
        for r in json.loads(get(SPX_JSON))["data"]:
            d=str(r.get("date") or r.get("datetime") or "")[:10]
            v=number(r.get("close"))
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}",d) and v: rows[d]=v
        return rows
    providers=[(FRED+symbol,fred_csv),(FRED_TABLE+symbol,fred_table)]
    if symbol=="VIXCLS": providers.insert(0,(VIX_CSV,cboe_vix))
    if symbol=="SP500":
        providers.extend([(SPX_JSON,cboe_spx),
                          (YAHOO_CHART,lambda:parse_yahoo_spx(json.loads(get(YAHOO_CHART))))])
    for url,fetch in providers:
        try:
            if accept(fetch(),url): return available[-1]
        except Exception as e: errors.append(url+": "+str(e))
    if available: return max(available,key=lambda pair:max(pair[0]))
    raise RuntimeError(symbol+": "+"; ".join(errors))

def read_previous():
    candidates=[]
    for path in (CACHE, OUT, SEED):
        try:
            data=json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data.get("history"),list) and data["history"]: candidates.append(data)
        except (OSError,ValueError,TypeError): pass
    return max(candidates,key=lambda d:(max(r["date"] for r in d["history"]),len(d["history"])),default={})
def main():
    now=dt.datetime.now(ZoneInfo("America/New_York"))
    # Do not include the ongoing regular session.
    cutoff=now.date() if now.hour>=18 else now.date()-dt.timedelta(days=1)
    errors=[]
    previous=read_previous()
    prev={r["date"]:r for r in previous.get("history",[]) if r.get("date")}
    sources={}
    series={}
    source_status={}
    for key,symbol in (("spx","SP500"),("vix","VIXCLS")):
        mode="downloaded"
        try: series[key],sources[key]=fred_series(symbol,cutoff)
        except Exception as e:
            mode="cached"
            errors.append(str(e))
            print("WARN:",e,flush=True)
            series[key]={d:r[key] for d,r in prev.items() if r.get(key) is not None}
            sources[key]=previous.get("sources",{}).get(key,"previous verified data")
        series[key]={d:v for d,v in series[key].items() if d<=cutoff.isoformat()}
        last=max(series[key],default=None)
        source_status[key]={"date":last,"count":len(series[key]),"mode":mode,"url":sources[key]}
        if last and (cutoff-dt.date.fromisoformat(last)).days>4:
            errors.append(symbol+": latest observation is stale ("+last+")")
    rows=[]
    for d,p in sorted(series["spx"].items()):
        if d>cutoff.isoformat(): continue
        r={"date":d,"spx":p,"vix":series["vix"].get(d)}
        old=prev.get(d,{})
        for k in ("pcr","equityPCR","spxPCR","oi","oiCall","oiPut","oiScope"):
            if old.get(k) is not None:r[k]=old[k]
        rows.append(r)
    if not rows:
        raise RuntimeError("No verified S&P 500 observations from sources or cache")
    def options(r):
        # Cache historical verified values; always recheck the latest three sessions.
        try:
            r.update(parse_options(json.loads(get(CBOE+r["date"]+"_daily_options"))))
        except Exception as e:
            return r["date"]+" CBOE: "+str(e)[:180]
        return None
    recent=rows[-30:]
    targets=[r for i,r in enumerate(recent) if i>=len(recent)-3 or r.get("pcr") is None or r.get("oi") is None]
    with ThreadPoolExecutor(max_workers=4) as pool:
        errors.extend(e for e in pool.map(options,targets) if e)
    # An independently published VIX value must not be attached to a different SPX date.
    report=evaluate(rows)
    report.update({"generatedAt":dt.datetime.now(dt.timezone.utc).isoformat(),"history":rows[-30:],"errors":errors,"sources":{**sources,"options":CBOE},"historyCount":len(rows),"sourceStatus":source_status,"fallback":len(rows)<271 or any(s["mode"]=="cached" for s in source_status.values()),"stale":(cutoff-dt.date.fromisoformat(report["date"])).days>4})
    # Store enough verified history for future price-source outages; public report is lightweight.
    CACHE.parent.mkdir(exist_ok=True)
    CACHE.write_text(json.dumps({**report,"history":rows[-300:]},ensure_ascii=False,allow_nan=False),encoding="utf-8")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(report,ensure_ascii=False,allow_nan=False),encoding="utf-8")
    print("US bottom: date",report["date"],"coverage",report["coverage"],"sessions",len(rows),"errors",len(errors),flush=True)
    for e in errors: print("WARN:",e,flush=True)
if __name__=="__main__": main()
