import sys, pathlib, unittest, datetime as dt, json, tempfile
from unittest.mock import patch
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]/"scripts"))
import us_bottom as ub
from us_bottom import evaluate, parse_options

class BottomTests(unittest.TestCase):
    def test_option_ratio_and_scope(self):
        d={"ratios":[{"name":"TOTAL PUT/CALL RATIO","value":"1.10"}],
           "SPX + SPXW + SPXO":[{"name":"OPEN INTEREST","call":100,"put":140}]}
        self.assertAlmostEqual(parse_options(d)["oi"],1.4)
        self.assertEqual(parse_options(d)["oiScope"],"SPX + SPXW + SPXO")
    def test_missing_options_do_not_pass(self):
        rows=[{"date":str(i),"spx":100,"vix":20} for i in range(280)]
        r=evaluate(rows)
        self.assertEqual(r["coverage"],65)
        self.assertFalse(r["correctionGate"])
        self.assertIsNone(r["rules"][3]["pass"])
        self.assertIsNone(r["rules"][4]["pass"])
        self.assertIsNone(r["rules"][5]["pass"])
    def test_crash_and_rebound(self):
        rows=[{"date":str(i),"spx":100,"vix":20,"pcr":.8,"oi":1.5,"oiScope":"SPX + SPXW"} for i in range(280)]
        for j in range(-20,-3):
            rows[j].update(spx=85,vix=36,pcr=1.3)
        for j in range(-3,0):
            rows[j].update(spx=91+j,vix=24,pcr=.8,oi=1.2-j*.05)
        r=evaluate(rows)
        self.assertTrue(r["correctionGate"])
        self.assertEqual(r["score"],100)
        self.assertEqual(r["coverage"],100)
        rows[-1]["oiScope"]="SPX + SPXW + SPXO"
        self.assertIsNone(evaluate(rows)["rules"][5]["pass"])
class SourceTests(unittest.TestCase):
    cutoff=dt.date(2026,12,3)

    def chart(self):
        start=self.cutoff-dt.timedelta(days=399)
        days=[start+dt.timedelta(days=i) for i in range(401)]
        return {"chart":{"result":[{"meta":{"symbol":"^GSPC","instrumentType":"INDEX","exchangeTimezoneName":"America/New_York"},
            "timestamp":[int(dt.datetime.combine(d,dt.time(21),dt.timezone.utc).timestamp()) for d in days],
            "indicators":{"quote":[{"close":[7000+i for i in range(401)]}]}}],"error":None}}

    def test_yahoo_checks_instrument_and_timezone(self):
        for field,value in [("symbol","SPY"),("instrumentType","ETF"),("exchangeTimezoneName","UTC")]:
            data=self.chart();data["chart"]["result"][0]["meta"][field]=value
            with self.assertRaises(ValueError):ub.parse_yahoo_spx(data)

    def test_chart_uses_exchange_date_and_skips_missing_close(self):
        data=self.chart();r=data["chart"]["result"][0]
        r["timestamp"]=[int(dt.datetime(2026,12,4,0,tzinfo=dt.timezone.utc).timestamp()),1796421600]
        r["indicators"]["quote"][0]["close"]=[7400,None]
        self.assertEqual(ub.parse_yahoo_spx(data),{"2026-12-03":7400})
        r["timestamp"].append(1)
        with self.assertRaises(ValueError):ub.parse_yahoo_spx(data)

    def test_price_fallback_recovers_full_history_and_excludes_future(self):
        def get(url):
            if url==ub.YAHOO_CHART:return json.dumps(self.chart())
            raise TimeoutError("source unavailable")
        with patch.object(ub,"get",side_effect=get):rows,url=ub.fred_series("SP500",self.cutoff)
        self.assertEqual(url,ub.YAHOO_CHART)
        self.assertEqual(max(rows),"2026-12-03")
        self.assertEqual(len(rows),400)
        report=evaluate([{"date":d,"spx":v} for d,v in sorted(rows.items())])
        self.assertIsNotNone(report["drawdown"])
        self.assertIsNotNone(report["correctionGate"])
        self.assertIsNone(report["rules"][3]["pass"])

    def test_stale_success_continues_to_fresher_provider(self):
        old="observation_date,SP500\n"+"\n".join(f"{self.cutoff-dt.timedelta(days=i+10)},7000" for i in range(300))
        def get(url):
            if url==ub.FRED+"SP500":return old
            if url==ub.YAHOO_CHART:return json.dumps(self.chart())
            raise OSError("unavailable")
        with patch.object(ub,"get",side_effect=get):rows,url=ub.fred_series("SP500",self.cutoff)
        self.assertEqual(url,ub.YAHOO_CHART)
        self.assertEqual(max(rows),"2026-12-03")

    def test_vix_uses_available_official_history_without_fred(self):
        csv="DATE,CLOSE\n"+"\n".join(f"{self.cutoff-dt.timedelta(days=i):%m/%d/%Y},20" for i in range(300))
        with patch.object(ub,"get",return_value=csv) as fetch:
            rows,url=ub.fred_series("VIXCLS",self.cutoff)
        fetch.assert_called_once_with(ub.VIX_CSV)
        self.assertEqual(url,ub.VIX_CSV)
        self.assertEqual(len(rows),300)

    def test_previous_prefers_newer_or_longer_verified_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=pathlib.Path(tmp);cache=folder/"cache.json";seed=folder/"seed.json"
            cache.write_text(json.dumps({"history":[{"date":"2026-11-25","spx":7000}]}))
            seed.write_text(json.dumps({"history":[{"date":"2026-12-03","spx":7400}]}))
            with patch.object(ub,"CACHE",cache),patch.object(ub,"SEED",seed),patch.object(ub,"OUT",folder/"missing"):
                self.assertEqual(ub.read_previous()["history"][-1]["date"],"2026-12-03")
                cache.write_text(json.dumps({"history":[{"date":"2026-12-02","spx":7300},{"date":"2026-12-03","spx":7400}]}))
                self.assertEqual(len(ub.read_previous()["history"]),2)

    def test_outage_preserves_date_and_marks_cached_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder=pathlib.Path(tmp)
            seed=folder/"seed.json";out=folder/"report.json";cache=folder/"cache"/"last.json"
            seed.write_text(json.dumps({"history":[{"date":"2026-11-25","spx":7182.78,"vix":28.29}]}))
            with patch.object(ub,"SEED",seed),patch.object(ub,"OUT",out),patch.object(ub,"CACHE",cache),patch.object(ub,"fred_series",side_effect=TimeoutError("unavailable")),patch.object(ub,"get",side_effect=OSError("unavailable")):
                ub.main()
            report=json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(report["date"],"2026-11-25")
            self.assertTrue(report["fallback"])
            self.assertEqual(report["sourceStatus"]["spx"]["mode"],"cached")
            self.assertIsNone(report["drawdown"])
            self.assertTrue(cache.exists())

if __name__=="__main__": unittest.main()
