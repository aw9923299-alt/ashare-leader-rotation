"""Phase 21 unit, integration and causality checks with all sockets blocked."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit
import gzip
import json

from research.lake.offline import forbid_http


def setUpModule():
    global guard, audit, fut, storage, us, providers, pit, sync, backtest, study
    guard = forbid_http()
    audit = guard.__enter__()
    try:
        from research.lake import cn_futures as fut, phase21_storage as storage, us_equity_schema as us
        from research.lake import us_pit_factors as pit, us_providers as providers, us_equity_sync as sync
        from research.us_equity import binance_stocks_backtest as backtest
        from scripts.run_phase21_us_etf_study import study
    except BaseException:
        guard.__exit__(None,None,None)
        raise


def tearDownModule():
    try:
        assert audit["attempts"]==0
    finally:
        guard.__exit__(None,None,None)


class Sandbox(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


def open_daily(db,root,rows):
    us.write_daily(root,rows)
    return pit.rebuild_us_daily_pit_factors(root,db)


def minute_row(current,clock,price=100,code="NVDA",source="alpaca",volume=100):
    return us.minute(code,datetime.combine(current,clock,us.NY),10,source,
                     price,price,price,price,volume,price)


def split(event,current,code="NVDA",old=1,new=10):
    return dict(event_id=event,symbol=code,ex_date=current,split_from=old,split_to=new,
                adj_type="forward",source="alpaca")


def dividend(event,current,cash=1,code="NVDA"):
    return dict(event_id=event,symbol=code,ex_date=current,cash_amount=cash,div_type="cash",
                currency="USD",source="alpaca")


class FuturesTests(Sandbox):
    def test_zero_volume_missing_ohlc_and_settlement_fallback(self):
        contract = dict(contract_code="CU2502.SHF", underlying="CU", exchange="SHFE",
                        multiplier=5, list_date=date(2024,1,1), delist_date=date(2025,2,15))
        contracts = {contract["contract_code"]: contract}
        raw = dict(ts_code=contract["contract_code"], trade_date="20250106", open=None, high=None,
                   low=None, close=None, amount=None, vol=0, oi=10, settle=102, pre_settle=100)
        row, = fut.daily_rows([raw], date(2025,1,6), "SHFE", contracts)
        fut.validate_daily([row])
        self.assertEqual(tuple(row[k] for k in ("open","high","low","close","amount")),
                         (None,None,None,None,0.0))
        blank, = fut.daily_rows([dict(raw,close="",amount=" ")], date(2025,1,6), "SHFE", contracts)
        self.assertEqual(blank,row)
        with self.assertRaisesRegex(ValueError,"Missing close"):
            list(fut.daily_rows([dict(raw,vol=1,open=100,high=103,low=99)], date(2025,1,6),
                                "SHFE", contracts))
        with self.assertRaisesRegex(ValueError,"Inconsistent futures high and low"):
            list(fut.daily_rows([dict(raw,vol=1,amount=1,open=100,high=99,low=98,close=99)],
                                date(2025,1,6), "SHFE", contracts))
        with self.assertRaisesRegex(ValueError,"invalid close"):
            fut.validate_daily([dict(row,vol=1,open=100,high=103,low=99)])
        with self.assertRaisesRegex(ValueError,"invalid high"):
            fut.validate_daily([dict(row,open=100,high=99)])
        dce_contract = dict(contract,contract_code="LH2503.DCE",underlying="LH",exchange="DCE")
        dce_contracts = {dce_contract["contract_code"]:dce_contract}
        sentinel = dict(raw,ts_code=dce_contract["contract_code"],open=0,high="0.0",low=0,
                        close=raw["settle"],amount=0)
        normalized = fut.normalize_untraded_quotes([sentinel],dce_contracts)
        dce, = fut.daily_rows(normalized,date(2025,1,6),"DCE",dce_contracts)
        fut.validate_daily([dce])
        self.assertEqual(tuple(dce[k] for k in ("open","high","low","close")),
                         (None,None,None,raw["settle"]))
        with self.assertRaisesRegex(ValueError,"Invalid futures open"):
            list(fut.daily_rows([sentinel],date(2025,1,6),"DCE",dce_contracts))
        for malformed in (dict(sentinel,vol=1,close=None),dict(sentinel,amount=1),dict(sentinel,close=101)):
            self.assertEqual(fut.normalize_untraded_quotes([malformed],dce_contracts),[malformed])
        from research.lake.schemas import FUT_BARS, ROLL_PHASE21

        next_row = dict(row,trade_date=date(2025,1,7),settle=103)
        mapping = list(fut.roll_map([row,next_row],contracts))
        storage.upsert(self.root/"cn_futures/daily_bars/exchange=SHFE/year=2025/part.parquet",
                       FUT_BARS,("trade_date","contract_code"),[row,next_row])
        storage.upsert(self.root/"cn_futures/dominant_map/part.parquet",
                       ROLL_PHASE21,("trade_date","underlying"),mapping)
        with storage.open_catalog(self.root) as db:
            storage.register_phase20(db,self.root)
            fut.register_futures(db,self.root)
            self.assertEqual(db.execute("SELECT open,close,settle,cont_close FROM v_cn_futures_dominant_bars").fetchone(),
                             (None,None,103.,103.))

    def test_sync_causal_roll_and_resume_per_day(self):
        class MockClient:
            def __init__(self):
                self.calls = []
            def query(self,api,params,fields):
                self.calls.append((api,params))
                if api=="fut_basic":
                    if params["exchange"]!="SHFE":
                        return []
                    return [dict(ts_code=f"CU25{i:02}.SHF",fut_code="CU",exchange="SHFE",
                                 multiplier=None,per_unit=5,list_date="20240102",
                                 delist_date=f"2025{i:02}15",quote_unit="元/吨")
                            for i in (2,3,4)]
                current = params["trade_date"]
                if api=="fut_wsr":
                    return [dict(trade_date=current,symbol="CU",warehouse=name,vol=vol,unit="吨",
                                 wh_id=site,area=region,fut_name=futures_name)
                            for name,site,region,vol,futures_name in
                            (("A","001","甲",10,"铜"),("A","001","甲",10,"铜"),
                             ("A","001","甲",99,"铜（BC）"),("A","002","乙",5,"铜"),("合计","","",50,"铜"))]
                if params["exchange"]=="SHFE":
                    return []
                ix = int(current[-2:])-6
                bars = []
                for j,(code,p,vol) in enumerate((("CU2502.SHF",100,90),("CU2503.SHF",120,70),
                                                  ("CU2504.SHF",140,30),("CU.SHF",99,20))):
                    oi = ((150,150,50),(20,200,100),(800,1,0),(1000,2,0))[ix][j%3]
                    bars.append(dict(ts_code=code,trade_date=current,open=p,high=p,low=p,close=p,settle=p,
                                     pre_settle=p,vol=vol,oi=oi,amount=200))
                return bars

        client = MockClient()
        start,end = date(2025,1,6),date(2025,1,9)
        counts = fut.synchronize(self.root,client,["CU"],start,end)
        self.assertEqual(counts,dict(contracts=3,daily_bars=12,dominant_map=3,warehouse_receipts=4))
        calls = [p for api,p in client.calls if api=="fut_daily"]
        self.assertEqual(calls,[dict(trade_date=f"202501{i:02}",exchange=venue)
                                for i in (6,7,8,9) for venue in ("SHFE","SHF")])
        with storage.open_catalog(self.root) as db:
            self.assertEqual(db.execute("SELECT DISTINCT multiplier FROM v_cn_futures_contracts").fetchall(),[(5.,)])
            data = db.execute("""
                SELECT dominant_contract, next_contract,is_roll_day,oi_as_of,close,cont_close,cont_ret
                FROM v_cn_futures_dominant_bars ORDER BY trade_date
            """).fetchall()
            self.assertEqual([r[:5] for r in data],[
                ("CU2502.SHF","CU2503.SHF",False,date(2025,1,6),100.),
                ("CU2503.SHF","CU2504.SHF",True,date(2025,1,7),120.),
                ("CU2503.SHF","CU2504.SHF",False,date(2025,1,8),120.),
            ])
            self.assertTrue(all(abs(row[5]-100)<1e-10 for row in data))
            self.assertAlmostEqual(data[1][6],0)
            self.assertEqual(db.execute("SELECT min(total_vol),max(total_vol) FROM v_cn_futures_inventory_signals").fetchone(),
                             (15.,15.))
            self.assertEqual(db.execute("SELECT count(*) FROM sync_watermarks").fetchone(),(4,))
        client.calls.clear()
        self.assertEqual(fut.synchronize(self.root,client,["CU"],start,end,resume=True),counts)
        self.assertTrue(all(api=="fut_basic" for api,_ in client.calls))

    def test_warehouse_conflict_duplicate_bars_and_invalid_settle(self):
        values = [dict(trade_date="20250106",symbol="CU",warehouse="A",vol=3,unit="吨")]
        other = values+[dict(values[0],warehouse="B",unit="千克")]
        with self.assertRaisesRegex(ValueError,"Mixed warehouse units"):
            fut.warehouse(other,"20250106","CU")
        row = dict(trade_date=date(2025,1,6),contract_code="CU2502.SHF",underlying="CU",exchange="SHFE",
                   open=100,high=105,low=97,close=102,settle=100,pre_settle=99,vol=10,oi=20,
                   amount=1000,multiplier=5,margin_rate=None)
        with self.assertRaisesRegex(ValueError,"duplicate"):
            fut.validate_daily([row,row])
        with self.assertRaisesRegex(ValueError,"settle"):
            fut.validate_daily([dict(row,settle=0)])


class USLakeTests(Sandbox):
    def test_resume_skips_completed_window_and_rebuilds_identical_factors(self):
        from datetime import time

        class MockProvider:
            name = "alpaca"

            def __init__(self, fail=False):
                self.fail = fail
                self.requests = []
                self.actions_called = []

            def minutes(self, symbols, left, right, conn, *, flat=False):
                self.requests.append((left,right))
                if self.fail and len(self.requests)==2:
                    raise providers.ProviderError("Simulated disconnect")
                days = [left+timedelta(days=i) for i in range((right-left).days+1)]
                yield [minute_row(d,time(9,30),100,code=s) for d in days if d.weekday()<5 for s in symbols]

            def actions(self,symbols,left,right):
                self.actions_called.append((left,right))
                yield False, dividend("correction",right,1)

        start,end = date(2025,1,14),date(2025,1,28)
        failed = MockProvider(fail=True)
        with self.assertRaisesRegex(providers.ProviderError,"Simulated disconnect"):
            sync.synchronize_us(self.root/"resume",failed,["NVDA"],start,end,"both")
        first,second = failed.requests
        receipt_path = self.root/"resume/us_equity/checkpoints/alpaca"/f"{first[0]}_{first[1]}.json"
        receipt = json.loads(receipt_path.read_bytes())
        self.assertEqual((receipt["left"],receipt["right"],receipt["timeframe"]),(*map(str,first),"both"))
        self.assertEqual((len(receipt["symbols_sha256"]),receipt["rows"]["raw_bars_1d"]),(64,5))
        resumed, fresh = MockProvider(),MockProvider()
        counts,_ = sync.synchronize_us(self.root/"resume",resumed,["NVDA"],start,end,"both",resume=True)
        fresh_counts,_ = sync.synchronize_us(self.root/"fresh",fresh,["NVDA"],start,end,"both")
        self.assertEqual(resumed.requests,fresh.requests[1:])
        self.assertEqual(resumed.requests[0],second)
        self.assertEqual(counts,fresh_counts)
        factors = "us_equity/derived/daily_pit_factors.parquet"
        expected = (self.root/"fresh"/factors).read_bytes()
        self.assertEqual((self.root/"resume"/factors).read_bytes(),expected)
        retry = MockProvider()
        sync.synchronize_us(self.root/"resume",retry,["NVDA"],start,end,"both",resume=True)
        self.assertEqual(retry.requests,[fresh.requests[-1]])
        self.assertEqual(retry.actions_called,[(start,end)])
        self.assertEqual((self.root/"resume"/factors).read_bytes(),expected)

    def test_pit_prefix_same_day_split_dividend_and_future_append(self):
        days = [date(2024,6,i) for i in (7,10,11)]
        prices = [1000,99,97]
        from datetime import time
        bars = [minute_row(current,time(9,30),price) for current,price in zip(days,prices,strict=True)]
        us.write_minutes(self.root,bars)
        with storage.open_catalog(self.root) as db:
            storage.upsert(self.root/"us_equity/corp_actions/splits.parquet",us.SPLITS,("event_id",),[split("s",days[1])])
            target = self.root/"us_equity/corp_actions/dividends.parquet"
            storage.upsert(target,us.DIVIDENDS,("event_id",),[dividend("d",days[1])])
            open_daily(db,self.root,list(us.daily_from_rth(bars)))
            query = """
               SELECT raw_close,adj_close,adj_volume,tr_close FROM pit_bars_1m('NVDA',DATE '2024-06-07',?)
               ORDER BY ts_utc
            """
            pre = db.execute(query,[days[0]]).fetchall()
            day2 = db.execute(query,[days[1]]).fetchall()
            self.assertEqual(pre,[(1000.,1000.,100.,1000.)])
            for expected, measured in zip((1000,99,1000,1000),day2[0],strict=True):
                self.assertAlmostEqual(measured,expected,places=10)
            self.assertAlmostEqual(day2[1][-1],1000,places=10)
            storage.upsert(target,us.DIVIDENDS,("event_id",),[dividend("later",days[2],2)])
            pit.rebuild_us_daily_pit_factors(self.root,db,changed_from=days[2])
            self.assertEqual(db.execute(query,[days[1]]).fetchall(),day2)
            self.assertEqual(db.execute(query,[days[0]]).fetchall(),pre)
            self.assertAlmostEqual(db.execute(query,[days[2]]).fetchall()[2][-1],1000,places=10)
            self.assertEqual(pit.audit_us_lake_quality(db),[])
            self.assertEqual(db.execute("SELECT count(*) FROM pit_bars_1d('NVDA',DATE '2024-06-07',DATE '2024-06-10')").fetchone(),(2,))

    def test_quality_jump_sparse_grid_and_no_synthetic_disk_rows(self):
        from datetime import time
        dates = [date(2024,11,i) for i in (26,27,29)]
        rows = [minute_row(d,time(9,30),p) for d,p in zip(dates,(100,160,161),strict=True)]
        rows += [minute_row(dates[-1],time(9,32),162),minute_row(dates[-1],time(14),999)]
        us.write_minutes(self.root,rows)
        with storage.open_catalog(self.root) as db:
            open_daily(db,self.root,list(us.daily_from_rth(rows)))
            issues = pit.audit_us_lake_quality(db)
            self.assertEqual([r["trading_date"] for r in issues],[dates[1]])
            self.assertAlmostEqual(issues[0]["return_pct"],60)
            grid = pit.densify_rth_minute_grid(db,"NVDA",dates[-1]).to_pylist()
            self.assertEqual(len(grid),210)
            self.assertEqual((grid[1]["close"],grid[1]["volume"],grid[1]["observed"]),(161.,0.,False))
            self.assertEqual(grid[2]["close"],162.)
            self.assertEqual(db.execute("SELECT count(*) FROM v_us_raw_bars_1m").fetchone(),(5,))
            self.assertEqual(db.execute("SELECT close FROM v_us_selected_1d WHERE trading_date=?",[dates[-1]]).fetchone(),(162.,))

    def test_dual_source_raw_storage_and_corporate_action_backfill(self):
        from datetime import time
        current = date(2024,6,14)
        calls = []
        class MockProvider:
            def __init__(self,name,cash):
                self.name,self.cash = name,cash
            def minutes(self,symbols,start,end,conn,*,flat=False):
                yield [minute_row(d,time(9,30),p,source=self.name)
                       for d,p in ((current-timedelta(days=1),100),(current,99)) if start<=d<=end]
            def actions(self,symbols,start,end):
                calls.append((start,end))
                yield False,dict(dividend(self.name+":d",current,self.cash),source=self.name)
        for provider in (MockProvider("massive",2),MockProvider("alpaca",1),MockProvider("alpaca",1.2)):
            counts,_ = sync.synchronize_us(self.root,provider,["NVDA"],current,current,"both")
            self.assertEqual(counts["raw_bars_1m"],1)
        self.assertEqual(calls[-1],(current-timedelta(days=7),current))
        with storage.open_catalog(self.root) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM v_us_raw_bars_1m").fetchone(),(2,))
            self.assertEqual(db.execute("SELECT source FROM v_us_selected_1m").fetchone(),("alpaca",))
            self.assertEqual(db.execute("SELECT cash_amount FROM v_us_selected_dividends").fetchone(),(1.2,))
            self.assertAlmostEqual(db.execute("SELECT p_total FROM v_us_daily_pit_factors WHERE trading_date=?",
                                              [current]).fetchone()[0],.988)


class ProviderTests(Sandbox):
    def test_alpaca_raw_sip_and_corporate_payload(self):
        calls = []
        def transport(request,*,timeout):
            parsed = urlsplit(request.full_url)
            calls.append((parsed.path,parse_qs(parsed.query)))
            if parsed.path.endswith("bars"):
                page = len(calls)
                return BytesIO(json.dumps({"bars":{"NVDA":[dict(t=f"2024-06-10T13:{29+page}:00Z",
                        o=100,h=100,l=100,c=100,v=20,n=1,vw=100)]},
                        "next_page_token":"cursor" if page==1 else None}).encode())
            return BytesIO(json.dumps({"corporate_actions":{"forward_splits":[
                dict(id="split",symbol="NVDA",ex_date="2024-06-10",old_rate=1,new_rate=10)]}}).encode())
        adapter = providers.Alpaca("mock-key","mock-secret",http=providers.Http(transport))
        current = date(2024,6,10)
        rows, = adapter.minutes(["NVDA"],current,current)
        self.assertEqual(len(rows),2)
        for _,query in calls:
            self.assertEqual((query["adjustment"],query["feed"]),(["raw"],["sip"]))
        self.assertEqual(calls[1][1]["page_token"],["cursor"])
        is_split,record = next(adapter.actions(["NVDA"],current,current))
        self.assertTrue(is_split)
        self.assertEqual(record["split_to"],10)
        self.assertEqual(calls[-1][0],"/v1/corporate-actions")

    def test_massive_cursor_and_unadjusted_cash_amount(self):
        calls = []
        current = date(2024,6,10)
        def transport(request,*,timeout):
            parsed = urlsplit(request.full_url)
            calls.append(parsed)
            if "/aggs/" in parsed.path:
                next_url = ("https://api.polygon.io"+parsed.path+"?cursor=abc&apiKey=echo&adjusted=true")
                result = dict(t=1718026200000,o=100,h=100,l=100,c=100,v=10,n=1)
                return BytesIO(json.dumps(dict(status="OK",results=[result] if len(calls)==1 else [],
                    next_url=next_url if len(calls)==1 else None)).encode())
            return BytesIO(json.dumps(dict(status="OK",results=[] if parsed.path.endswith("splits") else [
                dict(id="div",ticker="NVDA",ex_dividend_date=str(current),cash_amount=1,
                     split_adjusted_cash_amount=.10,currency="USD")])).encode())
        provider = providers.Massive("mock-key",http=providers.Http(transport))
        records, = provider.minutes(["NVDA"],current,current)
        self.assertEqual(records[0]["trading_date"],current)
        self.assertTrue(all(p.netloc=="api.massive.com" and parse_qs(p.query)["adjusted"]==["false"] for p in calls))
        self.assertNotIn("apiKey",calls[-1].query)
        is_split,action = next(provider.actions(["NVDA"],current,current))
        self.assertFalse(is_split)
        self.assertEqual(action["cash_amount"],1)

    def test_massive_flat_files_nanoseconds_and_s3_signature(self):
        seen = []
        def transport(request,*,timeout):
            seen.append((request.full_url,request.get_header("Authorization")))
            raw = ("ticker,volume,open,close,high,low,window_start,transactions\n"
                   "SPY,100,99,100,101,98,1718026200000000000,12\n"
                   "NVDA,50,100,100,100,100,1718026200000000000,3\n")
            return BytesIO(gzip.compress(raw.encode()))
        provider = providers.Massive("api","s3-key","s3-secret",http=providers.Http(transport))
        current = date(2024,6,10)
        with storage.open_catalog(self.root) as db:
            rows, = provider.minutes(["SPY"],current,current,db,flat=True)
        self.assertEqual((rows[0]["symbol"],rows[0]["session"],rows[0]["trades"]),("SPY",1,12))
        self.assertEqual(rows[0]["ts_utc"],datetime(2024,6,10,13,30,tzinfo=timezone.utc))
        self.assertEqual(seen[0][0],"https://files.massive.com/flatfiles/us_stocks_sip/minute_aggs_v1/2024/06/2024-06-10.csv.gz")
        self.assertTrue(seen[0][1].startswith("AWS4-HMAC-SHA256 Credential=s3-key/"))
        self.assertNotIn("s3-secret",seen[0][1])


class ReplayTests(Sandbox):
    def test_fee_boundary_cash_and_sell_settlement(self):
        d = backtest.dec
        rules = backtest.Frictions()
        self.assertEqual([rules.fee(d(v)) for v in ("349.99","350","350.01")],
                         [d(".35"),d(".35"),d(".35001")])
        account = backtest.Account(cash=d("350.35"))
        self.assertEqual(rules.max_affordable_notional(account.cash),d("350"))
        self.assertGreater(account.buy(0,"SPY",100,350),0)
        self.assertEqual(account.cash,0)
        self.assertGreater(account.sell(1,"SPY",100,0,exit_position=True),0)
        self.assertEqual(account.buy(1,"QQQ",100,1000),0)
        self.assertEqual(account.cash,0)
        expected = account.unsettled_queue[2]
        self.assertGreater(expected,0)
        account.release(2)
        self.assertEqual(account.cash,expected)
        self.assertEqual(account.unsettled_queue[2],0)

    def test_split_dividend_withholding_and_rebalance_minimum(self):
        d = backtest.dec
        account = backtest.Account(cash=d(0),positions={"NVDA":d(2)})
        account.corporate_actions(9,[("NVDA",1,10)],[("NVDA",d("1.25"))])
        self.assertEqual(account.positions["NVDA"],20)
        self.assertEqual(account.dividend_queue[14],d("17.50"))
        self.assertEqual(account.ledger[-1][-1],d("7.50"))
        account.release(13)
        self.assertEqual(account.cash,0)
        account.release(14)
        self.assertEqual(account.cash,d("17.50"))
        self.assertEqual(account.sell(14,"NVDA",10,4),0)
        self.assertEqual(account.sell(14,"NVDA",10,0,exit_position=True),20)

    def test_minute_mode_rates_and_no_silent_proxy_for_partial_minutes(self):
        from datetime import time
        current = date(2024,6,10)
        with storage.open_catalog(self.root) as db:
            stamps = (time(9,35),time(15,45),time(15,50),time(15,59))
            rows = [minute_row(current,t,p,s) for s in ("SPY","QQQ") for t,p in zip(stamps,(99,100,101,102),strict=True)]
            open_daily(db,self.root,list(us.daily_from_rth(rows)))
            self.assertEqual(backtest.load_tape(db,current,current,("SPY","QQQ")).execution_granularity,"daily_proxy")
            us.write_minutes(self.root,[r for r in rows if r["symbol"]=="SPY"])
            pit.register_us_views(db,self.root)
            with self.assertRaisesRegex(ValueError,"Missing executable SIP"):
                backtest.load_tape(db,current,current,("SPY","QQQ"))
            us.write_minutes(self.root,rows)
            pit.register_us_views(db,self.root)
            tape = backtest.load_tape(db,current,current,("SPY","QQQ"))
            self.assertEqual(tape.execution_granularity,"minute")
            self.assertEqual(tuple(m[current]["SPY"] for m in (tape.buy,tape.signal,tape.sell,tape.close)),(99,100,101,102))

    def test_end_to_end_daily_proxy_splits_is_oos_and_permutations(self):
        from datetime import time
        days = [date(2020,1,1)+timedelta(days=i) for i in range(700)
                if (date(2020,1,1)+timedelta(days=i)).weekday()<5]
        with storage.open_catalog(self.root) as db:
            rows = [minute_row(current,time(15,59),50+i*(.12+j/100)+i%9,code)
                    for i,current in enumerate(days) for j,code in enumerate(backtest.ETF_POOL)]
            open_daily(db,self.root,list(us.daily_from_rth(rows)))
            outcome = study(db,self.root/"out",days[130],days[300],days[-1],"auto","monthly",backtest.dec(".30"))
            self.assertEqual(outcome["execution_granularity"],"daily_proxy")
            self.assertEqual(len(outcome["results"]),8)
            self.assertEqual(outcome["market_http_requests"],0)
            self.assertEqual(outcome["oos_comparisons"]["spy_buy_hold"]["draws"],200)
            self.assertTrue((self.root/"out/phase21_fills_and_dividends.csv").is_file())
