"""Phase 15 accepts only local evidence and mocked market transport."""
from collections import defaultdict
from contextlib import closing
from builtins import __import__ as python_import
import csv
from hashlib import sha256
from dataclasses import replace
from datetime import date
import gzip
from io import BytesIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import numpy as np

from backend.app.config import ROOT, Settings
from backend.app.main import create_app
from backend.app.services.live_quote_service import LiveQuoteService
from research.pit import forward_session as fs
from research.v2 import phase15_forecast, phase15_three_pillar_observer as observer
from research.v2.audit import digest
from research.v2.unified_book import STOCK, Account, Settings as BookSettings, targets
from scripts import collect_xasset_sidecar as sidecar, poll_local_shadow as poll
from scripts.run_phase5a_multi_shadow import forbid_http
from scripts.run_phase15_observer import protection, verify_offline
from scripts.run_three_pillar_v3_stress import contexts

V3 = "THREE_PILLAR_V3"
LEGACY_BOOK_SHA256 = {
    "MACRO_GNB_SHARPE_INVVOL/450000": "809d20c4766ec085995e083919f1bec63a4e991c6cff349a9df1f495e5ba852a",
    "THREE_PILLAR_60_40/450000": "979706f84607c1355102dd648019171df6f929b312e3e94fbde521eda0c4bbd2",
    "THREE_PILLAR_50_50/450000": "a5149897273688d131c5369304ca257ee483f349bb478855b20048d7c2064fe2",
    "MACRO_GNB_SHARPE_INVVOL/2000000": "fc0de7740de25eb655aa0facf20e5897a3d099cdc90a03a51fa516418afb39c1",
    "THREE_PILLAR_60_40/2000000": "f2a71ded4269164027fd4a6f7bacfb2e4bf5b8a192c6fe027212e2be92d22cdf",
    "THREE_PILLAR_50_50/2000000": "82fd8f9b1ba1e41066844df4607281a19a76ee3adc26b465a2f9730a6ac6d1ee",
}


class V3SignedReplay(unittest.TestCase):
    def test_observer_replay_does_not_import_the_research_lake(self):
        days = ["2026-11-26", "2026-11-27", "2026-11-30"]
        codes = (*fs.ETF, observer.BOND)
        market = SimpleNamespace(days=days, month_end=(),
                                 etf=SimpleNamespace(codes=codes, adjusted=np.ones((3, len(codes))),
                                                     opened=np.ones((3, len(codes)), dtype=bool)))

        def runtime_import(name, *args, **kwargs):
            if name.startswith(("research.lake", "research.v2.phase25a_zero_http_audit")):
                raise ModuleNotFoundError("research packages absent from cockpit runtime")
            return python_import(name, *args, **kwargs)

        def defense_replay(*args, attack_override=None):
            if attack_override is not None:
                self.assertEqual(attack_override(0, .5, (0,)), (codes.index(observer.BOND),))
                self.assertEqual(attack_override(1, 1., (0,)), (0,))
            return {"closing_positions": []}

        with patch("builtins.__import__", side_effect=runtime_import), patch.object(
                observer, "defense_replay", side_effect=defense_replay), patch.object(
                observer, "macro_replay", return_value={}), patch.object(observer, "blend", side_effect=lambda *_: {}):
            books = observer.simulate(market, (days[0], days[1]), {}, {0: (0,), 2: (1,)}, ())
        self.assertEqual(set(route for route, _ in books), set(observer.ROUTES))

    def test_v3_matches_s0_and_switches_at_the_next_open(self):
        path = ROOT / "reports/three_pillar_v3_stress/daily_books.csv.gz"
        verdict = json.loads(path.with_name("verdict.json").read_text(encoding="utf-8"))
        self.assertEqual(digest(path), verdict["evidence_sha256"][path.name])
        signed = defaultdict(list)
        with gzip.open(path, "rt", encoding="utf-8", newline="") as stream:
            for row in csv.DictReader(stream):
                if row["scenario"] == "S0_BASE_L3" and row["strategy"] == V3:
                    signed[int(row["capital_rmb"])].append(
                        (row["session"], int(row["nav_cents"]), int(row["cash_cents"]), int(row["gross_cents"]))
                    )
        with forbid_http() as network:
            (market, _, defense, attack, industries, _), _, _ = contexts(ROOT)
            market.names = {}  # The research context stores codes without display names.
            start, end = signed[450000][0][0], signed[450000][-1][0]
            books = observer.simulate(market, (start, end), defense, attack, industries)
            for capital, expected in signed.items():
                book, _ = books[V3, capital]
                self.assertEqual(list(zip(market.days[book["first"]:book["end"]], book["nav"],
                                          book["cash"], book["daily_gross"], strict=True)), expected)

            # Allow the slice to build positions before the signed weak and recovery weeks.
            start = "2019-12-02"
            for signal, opening, weak in (("2020-02-07", "2020-02-10", True),
                                          ("2020-02-14", "2020-02-17", False)):
                at_signal = observer.simulate(market, (start, signal), defense, attack, industries)
                at_open = observer.simulate(market, (start, opening), defense, attack, industries)
                ticket = observer.reference_tickets(at_signal, [signal, opening], signal,
                                                    (market, start, defense, attack, industries))
                for capital in (450000, 2000000):
                    book, legs = at_open[V3, capital]
                    state = book["v3_status"]
                    target = state["attack_target_comparison"]
                    holdings = legs["E4M"]["closing_positions"]
                    held_bond = any(row["code"] == "511010.SH" and row["shares"] > 0 for row in holdings)
                    self.assertEqual(state["weak_bond_active"], held_bond)
                    if weak:
                        self.assertTrue(held_bond)
                    self.assertEqual(target["signal_day"], signal)
                    self.assertEqual(target["intended_opening_day"], opening)
                    self.assertEqual(target["v3_codes"], ["511010.SH"] if weak else target["primary_codes"])
                    self.assertNotIn("511010.SH", target["primary_codes"])
                    key = f"{V3}/{capital}"
                    self.assertEqual(ticket["v3"][key]["next_open_attack_target_comparison"], target)
                    self.assertEqual(ticket["v3"][key]["weak_bond_active"], not weak)
                    if weak:
                        self.assertTrue(any(order["leg"] == "E4M" and order["code"] == "511010.SH"
                                            and order["shares_delta"] > 0 for order in ticket["items"][key]))
                    else:
                        self.assertTrue(target["v3_codes"])
                        self.assertNotIn("511010.SH", target["v3_codes"])
            self.assertEqual(network["attempts"], 0)


class OpeningPreview(unittest.TestCase):
    def test_preview_stock_orders_use_the_last_committed_membership_row(self):
        days = ["2026-11-26", "2026-11-27"]
        opening = "2026-11-30"
        member = np.array([[False, True], [True, False]])
        marks = (np.full((2, 2), 1000), np.full((2, 1), 1000))
        tradable = tuple(np.ones_like(leg, dtype=bool) for leg in marks)
        cross = SimpleNamespace(
            days=days, ordinals=[date.fromisoformat(day).toordinal() for day in days],
            member=member, stock=SimpleNamespace(opened=tradable[0]),
            etf=SimpleNamespace(opened=tradable[1], events={}), year_start=set(),
            open_ticks=marks, close_ticks=marks, upper=marks, lower=marks,
            buyable=tradable, sellable=tradable, adv=tuple(np.full_like(leg, 10_000_000) for leg in marks),
        )

        with forbid_http() as network:
            proxy = observer.opening_proxy(cross, opening, (), {})
            account = Account(10_000_000, BookSettings("C3", real=True), detail=True)
            targets(account, proxy, proxy.stock.session(opening), ({0, 1}, set()),
                    ((0, 1), ()), (10_000_000, 0), (2, 1), None)
            self.assertEqual(network["attempts"], 0)

        self.assertEqual(set(account.positions[STOCK]), {0})
        np.testing.assert_array_equal(proxy.member, [[False, True], [True, False], [True, False]])
        self.assertEqual(proxy.member.dtype, member.dtype)
        self.assertEqual(cross.days, days)
        np.testing.assert_array_equal(cross.member, [[False, True], [True, False]])


class Phase15Acceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.live = Settings.from_env().database
        cls.panel = observer.signed_funds()[1]

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = replace(Settings.from_env(), shadow_dir=self.root, database=self.live, live_quotes_enabled=False)
        self.client = self.enterContext(TestClient(create_app(self.config), base_url="http://localhost"))
        self.network = self.enterContext(forbid_http())
        self.before = digest(self.live)

    def tearDown(self):
        self.assertEqual(self.network["attempts"], 0)
        self.assertEqual(digest(self.live), self.before)

    def get(self, route):
        result = self.client.get("/api/v1/" + route)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def test_protected_and_offline_slice(self):
        manifest, measured = protection()
        self.assertEqual(len(measured), 414)
        self.assertEqual(manifest.get("after", measured), measured)
        result = verify_offline()
        self.assertEqual((result["sessions"], result["max_diff_cents"], result["daily_rows"]), (73, 0, 584))
        self.assertEqual(result["market_http_requests"], 0)
        self.assertEqual(result["legacy_book_sha256"], LEGACY_BOOK_SHA256)
        self.assertEqual(result["legacy_daily_rows"], 438)
        self.assertTrue(result["restart_idempotent"] and all(row["daily_cash_conservation"] for row in result["rows"]))
        self.assertEqual({row["route"] for row in result["rows"]}, set(observer.ROUTES))

    def dispatch(self, days, *, split_on=None, reject_on=None):
        calendar = observer.trade_calendar(self.live)
        folder = self.root / observer.FOLDER / "xasset_quotes"
        calls, tick = [], [1.0]
        status = {"market_http_requests": 0}
        old = sidecar.baseline_rows(self.panel, sidecar.CROSS_CODES, {observer.NASDAQ: observer.nasdaq_vendor_factor()})
        token, url = "mock-private-token", "https://mock-market.invalid/private"

        class Response(BytesIO):
            status = 200

        def transport(request, **_):
            raw = json.loads(request.data)
            api, params = raw["api_name"], raw["params"]
            code = params["ts_code"]
            day = date_iso(params.get("start_date") or params["ex_date"])
            calls.append((tick[0], day, api, code))
            fields = raw["fields"].split(",")
            close = old[code]["close"]
            factor = old[code].get("provider_adj_factor", old[code]["adj_factor"])
            if day == reject_on and api == "fund_div":
                return Response(json.dumps(dict(code=123, msg=f"{token} {url} https://example.invalid")).encode())
            if day == split_on and code == observer.NASDAQ:
                factor *= 5
            bar = dict(ts_code=code, trade_date=sidecar.compact(day), close=close, open=close, high=close, low=close,
                       pre_close=close, change=0., pct_chg=0., vol=1000, amount=close * 100, adj_factor=factor)
            return Response(json.dumps(dict(code=0, data=dict(fields=fields,
                items=[] if api == "fund_div" else [[bar[f] for f in fields]]))).encode())

        def pause(seconds):
            tick[0] += seconds

        client = SimpleNamespace(_transport=transport, _url=url, _token=token, configured=True)
        def sync():
            sidecar.synchronize(folder, days, self.panel, status, client=client, calendar=calendar,
                                vendor_factors={observer.NASDAQ: old[observer.NASDAQ]["provider_adj_factor"]},
                                clock=lambda: tick[0], pause=pause)
        return sync, folder, calls, status, calendar

    def test_mock_collection_throttles_and_stops_on_unverified_split(self):
        days = ["2026-11-23", "2026-11-24"]
        sync, folder, calls, status, calendar = self.dispatch(days, split_on=days[1])
        with self.assertRaisesRegex(ValueError, "513100.SH.*缺已核验权益事件"):
            sync()
        self.assertEqual(len(calls), 24)
        self.assertEqual({code for _, _, _, code in calls}, set(sidecar.CROSS_CODES))
        self.assertTrue(all(b[0] - a[0] >= 1.15 - 1e-12 for a, b in zip(calls, calls[1:])))
        self.assertEqual(status, {"market_http_requests": 0, "mock_dispatches": 24})
        quotes = observer.quote_prefix(self.root, calendar)
        self.assertEqual(list(quotes), days[:1])
        row = quotes[days[0]]["quotes"][observer.NASDAQ]
        self.assertEqual((row["adj_factor"], row["provider_adj_factor"]), (5., 5.0019))
        self.assertEqual(len(list(folder.rglob("*.receipt.json"))), 24)
        self.assertFalse((folder / "sessions/2026-11-24.json").exists())
        packet = folder / "sessions/2026-11-23.json"
        tampered = fs.load(packet)
        tampered["quotes"][observer.NASDAQ]["adj_factor"] = 6
        fs.write(packet, tampered)
        with self.assertRaisesRegex(ValueError, "报价与核销原始回包"):
            observer.quote_prefix(self.root, calendar)

    def test_rejected_reply_is_redacted(self):
        sync, folder, calls, status, _ = self.dispatch(["2026-11-23"], reject_on="2026-11-23")
        with self.assertRaisesRegex(ValueError, "123"):
            sync()
        self.assertEqual(len(calls), 3)
        self.assertEqual(status["market_http_requests"], 0)
        rejected, = (p for p in folder.rglob("*.receipt.json") if fs.load(p)["result"] == "rejected")
        blob = rejected.with_name(rejected.name.removesuffix(".receipt.json") + ".json.gz")
        self.assertIn(b"[redacted]", gzip.decompress(blob.read_bytes()))
        self.assertNotIn(b"mock-private-token", rejected.read_bytes() + gzip.decompress(blob.read_bytes()))
        self.assertNotIn(b"https://", rejected.read_bytes() + gzip.decompress(blob.read_bytes()))

    def test_pending_api_keeps_legacy_contract_and_nasdaq_split(self):
        observer.refresh(self.config)
        data = self.get("observer/summary")
        self.assertEqual({r["route"] for r in data["lines"]}, {"E4M_INDCAP1", "X3_XASSET", "BLEND_60_40"})
        self.assertTrue(all(row["legacy_archived"] for row in data["lines"]))
        pillar = data["three_pillar"]
        self.assertEqual(pillar["primary_key"], observer.PRIMARY)
        self.assertEqual(pillar["low_vol_key"], observer.LOW_VOL)
        self.assertEqual(pillar["macro_key"], observer.MACRO)
        self.assertEqual(pillar["v3_key"], V3)
        v3, = [line for line in pillar["lines"] if line["route"] == V3]
        ticket, = [row for row in pillar["reference_tickets"] if row["route"] == V3]
        self.assertEqual(set(v3["anchors"]), {"IS", "OOS", "W_Bear"})
        self.assertIsNone(v3["weak_bond_active"])
        self.assertIn("非现役主账本指令", ticket["label"])
        self.assertTrue(all("weak_bond_active" not in line for line in pillar["lines"] if line["route"] != V3))
        self.assertTrue(all("weak_bond_active" not in row for row in pillar["reference_tickets"] if row["route"] != V3))
        spec = self.client.get("/openapi.json").json()["components"]["schemas"]
        self.assertEqual(spec["ThreePillar"]["properties"]["v3_key"]["const"], V3)
        self.assertIn("weak_bond_active", spec["V3PillarLine"]["properties"])
        self.assertEqual(pillar["xasset_quotes_status"], "pending_sidecar_sync")
        self.assertEqual({r["latest_verified_day"] for r in pillar["etf_coverage"]}, {fs.FREEZE})
        self.assertEqual({r["as_of"] for r in pillar["macro_allocations"]}, {"2026-10-30"})
        self.assertEqual([r["weight_pct"] for r in pillar["macro_allocations"]], [0, 50, 50])
        self.assertTrue(all(r["vol_60d_pct"] > 0 for r in pillar["macro_allocations"]))
        self.assertEqual(pillar["next_monthly_rebalance_day"], "2026-11-30")
        self.assertIn("IOPV", pillar["qdii_premium_notice"])
        self.assertTrue(all(r["nav_cents"] is None and r["forward_sessions"] is None for r in pillar["lines"]))
        nav = self.get("observer/nav")
        self.assertEqual(nav["points"], nav["three_pillar"]["points"])
        radar = self.get("market/radar")
        self.assertEqual(len(radar["items"]), 9)
        self.assertEqual(radar["quarantined"], [])
        nasdaq = next(r for r in radar["items"] if r["code"] == observer.NASDAQ)
        self.assertEqual(nasdaq["status"], "verified")
        self.assertGreater(nasdaq["sharpe_mom"], 0)
        chart = self.get("market/kline/513100.SH?limit=25&as_of=2022-01-14")
        event, = [r for r in chart["events"] if r["kind"] == "split"]
        self.assertEqual((event["day"], event["ratio_numerator"], event["ratio_denominator"]), ("2022-01-14", 5, 1))
        self.assertLess(abs(chart["bars"][-1]["close"] / chart["bars"][-2]["close"] - 1), .03)
        brief = self.get("shadow/daily-brief")
        self.assertIn("三柱 60/40", brief["observer_tip"])
        self.assertIn("铝", str(brief["e4m_summary"]["concentrated_industries"]))
        accuracy = self.get("audit/accuracy")["macro_accuracy"]
        self.assertEqual((accuracy["w1_hit_rate_pct"], accuracy["oos_hit_rate_pct"]), (64.79, 68.89))

    def test_mock_prefix_emits_only_verified_forward_nav_and_augments_radar(self):
        days = ["2026-11-23", "2026-11-24"]
        sync, _, _, status, _ = self.dispatch(days)
        sync()
        self.assertEqual(status["market_http_requests"], 0)
        first = observer.refresh(self.config)
        self.assertEqual(first["xasset_quotes_status"], "synced")
        path = self.root / observer.FOLDER / observer.DB_NAME
        db_sha = digest(path)
        self.assertEqual(observer.refresh(self.config), first)
        self.assertEqual(digest(path), db_sha)
        pillar = self.get("observer/nav")["three_pillar"]
        self.assertEqual(len(pillar["points"]), 8)
        self.assertEqual(sum(r["route"] == V3 for r in pillar["points"]), 2)
        v3_ticket, = [row for row in pillar["reference_tickets"] if row["route"] == V3]
        self.assertIsInstance(v3_ticket["weak_bond_active"], bool)
        self.assertEqual({r["day"] for r in pillar["points"]}, set(days))
        self.assertTrue(all(r["forward_sessions"] == 2 for r in pillar["lines"]))
        radar = self.get("market/radar")
        self.assertEqual({r["as_of"] for r in radar["items"]}, {days[-1]})
        codes, _ = LiveQuoteService(self.config).instruments(days[-1], 450000)
        self.assertLessEqual(len(codes), 30)
        self.assertTrue(set(sidecar.CROSS_CODES) <= set(codes))

    def test_forecast_matures_in_same_database(self):
        history = observer.signed_funds()[3]
        dates = (*history.days, "2026-11-30", "2026-12-31")
        tail = np.ones((2, len(history.codes)))
        tail[1, history.codes.index(observer.NASDAQ)] = 1.2
        tail[1] *= history.adjusted[-1]
        tail[0] = history.adjusted[-1]
        adjustment = np.vstack((history.adjusted, tail))
        peers = [c for c in history.codes if c not in sidecar.CROSS_CODES]
        view = SimpleNamespace(fund_dates=dates, funds=history.codes,
                               fund_cols={c: i for i, c in enumerate(history.codes)},
                               etf=dict(close=adjustment, adj_factor=np.ones_like(adjustment)),
                               fund_opened=np.vstack((history.opened, np.ones_like(tail, dtype=bool))),
                               xmanifest={"verified_sidecar_codes": [c for c in history.codes if c not in peers]})
        calendar = ["2026-11-30", "2026-12-01", "2026-12-31", "2027-01-04"]
        early = SimpleNamespace(**(vars(view) | dict(fund_dates=dates[:-1])))
        with patch.object(observer, "trade_calendar", return_value=calendar):
            with patch("backend.app.services.market_service.market_view", return_value=early):
                self.assertEqual(phase15_forecast.refresh(self.config)["macro_signals"], 1)
            self.assertEqual(self.get("audit/accuracy")["macro_accuracy"]["records"][0]["status"], "pending_maturity")
            with patch("backend.app.services.market_service.market_view", return_value=view):
                phase15_forecast.refresh(self.config)
                phase15_forecast.refresh(self.config)
        macro = self.get("audit/accuracy")["macro_accuracy"]
        self.assertEqual(macro["matured_count"], 1)
        self.assertTrue(macro["records"][-1]["won"])
        self.assertEqual(macro["records"][-1]["status"], "matured")
        with closing(sqlite3.connect(self.root / "audit/forecast_audit.sqlite3")) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM macro_monthly").fetchone()[0], 2)
            self.assertEqual({window: json.loads(payload)["etf_hit_rate_pct"] for window, payload in
                              connection.execute("SELECT window,payload FROM macro_baselines")},
                             {"W1": 64.79, "OOS": 68.89})

    def test_sidecar_failure_cannot_block_forecast_or_scheduler(self):
        with (patch.object(observer, "refresh", side_effect=RuntimeError("mock")),
              patch.object(phase15_forecast, "refresh") as forecast):
            poll.refresh_phase15(self.config, allow_market_http=False)
        forecast.assert_called_once_with(self.config)
        with patch.object(observer, "refresh") as journal, patch.object(phase15_forecast, "refresh", side_effect=OSError):
            poll.refresh_phase15(self.config, allow_market_http=False)
        journal.assert_called_once_with(self.config, allow_market_http=False)


def date_iso(stamp):
    return f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}"
