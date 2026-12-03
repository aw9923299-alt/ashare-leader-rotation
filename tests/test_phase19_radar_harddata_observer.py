"""Phase 19 read request, causal signal and paper-only synchronization checks."""

from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from io import BytesIO
from math import sin
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
import json
import os
import sqlite3

from fastapi.testclient import TestClient
import numpy as np

from backend.app.config import Settings
from backend.app.db import read_snapshot
from backend.app.main import create_app
from backend.app.phase18a2_schemas import OverheatLockHint
from backend.app.services import csi800_observer_service as observer
from backend.app.services import hard_data_service, workbench_service
from backend.app.services import market_service
from backend.app.services.phase19_offline import forbid_http as forbid_market_http
from backend.app.services.extremes_radar_service import extremes_radar
from backend.app.services.overheat_lock_service import position_overheat_hint
from backend.app.workbench_schemas import Kline
from research.v2.phase10_factors import Features
from research.v2.phase19_csi800_observer import build_market, choose, observe, signal
from scripts import sync_phase19_csi800_observer as csi_sync
from scripts import sync_phase19_hard_data as hard_sync
from scripts.phase19_market import MarketDispatch
from scripts.run_phase5a_multi_shadow import forbid_http
from tushare_client import TushareError

CODE = "601398.SH"
WORKBENCH = "/api/v1/workbench"


class MockMarket:
    requests = 0

    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def fetch(self, api, params, fields):
        self.calls.append((api, params, fields))
        return self.responder(api, params)


def market_view(closes, factors):
    days = [(date(2026, 10, 1) + timedelta(days=i)).isoformat() for i in range(len(closes))]
    panel = dict(close=np.asarray(closes)[:, None], adj_factor=np.asarray(factors)[:, None])
    return SimpleNamespace(dates=days, fund_dates=days, as_of=days[-1], cols={CODE: 0}, fund_cols={},
                           series=lambda _: (panel, np.ones(len(closes), dtype=bool), 0))


def warehouse_feed(api, params):
    stamp = params["trade_date"]
    day = date.fromisoformat(stamp)
    count = (day - date(2026, 10, 1)).days
    if api == "fut_wsr":
        symbol = params["symbol"]
        quantity = dict(CU=20, AL=40, LH=0)[symbol]
        return [dict(trade_date=stamp, symbol=symbol, warehouse=name,
                     vol=(quantity + count if symbol != "LH" else 0) + increment, unit="吨" if symbol != "LH" else "张")
                for name, increment in (("仓库甲", 0), ("仓库乙", 0), ("合计", 10000))]
    if api == "fx_daily":
        return [dict(ts_code="USDCNH.FXCM", trade_date=stamp, bid_close=7.1, ask_close=7.3)]
    return [dict(ts_code=code, trade_date=stamp, close=value, vol=vol)
            for code, value, vol in (("Au99.95", 200, 6000), ("Au99.99", 250, 10))]


def observer_inputs():
    days = [(date(2026, 8, 30) + timedelta(days=i)).isoformat() for i in range(96)]
    days = [d for d in days if date.fromisoformat(d).weekday() < 5]
    codes = [f"60000{i}.SH" for i in range(9)]
    bars = {}
    last = [10.] * len(codes)
    for i, day in enumerate(days):
        close = [10 + j / 3 + .03 * i + sin(i / 4 + j / 3) / 4 for j in range(len(codes))]
        bars[day] = {code: [close[j], close[j], last[j], 500000., 1., 8. + j, 2. + j / 5,
                            1 + j / 4, (j - 3) / 100, None, None] for j, code in enumerate(codes)}
        last = close
    index = {d: 4000 + i + sin(i / 3) * 70 for i, d in enumerate(days)}
    return days, codes, bars, {d[:7]: codes for d in days}, index


class Phase19Tests(TestCase):
    def setUp(self):
        self.settings = self.runtime()
        # Windows creates the asyncio loop's local socketpair before the request guard.
        self.client = self.enterContext(TestClient(create_app(self.settings), base_url="http://localhost"))
        self.net = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.net["attempts"], 0))

    def runtime(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        original = Settings.from_env()
        return replace(original, shadow_dir=root, database=root / "shadow_v7a.sqlite3", api_read_only=True,
                       live_quotes_enabled=False, basic_auth_user="", basic_auth_password="")

    def test_factory_pickup_evidence_preserves_strict_warehouse_conflict_check(self):
        stamp = "20260929"
        rows = [dict(trade_date=stamp,symbol="FG",fut_name="玻璃",warehouse="永安资本（厂库）",wh_id="0922",
                     area=None,year=0,grade=None,brand=None,place=None,is_ct=None,pre_vol=None,
                     vol=volume,vol_chg=change,unit="张") for volume,change in ((500,500),(250,75))]
        products = {"FG":"CZCE|ZCE"}
        resolved = [dict(row,place=place) for row,place in zip(rows,("永安当阳库","永安沙河库"),strict=True)]
        with forbid_market_http() as audit:
            with self.assertRaisesRegex(ValueError,"Conflicting warehouse totals"):
                hard_sync.warehouse(rows,stamp,"FG",products=products,identity=hard_sync.warehouse_site)
            with patch("research.lake.czce_warehouse.reconcile_pickups",return_value=(resolved,{"verified_total":750})):
                total,unit,details = hard_sync.warehouse(rows,stamp,"FG",products=products,czce_workbook=object())
            self.assertEqual((total,unit,details["warehouses"]),(750,"张",2))
            with (patch("research.lake.czce_warehouse.reconcile_pickups",return_value=(resolved,{"verified_total":751})),
                  self.assertRaisesRegex(hard_sync.WarehouseEvidenceError,"daily_total_differs")):
                hard_sync.warehouse(rows,stamp,"FG",products=products,czce_workbook=object())
            self.assertEqual(audit["market_http_requests"],0)

    def test_510500_fractional_split_serializes_with_the_original_kline_contract(self):
        code = "510500.SH"
        days = ["2015-04-15", "2022-08-29"]
        inputs = [
            dict(type="split", ratio_numerator="0.2803", ratio_denominator="1.0"),
            dict(type="split", numerator="1.1454", denominator="1"),
        ]
        events = [market_service.record_event(day, event) for day, event in zip(days, inputs, strict=True)]
        prices = {name: np.ones((2, 1)) for name in market_service.PRICE}
        view = SimpleNamespace(fund_cols={code: 0}, fund_dates=days, cols={},
                               series=lambda _: (prices, np.ones(2, dtype=bool), 0),
                               names={code: ("中证500ETF", "A 股宽基")}, events={code: events},
                               xmanifest={"verified_sidecar_codes": []})
        with (patch.object(market_service, "market_view", return_value=view),
              patch.object(market_service, "read_snapshot", return_value=nullcontext(SimpleNamespace(execute=lambda *_: ())))):
            result = self.client.get("/api/v1/market/kline/510500.SH")
        self.assertEqual(result.status_code, 200, result.text)
        document = result.json()
        self.assertEqual({event["day"]: (event["ratio_numerator"], event["ratio_denominator"])
                          for event in document["events"]},
                         {"2015-04-15": (2803, 10000), "2022-08-29": (5727, 5000)})
        self.assertEqual(Kline.model_validate(document).model_dump(mode="json"), document)

    def test_split_ratio_discards_both_sides_if_any_input_is_invalid(self):
        for top, bottom in ((None, "2"), ("3", None), ("abc", "2"), ("NaN", "2"), ("1", "Infinity"),
                            ("0", "1"), ("-1", "1"), ("1", "0")):
            with self.subTest(top=top, bottom=bottom):
                self.assertEqual(market_service.split_ratio(top, bottom), (None, None))

    def test_radar_threshold_precedence_and_all_labels(self):
        examples = ((8, 70, "overheated", "top"), (8, 69, "warming", "top"), (0, 50, "normal", "neutral"),
                    (-6, 36, "cooling", "bottom"), (-6, 35, "oversold", "bottom"),
                    (-8, 32, "oversold_strict", "bottom"), (-8, 33, "oversold", "bottom"),
                    (8, 35, "warming", "top"), (None, None, "unavailable", "unavailable"))
        for bias, rsi, zone, side in examples:
            with self.subTest(bias=bias, rsi=rsi):
                prior = OverheatLockHint(level="normal", label="旧标签", headline="旧提示", boundary_note="旧边界",
                                         bias_20d_pct=bias, rsi_14=rsi)
                hint = extremes_radar(prior)
                self.assertEqual((hint.zone, hint.side), (zone, side))
                self.assertIn("强趋势底仓以 MA10 作右侧保护", hint.boundary_note)
                self.assertEqual(prior.label, "旧标签")

    def test_radar_wilder_and_asof_no_future(self):
        closes = [100 + 2 * i + (i % 3) * 4 for i in range(25)]
        original = market_view(closes + [120, 130], [1.] * 27)
        changed = market_view(closes + [2, 700], [1.] * 25 + [8., 19.])
        cutoff = original.dates[24]
        hint = extremes_radar(position_overheat_hint(original, CODE, cutoff))
        self.assertEqual(hint, extremes_radar(position_overheat_hint(changed, CODE, cutoff)))
        moves = [b - a for a, b in zip(closes, closes[1:])]
        up = sum(max(x, 0) for x in moves[:14]) / 14
        down = sum(max(-x, 0) for x in moves[:14]) / 14
        for move in moves[14:]:
            up, down = (13 * up + max(move, 0)) / 14, (13 * down + max(-move, 0)) / 14
        self.assertAlmostEqual(hint.rsi_14, 100 - 100 / (1 + up / down))
        self.assertAlmostEqual(hint.bias_20d_pct, 100 * (20 * closes[-1] / sum(closes[-20:]) - 1))
        self.assertAlmostEqual(hint.ma10_trailing_price, sum(closes[-10:]) / 10)
        self.assertAlmostEqual(hint.ret_10d_pct, 100 * (closes[-1] / closes[-11] - 1))
        self.assertEqual(extremes_radar(position_overheat_hint(original, CODE, original.dates[18])).zone, "unavailable")

    def test_position_keeps_existing_overheat_and_excludes_futures(self):
        view = market_view([100] * 19 + [110], [1.] * 20)
        future = "IF2612.CFFEX"
        stock = dict(symbol=CODE, direction="LONG", name="工商银行", asset_class="cn_equity", market_value_rmb=1100.,
                     price_as_of=view.as_of, action_advice="HOLD", action_label="继续持有")
        rows = [stock, dict(stock, symbol=future, name="沪深300", asset_class="cn_future", direction="SHORT")]
        factors = SimpleNamespace(view=view, pool=set(), dimensions=lambda _: [])
        account = SimpleNamespace(rows=rows, futures_dimensions={(future, "SHORT"): []}, futures_snapshot={},
                                  factors=factors, as_of=view.as_of)
        with (patch.object(workbench_service, "build_portfolio", return_value=account),
              patch.object(workbench_service, "kpis", return_value={"total_equity_rmb": 10000})):
            equity = workbench_service.position_analysis(object(), CODE, "LONG")
            domestic_future = workbench_service.position_analysis(object(), future, "SHORT")
        self.assertEqual(equity["overheat_lock_hint"], position_overheat_hint(view, CODE, view.as_of))
        self.assertEqual(equity["extremes_radar"].zone, "overheated")
        self.assertIsNone(domestic_future["extremes_radar"])
        self.assertIsNone(domestic_future["overheat_lock_hint"])

    def test_hard_data_totals_midpoint_changes_and_idempotence(self):
        settings = self.runtime()
        market = MockMarket(warehouse_feed)
        stop = date(2026, 11, 5)
        result = hard_sync.synchronize(settings, stop, 35, market)
        self.assertEqual(result["market_http_requests"], 0)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(hard_sync.synchronize(settings, stop, 35, market), result)
        snapshot = hard_data_service.snapshot(settings, stop)
        days = [stop - timedelta(days=i) for i in range(35) if (stop - timedelta(days=i)).weekday() < 5]
        lookup = {item.feed_key: item for item in snapshot.items}
        self.assertEqual(snapshot.status, "ok")
        copper = lookup["CU_WSR"]
        volumes = [2 * (20 + (day - date(2026, 10, 1)).days) for day in days]
        self.assertEqual(copper.latest_value, volumes[0])
        self.assertAlmostEqual(copper.chg_5d_pct, 100 * (volumes[0] / volumes[5] - 1))
        self.assertAlmostEqual(copper.chg_20d_pct, 100 * (volumes[0] / volumes[20] - 1))
        self.assertEqual(len(copper.sparkline), 20)
        self.assertEqual(lookup["AL_WSR"].latest_value, copper.latest_value + 40)
        self.assertEqual(copper.trend_tag, "累库")
        self.assertEqual(lookup["LH_WSR"].latest_value, 0)
        self.assertIsNone(lookup["LH_WSR"].chg_1d_pct)
        self.assertAlmostEqual(lookup["USDCNH"].latest_value, 7.2)
        self.assertEqual(lookup["SGE_GOLD"].latest_value, 250)
        self.assertEqual(hard_sync.fx([dict(ts_code="USDCNH.FXCM", trade_date="20261105",
                                           bid_close=7.1, ask_close=None)], "20261105")[0], 7.1)
        with read_snapshot(settings.shadow_dir / "observer/hard_data.sqlite3") as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("SELECT count(*) FROM hard_data_series").fetchone()[0], result["rows"])
            self.assertEqual([tuple(row) for row in db.execute("SELECT status, market_http_requests FROM hard_data_sync_log")],
                             [("ok", 0), ("ok", 0)])
        self.assertFalse(settings.database.exists())

    def test_market_dispatch_redacts_mock_provider_failure(self):
        settings = self.runtime()
        secret = "mock-" + "redaction-witness"
        endpoint = "https://unit.invalid"
        def fake_transport(*_args, **_kwargs):
            raise HTTPError(endpoint, 403, secret, {}, BytesIO(secret.encode()))
        with patch.dict(os.environ, {"TUSHARE_HTTP_URL": endpoint, "TUSHARE_TOKEN": secret}):
            dispatcher = MarketDispatch(settings.shadow_dir, transport=fake_transport, pause=lambda _: None)
            with self.assertRaises(TushareError) as caught:
                dispatcher.fetch("fut_wsr", {"symbol": "CU"}, ("symbol",))
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn(endpoint, str(caught.exception))
        self.assertEqual(caught.exception.diagnostic, dict(api="fut_wsr", error_type="HTTPError", http_status=403))
        self.assertEqual(dispatcher.requests, 0)
        self.assertEqual(dispatcher.client._interval, 2)

    def test_market_dispatch_retries_timeout_and_provider_throttling_with_bounded_backoff(self):
        responses = iter((TimeoutError(), {"code": 429}, {"code": 0, "data": {"fields": ["symbol"], "items": [["CU"]]}}))
        pauses = []

        def transport(*_args, **_kwargs):
            response = next(responses)
            if isinstance(response, TimeoutError):
                raise response
            return BytesIO(json.dumps(response).encode())

        with patch.dict(os.environ, {"TUSHARE_HTTP_URL": "https://unit.invalid", "TUSHARE_TOKEN": "fixture-only"}):
            dispatcher = MarketDispatch(self.settings.shadow_dir, transport=transport, pause=pauses.append)
            dispatcher.client._interval = 0
            self.assertEqual(dispatcher.fetch("fut_wsr", {}, ("symbol",)), [{"symbol": "CU"}])
        self.assertEqual(pauses, [2, 4])
        self.assertEqual(dispatcher.requests, 0)

    def test_hard_data_keeps_other_feeds_and_days_when_warehouse_is_missing_or_at_cap(self):
        def respond(api, params):
            rows = warehouse_feed(api, params)
            if params.get("symbol") == "CU":
                first = dict(rows[0], wh_id="013", area="上海", grade="一等")
                second = dict(first, grade="二等", vol=5)
                bonded = dict(first, fut_name="国际铜", vol=5000)
                return [first, second, first, bonded, *rows[1:]]
            if params.get("symbol") == "AL" and params["trade_date"] == "20261104":
                return rows[:1] * hard_sync.WSR_LIMIT
            if params.get("symbol") == "LH" and params["trade_date"] == "20261105":
                return []
            return rows

        market = MockMarket(respond)
        stop = date(2026, 11, 5)
        result = hard_sync.synchronize(self.settings, stop, 2, market)
        self.assertEqual((result["status"], result["rows"], result["market_http_requests"]), ("partial", 8, 0))
        self.assertEqual(result["failed_feeds"], {
            "AL_WSR": [{"trade_date": "2026-11-04", "reason": "warehouse_response_may_be_truncated",
                        "row_limit": hard_sync.WSR_LIMIT}],
            "LH_WSR": [{"trade_date": "2026-11-05", "reason": "no_admissible_observation"}],
        })
        self.assertEqual(market.calls[0][2], hard_sync.WSR_DETAILS)
        with read_snapshot(self.settings.shadow_dir / "observer/hard_data.sqlite3") as db:
            row = db.execute("SELECT value FROM hard_data_series WHERE feed_key='CU_WSR' AND trade_date=?",
                             (stop.isoformat(),)).fetchone()
            self.assertEqual(row[0], 115)

    def test_read_routes_absent_and_existing_do_not_write_main_database(self):
        settings = self.settings
        with closing(sqlite3.connect(settings.database)) as db:
            db.execute("CREATE TABLE sessions(day TEXT)")
        before = sha256(settings.database.read_bytes()).hexdigest()
        hard = self.client.get(WORKBENCH + "/hard-data").json()
        csi = self.client.get(WORKBENCH + "/observers/csi800-lvv").json()
        self.assertEqual(hard["status"], "unconfigured")
        self.assertEqual(len(hard["items"]), 5)
        self.assertEqual(csi["status"], "awaiting_first_snapshot")
        self.assertEqual(csi["real_capital_rmb"], 0.)
        self.assertEqual((hard["market_http_requests"], csi["market_http_requests"]), (0, 0))
        self.assertFalse((settings.shadow_dir / "observer").exists())
        hard_sync.synchronize(settings, date.today(), 5, MockMarket(warehouse_feed))
        self.assertEqual(self.client.get(WORKBENCH + "/hard-data").json()["status"], "ok")
        self.assertEqual(sha256(settings.database.read_bytes()).hexdigest(), before)

    def test_bulk_dispatch_uses_only_four_daily_slices(self):
        def responder(api, params):
            code = {"daily": dict(open=6, close=6.3, pre_close=6, amount=500000),
                    "daily_basic": dict(pe_ttm=5, dv_ttm=3, turnover_rate_f=1),
                    "adj_factor": dict(adj_factor=2),
                    "moneyflow": dict.fromkeys(csi_sync.FLOW_FIELDS, 10)}[api]
            return [dict(code, trade_date=params["trade_date"], ts_code=symbol)
                    for symbol in ("600000.SH", "688001.SH", "300002.SZ")]
        market = MockMarket(responder)
        rows = csi_sync.collect_day(market, "2026-12-01")
        self.assertEqual(set(rows), {"600000.SH", "300002.SZ"})
        self.assertEqual(rows["600000.SH"], [6, 6.3, 6, 500000, 2, 5, 3, 1, 0, None, None])
        self.assertEqual([(api, params) for api, params, _ in market.calls],
                         [(api, {"trade_date": "20261201"}) for api in csi_sync.APIS])
        self.assertEqual(market.requests, 0)

    def test_csi_scores_use_only_signal_prefix_and_veto_only_new_candidates(self):
        days, codes, bars, members, index = observer_inputs()
        tape = build_market(days, bars, members, index, {})[0].stock
        ids = np.arange(len(codes))
        rank, veto, metrics = signal(60, ids, tape.panel, Features(tape))
        self.assertEqual(veto, {0})
        self.assertAlmostEqual(metrics[2]["composite_score"],
                               sum(metrics[2][name] for name in ("value_div", "ivol", "low_turn")) / 3)
        bars[days[61]][codes[0]][:9] = [10000., 10000., 10., 1., 30., .1, 20., 30., -1.]
        changed = build_market(days, bars, members, index, {})[0].stock
        self.assertEqual((rank, veto, metrics), signal(60, ids, changed.panel, Features(changed)))
        marks = [1000] * 9
        self.assertNotIn(0, choose(tuple(ids), veto, {}, marks, 9_000_000))
        self.assertIn(0, choose(tuple(ids), veto, {0}, marks, 9_000_000))

    def test_membership_uses_last_admitted_close_and_excludes_star(self):
        def indices(api, params):
            self.assertEqual(api, "index_weight")
            self.assertEqual(params["end_date"], "20261130")
            self.assertEqual(params["start_date"], "20261101")
            index = params["index_code"]
            codes = ([f"{600000 + i}.SH" for i in range(299)] + ["688001.SH"] if index == "000300.SH"
                     else [f"{i:06}.SZ" for i in range(500)])
            return [dict(index_code=index, con_code=c, trade_date="20261130", weight=1) for c in codes]
        market = MockMarket(indices)
        result = csi_sync.collect_month(market, ["2026-11-27", "2026-11-30", "2026-12-01"], "2026-12")
        self.assertEqual(len(market.calls), 2)
        self.assertEqual(len(result), 799)
        self.assertNotIn("688001.SH", result)
        self.assertEqual(market.requests, 0)

    def test_observer_uses_l3_wal_and_freezes_unverified_held_action(self):
        settings = self.settings
        with closing(sqlite3.connect(settings.database)) as db:
            db.execute("CREATE TABLE sessions(day TEXT)")
        before = sha256(settings.database.read_bytes()).hexdigest()
        days, _, bars, members, index = observer_inputs()
        first = "2026-12-01"
        n = days.index(first)
        base = observe(days[:n+1], bars, members, index, {}, index, index, first)
        self.assertEqual(base.status, "ok")
        self.assertEqual(len(base.holdings), 5)
        self.assertLess(base.nav, 1.0)
        self.assertEqual(base.recent_rebalances[0].signal_date, date(2026, 11, 30))
        self.assertEqual(len(base.recent_rebalances[0].buys), 5)
        self.assertEqual(base.recent_rebalances[0].sells, [])
        self.assertTrue(all(h.shares % 100 == 0 and h.virtual_pnl_pct < 0 for h in base.holdings))
        bars[days[n+1]][base.holdings[0].symbol][4] = 2.
        later = observe(days, bars, members, index, {}, index, index, first)
        self.assertEqual(later.status, "awaiting_evidence")
        self.assertEqual(later.nav_series, base.nav_series)
        observer.put_market(settings, bars, members)
        observer.publish(settings, first, base)
        observer.publish(settings, first, later)
        paper = self.client.get(WORKBENCH + "/observers/csi800-lvv").json()
        self.assertEqual((paper["market_http_requests"], paper["real_capital_rmb"]), (0, 0))
        self.assertEqual(paper["status"], "awaiting_evidence")
        self.assertEqual(paper["verdict_tag"], "POST_HOC_SHADOW_CANDIDATE")
        self.assertEqual(sha256(settings.database.read_bytes()).hexdigest(), before)
        with read_snapshot(settings.shadow_dir / "observer/csi800_lvv_shadow.sqlite3") as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(db.execute("SELECT count(*) FROM csi800_observation").fetchone()[0], 1)

    def test_worker_resumes_by_date_and_publishes_one_forward_snapshot(self):
        settings = self.runtime()
        days, codes, bars, members, index = observer_inputs()
        stop = "2026-12-01"
        observer.put_market(settings, {day: bars[day] for day in days if day < stop}, members)

        def responder(api, params):
            self.assertEqual(params, {"trade_date": "20261201"})
            quote = bars[stop]
            if api == "moneyflow":
                fields = [dict.fromkeys(csi_sync.FLOW_FIELDS, 1.) for _ in codes]
            else:
                names, start = {"daily": (csi_sync.QUOTES, 0), "daily_basic": (csi_sync.BASIC, 5),
                                "adj_factor": (("adj_factor",), 4)}[api]
                fields = [dict(zip(names, quote[code][start:start + len(names)], strict=True)) for code in codes]
            return [dict(row, ts_code=code, trade_date="20261201") for code, row in zip(codes, fields, strict=True)]

        market = MockMarket(responder)
        with patch.object(csi_sync, "signed_inputs", return_value=({d: index[d] for d in days if d <= stop},
                                                                  {}, {}, {}, {})):
            result = csi_sync.synchronize(settings, stop, market)
            self.assertEqual(result, {"status": "ok", "as_of": date(2026, 12, 1), "holdings": 5,
                                      "market_http_requests": 0})
            self.assertEqual([call[0] for call in market.calls], list(csi_sync.APIS))
            market.calls.clear()
            self.assertEqual(csi_sync.synchronize(settings, stop, market), result)
            self.assertEqual(market.calls, [])
        snapshot = observer.snapshot(settings)
        self.assertEqual(len(snapshot.nav_series), 1)
        self.assertEqual(snapshot.real_capital_rmb, 0.)
        self.assertFalse(settings.database.exists())

    def test_csi_worker_reuses_committed_days_and_months_after_interruption(self):
        settings = self.runtime()
        days, codes, bars, members, index = observer_inputs()
        stop = "2026-12-01"
        earlier = days[days.index(stop) - 1]
        observer.put_market(settings, {day: bars[day] for day in days if day < earlier},
                            {month: values for month, values in members.items() if month < "2026-12"})
        witness = "https://fixture.invalid/" + "redaction-witness"
        interrupted = True

        def respond(api, params):
            if interrupted and params["trade_date"] == "20261201":
                raise TushareError(witness)
            fields = {"daily": dict(open=10, close=10, pre_close=10, amount=500000),
                      "daily_basic": dict(pe_ttm=5, dv_ttm=3, turnover_rate_f=1),
                      "adj_factor": dict(adj_factor=1),
                      "moneyflow": dict.fromkeys(csi_sync.FLOW_FIELDS, 10)}[api]
            return [dict(fields, trade_date=params["trade_date"], ts_code=code) for code in codes]

        market = MockMarket(respond)
        with (patch.object(csi_sync, "signed_inputs", return_value=({d: index[d] for d in days if d <= stop}, {}, {}, {}, {})),
              patch.object(csi_sync, "collect_month", return_value=codes) as month):
            failed = csi_sync.synchronize(settings, stop, market)
            self.assertEqual(failed, dict(status="failed", stage="collect_day", failed_api="daily",
                                          error_type="TushareError", market_http_requests=0))
            self.assertNotIn(witness, json.dumps(failed))
            self.assertIn(earlier, observer.cache_keys(settings)[0])
            self.assertIn("2026-12", observer.cache_keys(settings)[1])
            market.calls.clear()
            interrupted = False
            result = csi_sync.synchronize(settings, stop, market)
            self.assertEqual((result["status"], result["market_http_requests"]), ("ok", 0))
            self.assertEqual({params["trade_date"] for _, params, _ in market.calls}, {"20261201"})
            month.assert_called_once()

    def test_seed_refuses_unknown_manifest_without_creating_storage(self):
        settings = self.runtime()
        base = settings.shadow_dir / "compiled"
        base.mkdir()
        (base / "pit_csi800_manifest.json").write_text(json.dumps({"status": "verified"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "manifest mismatch"):
            csi_sync.seed(settings, base)
        self.assertFalse((settings.shadow_dir / "observer").exists())

    def test_seed_checks_signed_inputs_and_only_populates_market_cache(self):
        settings = self.runtime()
        compiled = settings.shadow_dir / "compiled"
        compiled.mkdir()
        days = np.asarray(["20261119", "20261120"])
        codes = np.asarray(["600000.SH", "688001.SH"])
        shape = (len(days), len(codes))
        panel = {field: np.ones(shape) for field in csi_sync.FIELDS if field != "big_net"}
        files = {
            "panel": dict(panel, is_open=np.ones(shape, dtype=bool), is_csi800_pit=np.ones(shape, dtype=bool)),
            "moneyflow": {field: np.ones(shape) for field in csi_sync.FLOW_FIELDS},
        }
        digests = {}
        for key, payload in files.items():
            path = compiled / f"pit_csi800_{key}.npz"
            np.savez(path, dates=days, codes=codes, **payload)
            digests[path.name] = sha256(path.read_bytes()).hexdigest()
        manifest = json.dumps(dict(status="verified", freeze="20261120", compiled_sha256=digests)).encode()
        (compiled / "pit_csi800_manifest.json").write_bytes(manifest)
        with patch.object(csi_sync, "SEED_HASH", sha256(manifest).hexdigest()):
            seeded = csi_sync.seed(settings, compiled)
        self.assertEqual(seeded, {"status": "seeded", "sessions": 2, "market_http_requests": 0})
        bars, members = observer.replay_inputs(settings, "2026-11-19", "2026-11-20")
        self.assertEqual(members, {"2026-11": ["600000.SH"]})
        self.assertEqual(list(bars["2026-11-20"]), ["600000.SH"])
        self.assertEqual(observer.snapshot(settings).status, "awaiting_first_snapshot")
        self.assertFalse(settings.database.exists())
