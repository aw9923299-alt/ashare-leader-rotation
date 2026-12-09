"""Offline contracts for the native probe and causal industry court."""

from datetime import date, timedelta
import json
from types import SimpleNamespace
from unittest import TestCase

import numpy as np

from backend.app.services.phase19_offline import forbid_http
from research.lake.catalog import connect
from scripts import probe_phase25_ashare_native as probe
from scripts import run_phase25_zero_http_momentum_check as momentum
from tushare_client import TushareError


class Offline(TestCase):
    def setUp(self):
        self.network = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.network["market_http_requests"],0))


class NativeProbeTest(Offline):
    def test_fixed_scopes_and_hard_transport_cap(self):
        transport = probe.RequestBudget(lambda request, **kwargs: request)
        self.assertEqual(probe.MAX_REQUESTS,16)
        specs = probe.cases()
        self.assertEqual([len(c) for c in specs.values()],[4,4,4,4])
        self.assertEqual(specs["margin_detail"]["anchor_2016"],{"trade_date":"20160603"})
        for i in range(probe.MAX_REQUESTS):
            self.assertEqual(transport(i),i)
        with self.assertRaises(TushareError):
            transport("blocked")
        self.assertEqual(transport.count,16)

    def test_aggregate_dates_null_rates_truncation_and_scope(self):
        scope = probe.between("20261101","20261203")
        a = dict(ts_code="000001.SZ",ann_date="20261117",holder_type="P",in_de="DE",
                 change_vol=100,change_ratio=None,after_share=1000)
        b = dict(a,ts_code="000002.SZ",in_de="IN",change_vol=0,change_ratio=0)
        out = probe.summarize_rows("stk_holdertrade",scope,[a,b],{"000001.SZ"})
        self.assertEqual((out["status"],out["unique_securities"],out["pit300_ex688_unique_securities"]),("ok",2,1))
        self.assertEqual(out["null_rate"]["change_ratio"],.5)
        self.assertEqual(out["null_rate"]["change_vol"],0.)
        self.assertEqual(out["direction_counts"],{"DE":1,"IN":1,"other":0})
        self.assertEqual((out["valid_pit_dates"],out["first_date"]), (2,"2026-11-17"))
        out = probe.summarize_rows("stk_holdertrade",scope,[a]*3000,set())
        self.assertEqual(out["status"],"at_or_above_guard")
        outside = probe.summarize_rows("stk_holdertrade",scope,[dict(a,ann_date="20261031")],set())
        self.assertEqual((outside["status"],outside["outside_scope_rows"]),("scope_mismatch",1))
        self.assertIsNone(probe.evidence_date("20260231"))

    def test_run_produces_only_aggregates_and_fixed_error_codes(self):
        sentinel = "sample" + "-opaque-" + "text"
        address = "https://" + "untrusted.invalid/" + sentinel
        wire = probe.RequestBudget(lambda request: request)
        calls = []

        def frame(api, params, fields, label, *, retry):
            self.assertFalse(retry)
            calls.append(api)
            wire(api)
            if api == "margin_detail":
                raise OSError(address)
            d = params.get("start_date","20261001")
            return {"rows":[dict.fromkeys(fields,sentinel) | {
                "ts_code":"000001.SZ","report_date":d,"ann_date":d,"end_date":params.get("period")
            }]}

        result = probe.run_probe(SimpleNamespace(_frame=frame),wire,{"000001.SZ"},{date(2026,12,2)})
        shown = json.dumps(result)
        self.assertNotIn(sentinel,shown)
        self.assertNotIn(address,shown)
        self.assertEqual(len(calls),16)
        self.assertEqual(result["market_http_requests"],16)
        self.assertEqual(result["interfaces"]["margin_detail"]["samples"]["recent_day"]["error_type"],"NetworkError")
        self.assertIsNone(result["interfaces"]["margin_detail"]["historical_plan"]["planned_requests"])


class MomentumTest(Offline):
    def test_scores_and_weighted_rank_correlation(self):
        a = np.array([[8.,1.,4.],[1.,8.,4.],[8.,1.,4.],[np.nan,8.,4.]])
        score = momentum.valid_cross_section_scores(a)
        self.assertEqual(tuple(score),momentum.FACTORS)
        np.testing.assert_allclose(score["IND_X_MOM240"],[.5,.5,.5])
        self.assertTrue(np.isnan(score["IND_X_DISTHIGH120"][0]))
        self.assertAlmostEqual(momentum.rank_correlation(a[0],-a[0],np.array([1.,2.,3.])),-1.)
        self.assertIsNone(momentum.rank_correlation(a[0],np.ones(3),np.ones(3)))

    def test_industry_lagged_members_and_no_forward_price_leak(self):
        days = [date(2016,1,1)+timedelta(days=d) for d in range(248)]
        with connect() as conn:
            conn.execute("CREATE TABLE v_cn_equity_pit300_bars(ts_code VARCHAR,trade_date DATE,close DOUBLE,adj_factor DOUBLE,is_open BOOLEAN)")
            conn.execute("CREATE TABLE v_cn_equity_instruments(ts_code VARCHAR,industry VARCHAR,is_star BOOLEAN)")
            conn.execute("CREATE TABLE v_cn_equity_index_members(ts_code VARCHAR,trade_date DATE,pool VARCHAR,in_pool BOOLEAN)")
            x,y,z = "000001.SZ","000002.SZ","688001.SH"
            conn.executemany("INSERT INTO v_cn_equity_instruments VALUES (?,?,?)",
                             [(x,"industry",False),(y,"industry",False),(z,"industry",True)])
            for i,day in enumerate(days):
                conn.executemany("INSERT INTO v_cn_equity_pit300_bars VALUES (?,?,?,1,true)",
                                 [(x,day,100*1.01**i),(y,day,100*1.03**i),(z,day,100*1.10**i)])
                conn.executemany("INSERT INTO v_cn_equity_index_members VALUES (?,?,'PIT300',true)",
                                 [(c,day) for c in ((x,z) if i<241 else (x,y,z))])
            first, = conn.execute(momentum.SIGNALS_SQL,[[days[240]]]).fetchall()
            self.assertAlmostEqual(first[2],1.01**60-1)
            self.assertAlmostEqual(first[3],1.01**100-1)
            self.assertAlmostEqual(first[4],1.01**220-1)
            self.assertAlmostEqual(first[5],1.)
            next_rows = conn.execute(momentum.SIGNALS_SQL,[[days[242]]]).fetchall()
            self.assertEqual(len(next_rows),2)
            self.assertAlmostEqual(next_rows[0][2],1.01**59*1.02-1)
            conn.execute("UPDATE v_cn_equity_pit300_bars SET close=close*100 WHERE trade_date>?",[days[240]])
            self.assertEqual(conn.execute(momentum.SIGNALS_SQL,[[days[240]]]).fetchall(),[first])


if __name__ == "__main__":
    import unittest

    unittest.main()
