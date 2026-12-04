"""Offline checks for timing, costs, depth of ingestion and native releases."""

from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import pyarrow as pa

from backend.app.services.phase19_offline import forbid_http
from research.lake import cn_native_factors as lake
from research.lake.catalog import connect
from research.lake.phase21_storage import atomic_parquet
from research.v2 import phase25_arena as arena
from research.v2.unified_book import STOCK, Account, Settings
from scripts.run_phase25_native_study import allocation_trace, report


class NativeArenaTests(TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.audit["market_http_requests"], 0))
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_unsellable_labels_delay_mark_or_settle_without_sample_loss(self):
        days = [(date(2025,1,1)+timedelta(days=i)).isoformat() for i in range(10)]
        shape = len(days),4
        opened = np.ones(shape,dtype=bool)
        sellable = opened.copy()
        sellable[4:6,0] = False
        sellable[4:,1:3] = False
        price = np.full(shape,10.)
        price[6,0] = 5.
        marks = np.full(shape,1000)
        marks[-1,1] = 400
        marks[3,2] = 200
        member = opened.copy()
        member[1,3] = False
        tape = SimpleNamespace(days=days,codes=("A","B","C","D"),member=member,opened=opened,
            buyable=opened,sellable=sellable,star=[False]*4,marks=marks,
            panel={"open":price,"corporate_actions":{"C":{"delisting":{"last_open":days[3]}}}},
            terminal={5:[2]},session=days.index,
            events={5:{0:[{"holder_cash":1.,"bonus":.5,"div_listdate":days[5]}]}},transfer_credit={},transfer_records={})
        y = arena.tail_preserving_horizon_returns(tape,2,horizon=2)
        np.testing.assert_allclose(y.returns,[-.15,-.60,-.80,np.nan])
        self.assertEqual(tuple(y.reason),("delayed_open","window_end_mark","delisting_terminal_value","not_entered"))
        self.assertEqual(tuple(y.available_session),(6,9,5,-1))
        self.assertEqual(tuple(y.exit_constrained),(True,True,True,False))
        self.assertTrue(np.isnan(arena.tail_preserving_horizon_returns(tape,2,2,end=4).returns).all())

    def delayed_bonus_tape(self):
        days = [(date(2025, 1, 2) + timedelta(days=i)).isoformat() for i in range(10)]
        opens = np.full((10, 2), 10.)
        opens[3:, 0] = [5., 5., 100., 1., 15., 20., 25.]
        tradeable = np.ones_like(opens, dtype=bool)
        sellable = tradeable.copy()
        sellable[6, 0] = False
        return SimpleNamespace(days=days, codes=("A", "B"), member=tradeable, opened=tradeable,
                               buyable=tradeable, sellable=sellable, star=(False, False),
                               marks=np.rint(100 * opens).astype(int), panel={"open": opens}, terminal={},
                               session=days.index, transfer_credit={}, transfer_records={},
                               events={3: {0: [{"holder_cash": 0., "bonus": 1., "div_listdate": days[6]}]}})

    def test_bonus_labels_split_exit_like_unified_book(self):
        stock = self.delayed_bonus_tape()
        dates = stock.days
        market = SimpleNamespace(days=dates, ordinals=[date.fromisoformat(d).toordinal() for d in dates],
                                 stock=stock, etf=SimpleNamespace(events={}), open_ticks=(stock.marks,))
        book = Account(1_000_000, Settings("C3"), detail=True)
        book.trade(market, 2, STOCK, 0, 100, 1000, sell=False)
        for day in range(3, 8):
            book.corporate_actions(market, day)
            if day >= 4 and stock.sellable[day, 0]:
                holding = book.positions[STOCK][0]
                if holding.shares > holding.locked:
                    book.trade(market, day, STOCK, 0, holding.shares - holding.locked,
                               int(stock.marks[day, 0]), sell=True)
        buys, original, bonus = book.fills
        self.assertEqual([f["day"] for f in (original, bonus)], [dates[4], dates[7]])
        expected = (original["gross_cents"] + bonus["gross_cents"]) / buys["gross_cents"] - 1
        labels = arena.tail_preserving_horizon_returns(stock, 2, 2)
        self.assertAlmostEqual(labels.returns[0], expected, places=14)
        self.assertEqual(labels.exit_session[0], 7)
        self.assertTrue(labels.exit_constrained[0])

    def test_locked_bonus_label_is_unavailable_at_same_session_signal(self):
        labels = arena.tail_preserving_horizon_returns(self.delayed_bonus_tape(), 2, 2)
        samples = {1: (np.array([[1.], [2.]]), labels.returns, labels.available_session)}
        self.assertEqual(labels.returns[1], 0.)
        with patch.object(arena, "MIN_TRAIN_MONTHS", 1):
            np.testing.assert_array_equal(arena.purged_training(samples, 7, horizon=2)[0], [[2.]])
            np.testing.assert_array_equal(arena.purged_training(samples, 8, horizon=2)[0], [[1.], [2.]])

    def test_purge_and_cost_trigger_boundaries(self):
        samples = {
            0:(np.ones((3,2)),np.asarray([1.,2.,3.]),np.asarray([29,30,31])),
            9:(np.ones((1,2)),np.asarray([99.]),np.asarray([29])),
            31:(np.ones((1,2)),np.asarray([100.]),np.asarray([1])),
        }
        with patch.object(arena,"MIN_TRAIN_MONTHS",1):
            _, y = arena.purged_training(samples,30)
        self.assertEqual(list(y),[1.])
        cost = arena.swap_cost(1000,950,800,900_000,"2026-11-20")
        self.assertGreater(cost,0)
        self.assertFalse(arena.allows_swap(cost,0.,cost))
        self.assertTrue(arena.allows_swap(cost+1e-8,0.,cost))
        self.assertFalse(arena.allows_swap(np.nan,0.,cost))
        self.assertIs(arena.allows_swap(np.float64(cost+1e-8),np.float64(0.),cost),True)

    def test_forecast_provenance_supplies_next_open_and_chain(self):
        market = SimpleNamespace(days=["2025-01-02","2025-01-03","2025-01-06"], stock=SimpleNamespace(codes=["000001.SZ"]))
        rows = list(arena.prediction_records(market,{0:{0:.03},1:{0:-.07}},"a"*64))
        for row in rows:
            self.assertEqual(set(("model_version","config_hash","data_cutoff_date","captured_at_utc",
                                  "first_executable_date","signal_id")) - row.keys(),set())
            self.assertTrue(row["historical_replay"])
        self.assertEqual(rows[1]["first_executable_date"],"2025-01-06")
        self.assertEqual(rows[1]["previous_sha256"],rows[0]["record_sha256"])
        self.assertNotEqual(rows[0]["signal_id"],rows[1]["signal_id"])

    def test_composite_without_order_log_reports_unavailable_fill_count(self):
        trace = allocation_trace({"daily_gross":np.asarray([900])}, ("2025-01-02","2025-01-03"))
        self.assertIsNone(trace["target_slot_changes"])
        self.assertIsNone(trace["fills"])
        self.assertIsNone(trace["traded_rmb"])
        row = dict(sessions=10,net_return_pct=1.,cagr_pct=1.,max_dd_pct=-1.,calmar=1.)
        result = dict(first_common_monthly_signal="2020-01-01",tail_labels={},style_attribution={},native_court=[],
                      cost_2x2={},ridge_weight_stability={},paired_oos={},
                      arena={"450000":{"THREE_PILLAR_60_40":{"IS":row,"OOS":row,"execution":trace}}})
        self.assertIn("| THREE_PILLAR_60_40 | OOS | 10 | 1.000 | 1.000 | -1.000 | 1.000 | — | — |",
                      report(result,dict(native_coverage={},ridge={"alpha":1.})))

    def test_extended_alpha_grid_and_valuediv_monthly_cost_gate(self):
        self.assertEqual(arena.ALPHAS,(1.,10.,100.,1000.,10000.,100000.))
        month = 300
        value = np.array([.20,.80])
        fields = {name:value for name in (*arena.EXISTING,"ValueDiv_v2")}
        samples = {250:(np.tile([[-1.],[1.]],(1,len(arena.EXISTING))),np.array([0.,.002]),np.array([271,271]))}
        value_samples = {250:(np.array([[-1.],[1.]]),np.array([0.,.002]),np.array([271,271]))}
        with patch.object(arena,"MIN_TRAIN_MONTHS",1):
            scores, estimates = arena.score_forecasts({month:(np.array([0,1]),fields)},samples,1000.,{month},
                                                    value_samples=value_samples)
        self.assertEqual(scores["VALUEDIV_MONTHLY"][month],{0:.2,1:.8})
        forecast = estimates["VALUEDIV_MONTHLY"][month]
        self.assertAlmostEqual(forecast[1]-forecast[0],.002)
        threshold = arena.swap_cost(1000,950,800,900_000,"2026-11-20")
        self.assertFalse(arena.allows_swap(forecast[1],forecast[0],threshold))

    def test_peak_offset_pages_deduplicate_and_resume(self):
        stamp = date(2020,4,29)
        example = dict(ts_code="000001.SZ",report_date="20200429",org_name="Example",quarter="2020Q4")
        page = [dict(example,eps=i) for i in range(5000)]
        calls = []
        def fetch(dataset, params, fields):
            calls.append(params.copy())
            if "offset" not in params:
                return page[:4975]
            return page if params["offset"] == 0 else [page[-1],dict(example,eps=5000)]
        result = lake.collect_windows(self.root,lake.CONSENSUS,stamp,stamp,fetch,resume=True,audit={})
        self.assertEqual(result["rows"],5001)
        self.assertEqual(result["peak_days_handled"],{"2020-04-29":"offset_paginated"})
        self.assertEqual(result["saturated_terminal_slices"],0)
        self.assertEqual([(r["limit"],r["offset"]) for r in calls[1:]],[(5000,0),(5000,5000)])
        lake.collect_windows(self.root,lake.CONSENSUS,stamp,stamp,fetch,resume=True,audit={})
        self.assertEqual(len(calls),3)

    def test_peak_ignored_offset_falls_back_to_verified_pit_symbols_and_resumes(self):
        stamp = date(2020,4,29)
        roster, second = ["000001.SZ","000002.SZ"], []
        atomic_parquet(self.root/lake.NATIVE/"peak_universe.parquet",
                       pa.table({"trade_date":pa.array([stamp]*2,type=pa.date32()), "ts_code":roster}))
        example = dict(ts_code=roster[0],report_date="20200429",org_name="Example",quarter="2020Q4")
        page = [dict(example,eps=i) for i in range(4975)]
        def fetch(dataset, params, fields):
            symbol = params.get("ts_code")
            if not symbol:
                return page
            second.append(symbol)
            if second == roster:
                raise TimeoutError("sample")
            return [dict(example,ts_code=symbol,eps=1)]
        with self.assertRaises(TimeoutError):
            lake.collect_windows(self.root,lake.CONSENSUS,stamp,stamp,fetch,resume=True,audit={})
        result = lake.collect_windows(self.root,lake.CONSENSUS,stamp,stamp,fetch,resume=True,audit={})
        self.assertEqual(second,[roster[0],roster[1],roster[1]])
        self.assertEqual(result["rows"],2)
        self.assertEqual(result["reused_peak_symbols"],1)
        self.assertEqual(result["peak_days_handled"],{"2020-04-29":"pit300_symbol_fallback"})

    def test_restructuring_increase_keeps_raw_ratio_and_clips_factors(self):
        stamp = date(2018,1,4)
        record = dict(ts_code="600760.SH",holder_name="Example",holder_type="C",in_de="IN",
                      change_vol=1011326269.,change_ratio=293.1847,after_share=30559136.)
        admitted = lake.normalize_row(lake.HOLDERS,record,stamp)
        self.assertAlmostEqual(admitted["change_ratio"],2.931847)
        for change in (dict(in_de="DE"),dict(change_ratio=-1),dict(change_vol=-1),dict(change_ratio=float("inf"))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                lake.normalize_row(lake.HOLDERS,dict(record,**change),stamp)
        base = self.root / lake.NATIVE
        atomic_parquet(base/"signal_universe.parquet",pa.table(
            {"ts_code":[record["ts_code"]]*2,"trade_date":pa.array([stamp,stamp+timedelta(days=1)],type=pa.date32())}))
        atomic_parquet(base/lake.HOLDERS/"slices/sample.parquet",
                       pa.Table.from_pylist([admitted],schema=lake.SOURCES[lake.HOLDERS].arrow))
        with connect() as db:
            lake.register_native(db,self.root)
            self.assertEqual(db.execute("select in_ratio_90d,net_insider_90d from v_cn_pit_holdertrade_90d "
                                        "order by trade_date").fetchall(),[(0.,0.),(.2,.2)])

    def test_saturated_windows_bisect_and_resume_without_refetch(self):
        first, end = date(2025,1,1), date(2025,1,7)
        calls = []
        def fetch(dataset, params, fields):
            calls.append(params)
            d = params["start_date"]
            row = dict(ts_code="000001.SZ",report_date=d,org_name="institution A",quarter="2025Q4",eps=1.)
            return [row]*4800 if params["end_date"]=="20250107" and d=="20250101" else [row]
        audit = {}
        result = lake.collect_windows(self.root,lake.CONSENSUS,first,end,fetch,resume=True,audit=audit)
        self.assertEqual(result["rows"],2)
        self.assertEqual(audit["split_slices"],1)
        self.assertEqual(audit["saturated_terminal_slices"],0)
        self.assertEqual(len(calls),3)
        second = {}
        again = lake.collect_windows(self.root,lake.CONSENSUS,first,end,fetch,resume=True,audit=second)
        self.assertEqual(again["partitions"],result["partitions"])
        self.assertEqual(second["reused_slices"],3)
        self.assertEqual(len(calls),3)
        self.assertTrue(lake.needs_split(lake.HOLDERS,2900,first,first))
        self.assertTrue(lake.needs_split(lake.CONSENSUS,3200,first+timedelta(days=3),first))

    def test_pit_sources_reject_same_day_and_dedup_institutions(self):
        stamp = date(2025,4,20)
        code = "000001.SZ"
        root = self.root / lake.NATIVE
        atomic_parquet(root/"signal_universe.parquet",pa.table({"trade_date":pa.array([stamp],type=pa.date32()),
                                                                 "ts_code":pa.array([code])}))
        hold = dict(ts_code=code,holder_name="holder",holder_type="P",in_de="DE",change_vol=100.,
                    change_ratio=.6,after_share=None)
        holdings = [lake.normalize_row(lake.HOLDERS,hold,stamp-timedelta(days=x)) for x in (0,2)]
        self.assertIsNone(holdings[1]["after_share"])
        spec = lake.SOURCES[lake.HOLDERS]
        atomic_parquet(root/lake.HOLDERS/"slices/x.parquet",pa.Table.from_pylist(holdings,schema=spec.arrow))
        raw = [(70,"A",1.),(71,"B",2.),(30,"A",2.),(29,"B",2.),(29,"B",2.),(0,"B",99.)]
        records = [lake.normalize_row(lake.CONSENSUS,dict(ts_code=code,org_name=org,quarter="2025Q4",eps=eps),
                                      stamp-timedelta(days=ago)) for ago,org,eps in raw]
        spec = lake.SOURCES[lake.CONSENSUS]
        atomic_parquet(root/lake.CONSENSUS/"slices/x.parquet",pa.Table.from_pylist(records,schema=spec.arrow))
        with connect() as db:
            lake.register_native(db,self.root)
            decrease, net, events = db.execute("""
                SELECT de_ratio_90d,net_insider_90d,de_events_90d FROM v_cn_pit_holdertrade_90d
            """).fetchone()
            revision,upgrade,coverage = db.execute("""
                SELECT eps_rev_60d,upgrade_ratio_90d,analyst_cov_90d FROM v_cn_pit_consensus_60d
            """).fetchone()
        self.assertAlmostEqual(decrease,.006)
        self.assertAlmostEqual(net,-.006)
        self.assertEqual(events,1)
        self.assertAlmostEqual(revision,1/3)
        self.assertEqual(upgrade,.5)
        self.assertEqual(coverage,2)
