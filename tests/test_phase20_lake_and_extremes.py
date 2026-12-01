"""Offline Phase 20 contract, factor and accounting regression tests."""
from datetime import date, datetime, timedelta
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from research.lake.offline import forbid_http


def setUpModule():
    global guard, network_audit, np, pa, duckdb, catalog, schemas, build, wilder_rsi, state_sql, exact_tick
    guard = forbid_http()
    network_audit = guard.__enter__()
    try:
        import numpy as np
        import pyarrow as pa
        import duckdb
        from research.lake import catalog, schemas, build
        from research.lake.factors import wilder_rsi
        from research.v2.phase20_extremes_resonance import state_sql
        from research.v2.phase20_satellite import exact_tick
    except Exception:
        guard.__exit__(None, None, None)
        raise


def tearDownModule():
    guard.__exit__(None, None, None)


class LakeTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.conn = catalog.connect()
        self.addCleanup(self.conn.close)

    def write(self, name, rows, **parts):
        build.write_table(self.root, name, rows, **parts)

    def test_numpy_parity_and_boolean_membership(self):
        symbols = [f"{j:06}.SZ" for j in range(50)]
        dates = [date(2020,1,1) + timedelta(days=i) for i in range(20)]
        shape = len(dates),len(symbols)
        matrix = np.arange(np.prod(shape),dtype=float).reshape(shape)/100+5
        panel = dict(dates=np.array([d.strftime("%Y%m%d") for d in dates]),codes=np.array(symbols))
        for ix, field in enumerate(build.FIELDS.values()):
            panel[field] = matrix + ix
        panel["open"][0,0] = np.nan
        panel["is_open"] = np.indices(shape).sum(axis=0)%3!=0
        panel[build.MEMBER["PIT300"]] = np.indices(shape).sum(axis=0)%4!=0
        build.write_bars(self.root,"cn_equity_pit300_bars",panel,build.FIELDS | {"is_open":"is_open"})
        build.write_members(self.root,"PIT300",panel)
        catalog.register_views(self.conn,self.root)
        result = build.sample_parity(self.conn,{"PIT300":panel})
        self.assertEqual(result["PIT300"]["sample_rows"],1000)
        self.assertTrue(all(v==0 for v in result["PIT300"]["max_abs_error"].values()))
        panel["vol"][5,5] += 1e-9
        with self.assertRaisesRegex(ValueError, "vol parity"):
            build.sample_parity(self.conn,{"PIT300":panel})

    def test_signed_etf_split_terms_are_preserved(self):
        actions = {"513100.SH":[dict(type="split",ex_date="20220114",ann_date="20220104",
                                      ratio_numerator=5,ratio_denominator=1)]}
        row, = build.corporate_actions({},actions)
        self.assertEqual(row["ratio"],5.)
        self.assertEqual(row["ex_date"],date(2022,1,14))
        self.assertEqual(row["ann_date"],date(2022,1,4))

    def test_sharded_sql_preserves_the_unbroken_price_window(self):
        from research.lake.factors import features_sql, materialize_features, register_wilder

        symbols = np.array(["000001.SZ","600001.SH"])
        days = [date(2019,12,1)+timedelta(days=i) for i in range(70)]
        matrix = np.arange(140,dtype=float).reshape(70,2)/100+10
        panel = {field:matrix for field in build.FIELDS.values()}
        panel.update(dates=np.array([d.strftime("%Y%m%d") for d in days]), codes=symbols,
                     is_open=np.ones((70,2),dtype=bool), is_csi300_pit=np.ones((70,2),dtype=bool),
                     adj_factor=np.ones((70,2)))
        build.write_bars(self.root,"cn_equity_pit300_bars",panel,build.FIELDS | {"is_open":"is_open"})
        build.write_members(self.root,"PIT300",panel)
        self.write("cn_equity_instruments",[dict(ts_code=c,name=c,industry="测试",is_star=False) for c in symbols])
        catalog.register_views(self.conn,self.root)
        register_wilder(self.conn)
        start,end="2020-01-01","2020-02-08"
        columns="trade_date, ts_code, ma20, rsi14, ret60"
        where=f"WHERE trade_date>=DATE '{start}' ORDER BY trade_date, ts_code"
        expected=self.conn.execute(f"{features_sql('PIT300_ex688',end)} SELECT {columns} FROM factors {where}").fetchall()
        materialize_features(self.conn,"PIT300_ex688",start,end)
        actual=self.conn.execute(f"SELECT {columns} FROM phase20_features {where}").fetchall()
        self.assertEqual(actual,expected)
        self.assertTrue(any(row[-1] is not None for row in actual))

    def test_us_split_then_cash_dividend_are_asof_and_preserve_raw(self):
        symbol="US"
        first=date(2020,1,2)
        third=date(2020,1,6)
        fourth=date(2020,1,7)
        rows=[dict(ts_utc=datetime(d.year,d.month,d.day,20),trade_date_ny=d,symbol=symbol,
                   open=p,high=p,low=p,close=p,volume=100,vwap=p)
              for d,p in [(first,100),(third,50),(fourth,49)]]
        self.write("us_equity_daily_bars",rows,year=2020)
        # 00:15 UTC is the prior calendar day in New York.
        minute=dict(rows[0],ts_utc=datetime(2020,1,3,0,15))
        self.write("us_equity_min_bars",[minute],symbol=symbol,year=2020)
        self.write("us_equity_corp_actions",[
            dict(symbol=symbol,ex_date=third,action_type="split",split_from=1,split_to=2),
            dict(symbol=symbol,ex_date=fourth,action_type="dividend",cash_amount=1),
        ])
        disk=schemas.DATASETS["us_equity_daily_bars"].place(self.root,year=2020).read_bytes()
        catalog.register_views(self.conn,self.root)
        self.conn.execute("SET VARIABLE as_of_date = DATE '2020-01-02'")
        actual=self.conn.execute("SELECT close, adj_close, adj_volume FROM v_us_equity_pit_bars").fetchall()
        self.assertEqual(actual,[(100,100,100),(100,100,100)])
        self.assertEqual(self.conn.execute(
            "SELECT adj_close,adj_volume FROM us_equity_pit_daily(DATE '2020-01-06') ORDER BY trade_date_ny"
        ).fetchall(),[(50,200),(50,100)])
        self.conn.execute("SET VARIABLE as_of_date = DATE '2020-01-07'")
        self.assertEqual(self.conn.execute("""
            SELECT close,adj_close,adj_volume FROM v_us_equity_pit_bars
            WHERE resolution='daily' ORDER BY trade_date_ny
        """).fetchall(),[(100,49,200),(50,49,100),(49,49,100)])
        self.assertEqual(disk,schemas.DATASETS["us_equity_daily_bars"].place(self.root,year=2020).read_bytes())
        with self.assertRaisesRegex(ValueError,"New York trade date"):
            self.write("us_equity_min_bars",[dict(minute,trade_date_ny=date(2020,1,3))],symbol=symbol,year=2020)

    def test_futures_execution_view_uses_real_roll_contract(self):
        d1,d2=date(2020,1,2),date(2020,1,3)
        def bar(d,contract,p):
            return dict(trade_date=d,contract_code=contract,underlying="IF",exchange="CFFEX",open=p,high=p+1,
                        low=p-1,close=p,settle=p,pre_settle=p,vol=10,oi=20,amount=30,multiplier=300,margin_rate=.1)
        data=[bar(d1,"IF2001",100),bar(d2,"IF2001",103),bar(d2,"IF2002",112)]
        self.write("cn_futures_daily_bars",data,exchange="CFFEX",year=2020)
        self.write("cn_futures_dominant_map",[
            dict(trade_date=d1,underlying="IF",dominant_contract="IF2001",next_contract="IF2002"),
            dict(trade_date=d2,underlying="IF",dominant_contract="IF2002",next_contract=None,roll_ratio=1.1,roll_spread=9),
        ])
        self.write("cn_futures_warehouse_receipts",[
            dict(trade_date=d1,underlying="CU",exchange="SHFE",total_vol=20,unit="ton",warehouses="fixture")])
        catalog.register_views(self.conn,self.root)
        self.assertEqual(self.conn.execute("""
            SELECT dominant_contract,open,roll_spread FROM v_cn_futures_dominant_execution ORDER BY trade_date
        """).fetchall(),[("IF2001",100,None),("IF2002",112,9)])
        with self.assertRaisesRegex(ValueError,"invalid low"):
            self.write("cn_futures_daily_bars",[dict(data[0],low=100.5)],exchange="CFFEX",year=2020)
        with self.assertRaisesRegex(ValueError,"outside year"):
            self.write("cn_futures_daily_bars",data,exchange="CFFEX",year=2021)

    def test_sqlite_attachments_never_write_and_fail_closed_without_extension(self):
        hashes={}
        for name in catalog.SQLITE_NAMES:
            path=self.root/f"{name}.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE proof (n INTEGER)")
                db.execute("INSERT INTO proof VALUES (3)")
            db.close()
            hashes[path]=path.read_bytes()
        # Independently assert which SQL is sent even on hosts with no optional extension.
        spy=Mock()
        self.assertEqual(catalog.attach_production_sqlite_ro(spy,self.root),catalog.SQLITE_NAMES)
        statements=[call.args[0] for call in spy.execute.call_args_list if call.args[0].startswith("ATTACH")]
        self.assertEqual(len(statements),3)
        self.assertTrue(all(s.endswith("(TYPE SQLITE, READ_ONLY)") for s in statements))
        try:
            catalog.attach_production_sqlite_ro(self.conn,self.root)
        except duckdb.IOException as exc:
            self.assertIn("sqlite_scanner.duckdb_extension",str(exc))
            self.assertFalse(set(catalog.SQLITE_NAMES)&{r[0] for r in self.conn.execute(
                "SELECT database_name FROM duckdb_databases()").fetchall()})
        else:
            for name in catalog.SQLITE_NAMES:
                self.assertEqual(self.conn.execute(f"SELECT n FROM {name}.proof").fetchone(),(3,))
                with self.assertRaises(duckdb.Error):
                    self.conn.execute(f"INSERT INTO {name}.proof VALUES (4)")
                self.conn.execute(f"DETACH {name}")
        for path,payload in hashes.items():
            with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
                self.assertEqual(db.execute("SELECT n FROM proof").fetchone(),(3,))
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("INSERT INTO proof VALUES (4)")
            db.close()
            self.assertEqual(path.read_bytes(),payload)
        self.assertEqual(len(list(self.root.iterdir())),3)

    def test_forbid_http_blocks_dns_before_network(self):
        prior = network_audit["attempts"]
        with self.assertRaises(RuntimeError):
            socket.getaddrinfo("phase20.invalid",443)
        self.assertEqual(network_audit["attempts"],prior+1)

    def test_wilder_seeding_and_exact_tick(self):
        self.assertEqual(wilder_rsi([10]*16),[None]*14+[50,50])
        self.assertEqual(wilder_rsi(list(range(20)))[14:],[100]*6)
        self.assertAlmostEqual(wilder_rsi([*range(15),13])[15],100*13/14)
        self.assertEqual(exact_tick(60000,0,sell=False),60001)
        self.assertEqual(exact_tick(60000,60000,sell=True),60000)

    def test_purchase_day_close_can_trigger_next_open_exit(self):
        from research.v2.phase20_satellite import replay

        days = ["2020-01-02", "2020-01-03", "2020-01-06"]
        yes = np.ones((3,1),dtype=bool)
        opening, marks = np.array([[1000],[1000],[850]]), np.array([[1000],[850],[850]])
        limits = np.zeros_like(opening)
        stock = SimpleNamespace(codes=["A"], is_open=yes, member=yes, buyable=yes, sellable=yes,
                                events={}, terminal={}, transfer_records={}, transfer_credit={},
                                openmark=opening, marks=marks, upper=limits, lower=limits,
                                panel={"close":marks/100, "adj_factor":np.ones_like(marks)})
        market = SimpleNamespace(stock=stock, days=days, ordinals=[date.fromisoformat(d).toordinal() for d in days],
                                 etf=SimpleNamespace(events={}), open_ticks=(opening,None),
                                 upper=(limits,None), lower=(limits,None), st_proxy=None,
                                 adv=(np.full_like(marks,100000000),None))
        book = replay(market,(days[0],days[-1]),450000,{0:["A"]},np.zeros_like(marks),20,{"A":"行业"})
        self.assertEqual(book["closes"].tolist(),[0,0,1])
        self.assertEqual(book["wins"].sum(),0)
        self.assertEqual(book["daily_gross"][0],0)

    def test_extreme_states_breadth_and_previous_five_sessions(self):
        self.conn.execute("""
            CREATE TEMP TABLE factors (
              session INTEGER, ts_code VARCHAR, industry VARCHAR, eligible BOOLEAN,
              bias20 DOUBLE, rsi14 DOUBLE, pe_ttm DOUBLE, dv_ttm DOUBLE, daily_ret DOUBLE,
              volratio20 DOUBLE, close DOUBLE, open DOUBLE, high DOUBLE, low DOUBLE,
              ret60 DOUBLE, ma200 DOUBLE, ma20 DOUBLE, ma60 DOUBLE)
        """)
        base = dict(industry="矿业",eligible=True,bias20=0.,rsi14=50.,pe_ttm=14.,dv_ttm=1.,
                    daily_ret=.02,volratio20=1.,close=10.,open=10.,high=11.,low=9.,
                    ret60=.10,ma200=9.,ma20=11.,ma60=10.)
        samples = [
            (0,"A",dict(bias20=-.10,rsi14=25.,pe_ttm=5.)),
            (0,"B",{}),(0,"C",{}),
            (1,"A",dict(bias20=-.09,rsi14=30.,pe_ttm=5.)),
            (1,"B",{}),(1,"C",{}),
            (2,"A",dict(bias20=.09,rsi14=75.,volratio20=2.2,close=9.2)),
            (2,"B",dict(bias20=.09,rsi14=71.,volratio20=1.4)),
            (2,"C",dict(bias20=.09,rsi14=72.,volratio20=1.1,ret60=.2)),
            (8,"A",dict(bias20=-.10,rsi14=27.)),(8,"B",{}),(8,"C",{}),
            (9,"D",dict(industry="两股行业",bias20=-.1,rsi14=25.)),
            (9,"E",dict(industry="两股行业",bias20=-.1,rsi14=25.)),
        ]
        self.conn.executemany("INSERT INTO factors VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              [(i,c,*(base | overrides).values()) for i,c,overrides in samples])
        rows=self.conn.execute("WITH factors AS (SELECT * FROM main.factors)" + state_sql() + """
            SELECT session,ts_code,b0,b1,b2,b3,b4,t1,t1a,t1b,t2,t3,sector_n
            FROM signals ORDER BY session,ts_code
        """).fetchall()
        states={(i,c):rest for i,c,*rest in rows}
        self.assertEqual(states[0,"A"][:5],[True,True,True,False,True])
        self.assertEqual(states[1,"A"][:5],[True,True,True,True,True])
        self.assertEqual(states[2,"A"][5:10],[True,True,True,True,False])
        self.assertEqual(states[2,"B"][5:10],[False,False,False,True,False])
        self.assertEqual(states[2,"C"][5:10],[False,False,False,False,True])
        self.assertFalse(states[8,"A"][3])
        self.assertFalse(states[9,"D"][2])
        self.assertIsNone(states[9,"D"][-1])
