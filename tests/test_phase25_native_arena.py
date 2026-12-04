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
from scripts.run_phase25_native_study import allocation_trace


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
            events={5:{0:[{"holder_cash":1.,"bonus":.5}]}},transfer_credit={},transfer_records={})
        y = arena.tail_preserving_horizon_returns(tape,2,horizon=2)
        np.testing.assert_allclose(y.returns,[-.15,-.60,-.80,np.nan])
        self.assertEqual(tuple(y.reason),("delayed_open","window_end_mark","delisting_terminal_value","not_entered"))
        self.assertEqual(tuple(y.available_session),(6,9,5,-1))
        self.assertEqual(tuple(y.exit_constrained),(True,True,True,False))
        self.assertTrue(np.isnan(arena.tail_preserving_horizon_returns(tape,2,2,end=4).returns).all())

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
