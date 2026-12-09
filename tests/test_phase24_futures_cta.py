"""Offline lake, real-futures ledger, admission and Phase 24 study regressions."""

from collections import defaultdict
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.phase23_schemas import DataCenterFuturesRequest
from backend.app.phase24_schemas import Phase24FuturesRequest, Phase24FuturesRun
from backend.app.services.data_center_read import lake_snapshot
from backend.app.services import data_center_service as runner
from backend.app.services.phase19_offline import forbid_http
from backend.export_openapi import phase24_contents
from core.integrity import APPROVED_V4, verify_frozen_locks
from research.cn_futures import cta_backtest as cta
from research.lake import cn_futures as lake
from research.lake import czce_warehouse as czce
from research.lake.ine_warehouse import verify_sc_units
from research.lake.catalog import connect
from research.lake.offline import ROOT, digest
from scripts import run_phase24_futures_cta_study as study


def weekdays(first, count):
    days = []
    while len(days) < count:
        if first.weekday() < 5:
            days.append(first)
        first += timedelta(days=1)
    return days


class FuturesProvider:
    def __init__(self, days):
        self.days = days
        self.calls = []
        self.starts = {product: (days[1] if product in {"SC", "LH", "LC", "EC", "PS"} else days[0])
                       for product in lake.MACRO_PRODUCTS}
        self.codes = {
            product: tuple(f"{product}{suffix}.{spec.exchange}" for suffix in
                           (("505", "506") if spec.exchange == "CZCE" else ("2505", "2506")))
            for product, spec in lake.PRODUCT_SPECS.items() if product in self.starts
        }

    def query(self, api, params, fields):
        self.calls.append((api, params))
        if api == "fut_basic":
            venue = params["exchange"]
            return [dict(ts_code=code, exchange=venue, fut_code=product, multiplier=5,
                         list_date=self.starts[product].isoformat(), delist_date=f"2025-0{5+index}-20",
                         quote_unit="元/吨") for product, codes in self.codes.items()
                    if lake.PRODUCT_SPECS[product].exchange == venue for index, code in enumerate(codes)]
        if "trade_date" in params:
            return self.day_rows(api, params, date.fromisoformat(params["trade_date"]))
        first, last = (date.fromisoformat(params[key]) for key in ("start_date", "end_date"))
        rows = [row for d in self.days if first <= d <= last for row in self.day_rows(api, params, d)]
        return rows[:lake.WSR_LIMIT] if api == "fut_wsr" else rows

    def day_rows(self, api, params, d):
        stamp = d.strftime("%Y%m%d")
        if api == "fut_daily":
            rows = []
            for product, codes in self.codes.items():
                if d < self.starts[product] or ("exchange" in params and
                                               lake.PRODUCT_SPECS[product].exchange != params["exchange"]):
                    continue
                for i, code in enumerate(codes):
                    if params.get("ts_code", code) != code:
                        continue
                    price = 105 if i == 0 else 100
                    oi = 200 if i == (1 if d == self.days[1] else 0) else 100
                    rows.append(dict(ts_code=code, trade_date=stamp, open=price, high=price,
                                     low=price, close=price, settle=price, pre_settle=price, vol=100, oi=oi, amount=500))
            return rows
        return [dict(trade_date=stamp, symbol=product, fut_name=product, warehouse="fixture",
                     unit={"SC": "桶", "AG": "千克", "AU": "千克"}.get(product, "吨"),
                     vol=100 + (d - self.days[0]).days)
                for product in self.starts if d >= self.starts[product] and product != "EC"
                and params.get("symbol", product) == product]


def tape_for(days, products=("CU",), *, price=100., multiplier=100., volatility=.10):
    expiry = date(2030, 1, 1)
    signals = {day: {p: cta.Signal(p+"A", price, multiplier, 2, 3, volatility, volatility,
                                  carry=.12, destock=.15) for p in products} for day in days}
    quotes = {day: {p+"A": cta.Quote(price, price, multiplier, expiry, price * 1.4, price * .6)
                    for p in products} for day in days}
    return signals, quotes


def pickup_workbook(rows):
    sheet = ET.Element("worksheet")
    data = ET.SubElement(sheet, "sheetData")
    for values in rows:
        row = ET.SubElement(data, "row")
        for col, value in zip("ABCDEFGH", values):
            if value is not None:
                cell = ET.SubElement(row, "c", r=col + str(len(data)), t="inlineStr")
                ET.SubElement(ET.SubElement(cell, "is"), "t").text = value
    workbook = BytesIO()
    with ZipFile(workbook, "w") as archive:
        archive.writestr("xl/worksheets/sheet2.xml", ET.tostring(sheet))
    return workbook.getvalue()


class Phase24Tests(TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.audit["market_http_requests"], 0))

    def test_sc_new_exchange_schema_preserves_subtotal_and_detail_checks(self):
        stamp = date(2024, 3, 21)
        common = dict(VARNAME="中质含硫原油", WGHTUNIT="3")
        lines = [
            dict(common, ROWSTATUS="0", REGNAME="辽宁$$Liaoning", WHABBRNAME="中油大连保税",
                 WRTWGHTS=2738000),
            dict(common, ROWSTATUS="0", REGNAME="辽宁$$Liaoning", WHABBRNAME="中油大连国际",
                 WRTWGHTS=1101000),
            dict(common, ROWSTATUS="1", REGNAME="辽宁$$Liaoning", WRTWGHTS=3839000),
            dict(common, ROWSTATUS="2", REGNAME="", WRTWGHTS=3839000),
        ]
        observed = [("中油大连保税", 2738000), ("中油大连国际", 1101000)]

        def payload():
            return json.dumps(dict(o_tradingday="20240321", o_cursor=lines)).encode()

        self.assertEqual(verify_sc_units(payload(), stamp, observed)["verified_total"], 3839000)
        lines[2]["WRTWGHTS"] = 3838999
        with self.assertRaisesRegex(ValueError, "subtotal"):
            verify_sc_units(payload(), stamp, observed)
        lines[2]["WRTWGHTS"] = 3839000
        with self.assertRaisesRegex(ValueError, "detail"):
            verify_sc_units(payload(), stamp, observed[:-1])

    def test_presets_late_listings_cash_settlement_czce_and_carry(self):
        days = weekdays(date(2025, 1, 6), 5)
        provider = FuturesProvider(days)
        root = Path(self.enterContext(TemporaryDirectory()))
        self.assertEqual((len(lake.PRESETS["legacy8"]), len(lake.PRESETS["macro17"]), len(lake.PRESETS["all18"])),
                         (8, 17, 18))
        lake.synchronize(root, provider, lake.MACRO_PRODUCTS, days[0], days[-1])
        _, _, snapshot = lake_snapshot(root.resolve())
        self.assertEqual({record["underlying"] for record in snapshot},set(lake.MACRO_PRODUCTS))
        with connect(root / "meta/catalog.duckdb", read_only=True) as db:
            counts = db.execute("SELECT count(distinct underlying) FROM v_cn_futures_daily_bars").fetchone()
            self.assertEqual(counts, (17,))
            self.assertEqual(db.execute(
                "SELECT min(trade_date) FROM v_cn_futures_daily_bars WHERE underlying='PS'").fetchone(), (days[1],))
            self.assertEqual(db.execute(
                "SELECT count(*) FROM v_cn_futures_warehouse_receipts WHERE underlying='EC'").fetchone(), (0,))
            self.assertEqual(db.execute(
                "SELECT contract_code FROM v_cn_futures_contracts WHERE underlying='FG' ORDER BY contract_code LIMIT 1"
            ).fetchone(), ("FG505.CZCE",))
            day, code, nxt, as_of, carry = db.execute("""
                SELECT trade_date,dominant_contract,next_contract,oi_as_of,carry_ann
                FROM v_cn_futures_term_structure WHERE underlying='CU' ORDER BY trade_date LIMIT 1
            """).fetchone()
            self.assertEqual((day, code, nxt, as_of), (days[1], "CU2505.SHFE", "CU2506.SHFE", days[0]))
            self.assertAlmostEqual(carry, (.05 * 365) / 31, places=12)
            self.assertEqual(db.execute("""
                SELECT trade_date, oi_as_of FROM v_cn_futures_cta_panel
                WHERE underlying='CU' AND is_roll_day
            """).fetchall(), [(days[2], days[1])])

    def test_cash_only_range_skips_warehouse_and_limits_contract_life(self):
        days = weekdays(date(2025, 1, 6), 4)
        provider = FuturesProvider(days)
        root = Path(self.enterContext(TemporaryDirectory()))
        lake.synchronize(root, provider, ["EC"], days[0], days[-1])
        self.assertFalse(any(api == "fut_wsr" for api, _ in provider.calls))
        self.assertNotIn(days[0].strftime("%Y%m%d"),
                         [params["trade_date"] for api, params in provider.calls if api == "fut_daily"])

    def test_sc_zero_tonne_detail_does_not_mix_positive_units(self):
        current = date(2020, 4, 27)
        template = dict(trade_date="20200427", symbol="SC", vol_chg=0)
        rows = [dict(template, warehouse="原油库", unit="桶", vol=743000),
                dict(template, warehouse="空库点", unit="吨", vol=0),
                dict(template, warehouse="合计", unit="吨", vol=743000)]
        record = lake.warehouse_observation("SC", current, rows)
        self.assertEqual((record["total_vol"], record["unit"]), (743000, "桶"))
        with self.assertRaisesRegex(ValueError, "Mixed warehouse units"):
            lake.warehouse_observation("SC", current, [rows[0], dict(rows[1], vol=1), rows[2]])

    def test_sc_positive_unit_conflict_requires_matching_exchange_details(self):
        current = date(2020, 6, 12)
        template = dict(trade_date="20200612", symbol="SC", vol_chg=0)
        rows = [dict(template, warehouse="第一库", unit="桶", vol=1000),
                dict(template, warehouse="第二库", unit="吨", vol=2000)]
        official = dict(o_tradingday="20200612", o_cursor=[
            dict(VARNAME="中质含硫原油$$Crude", WHABBRNAME=name, WGHTUNIT="3", WRTWGHTS=str(size),
                 ROWSTATUS=kind, REGSORT="1")
            for name, size, kind in (("第一库", 1000, "0"), ("第二库", 2000, "0"),
                                     ("合计", 3000, "1"), ("总计", 3000, "2"))
        ])
        report = lambda _: json.dumps(official, ensure_ascii=False).encode("utf-8")
        record = lake.warehouse_observation("SC", current, rows, ine_report=report)
        self.assertEqual((record["total_vol"], record["unit"]), (3000, "桶"))
        self.assertEqual(json.loads(record["warehouses"])["unit_evidence"]["verified_total"], 3000)
        with self.assertRaisesRegex(lake.RangeAdmissionError, "ine_warehouse_evidence_rejected"):
            lake.warehouse_observation("SC", current, [rows[0], dict(rows[1], vol=2001)], ine_report=report)
        official["o_cursor"][-1]["WRTWGHTS"] = "3001"
        with self.assertRaisesRegex(lake.RangeAdmissionError, "ine_warehouse_evidence_rejected"):
            lake.warehouse_observation("SC", current, rows, ine_report=report)

    def test_single_mislabeled_stock_unit_requires_official_quantity_match(self):
        stamp = date(2019, 2, 22)
        for product, name, product_name, reported, expected, exchange_unit, include_total in (
                ("SC", "洋山石油", "中质含硫原油", 650000, "桶", "3", True),
                ("AG", "外运华东虹桥", "白银", 998271, "千克", "1", False),
                ("AU", "上期所交割库", "黄金", 2760, "千克", "1", False)):
            with self.subTest(product=product):
                row = dict(trade_date="20190222", symbol=product, warehouse=name, unit="吨", vol=reported)
                detail = dict(VARNAME=product_name, WGHTUNIT=exchange_unit, ROWSTATUS="0", REGSORT="0",
                              WHABBRNAME=name, WRTWGHTS=str(reported))
                lines = [detail]
                if product == "AG":
                    lines.append(dict(detail, ROWSTATUS="1", WHABBRNAME="合计"))
                if include_total:
                    lines.append(dict(detail, ROWSTATUS="2", REGSORT="999999999", WHABBRNAME="总计"))
                payload = lambda _: json.dumps(dict(o_tradingday="20190222", o_cursor=lines)).encode()
                record = lake.warehouse_observation(product, stamp, [row], ine_report=payload)
                self.assertEqual((record["total_vol"], record["unit"]), (reported, expected))
                self.assertIn("unit_evidence", json.loads(record["warehouses"]))
                with self.assertRaisesRegex(lake.RangeAdmissionError, "warehouse_evidence_rejected"):
                    lake.warehouse_observation(product, stamp, [dict(row, vol=reported+1)], ine_report=payload)

    def test_czce_one_positive_pickup_clears_locally_but_two_require_evidence(self):
        current = date(2024, 5, 27)
        template = dict(trade_date="20240527", symbol="MA", wh_id="0841",
                        warehouse="甲醇厂库", unit="张", vol_chg=0)
        calls = []

        def unavailable(day):
            calls.append(day)
            raise OSError("Offline official workbook")

        for volumes, expected in (((0, 0, 0, 0, 3000), 3000), ((0, 0), 0)):
            rows = [dict(template, vol=vol) for vol in volumes]
            record = lake.warehouse_observation("MA", current, rows, czce_workbook=unavailable)
            self.assertEqual(record["total_vol"], expected)
        exchange_http_requests = len(calls)
        self.assertEqual(exchange_http_requests, 0)
        rows = [dict(template, vol=vol) for vol in (500, 250)]
        with self.assertRaisesRegex(lake.RangeAdmissionError, "czce_pickup_evidence_rejected"):
            lake.warehouse_observation("MA", current, rows, czce_workbook=unavailable)
        self.assertEqual(calls, [current])
        with self.assertRaisesRegex(lake.RangeAdmissionError, "czce_pickup_evidence_rejected"):
            lake.warehouse_observation("MA", current, [dict(rows[0], vol=None), rows[1]],
                                       czce_workbook=unavailable)

    def test_czce_official_xls_only_after_xlsx_404_and_cached(self):
        current = date(2024, 6, 4)
        root = Path(self.enterContext(TemporaryDirectory()))
        workbook = czce.XLS_MAGIC + b"offline fixture"
        calls = []

        def download(url):
            calls.append(url)
            if url.endswith(".xlsx"):
                raise HTTPError(url, 404, "Missing", None, None)
            return workbook

        def forbidden(url):
            raise HTTPError(url, 403, "Forbidden", None, None)

        with self.assertRaises(HTTPError) as rejected:
            czce.local_workbook(root, current, forbidden)
        self.assertEqual(rejected.exception.code, 403)
        self.assertEqual(czce.local_workbook(root, current, download), workbook)
        self.assertEqual(czce.local_workbook(root, current, download), workbook)
        self.assertEqual(calls, [czce.official_url(current), czce.official_url(current, czce.LEGACY_WORKBOOK)])

        cells = [
            ["品种：甲醇MA 单位：张 日期：2024-06-04"],
            ["仓库编号", "仓库简称", "提货地点", "仓单数量(完税)", "仓单数量(保税)", "当日增减"],
            ["0841", "厂库", "第一提货点", 450., 50., 0.],
            ["", "", "第二提货点", 250., 0., 0.],
            ["小计", "", "", 700., 50., 0.],
            ["总计", "", "", 700., 50., 0.],
        ]
        sheet = SimpleNamespace(nrows=len(cells), row_values=cells.__getitem__,
                                row_types=lambda index: [0] * len(cells[index]))
        book = SimpleNamespace(nsheets=1, sheet_by_index=lambda _: sheet, release_resources=lambda: None)
        rows = [dict(trade_date="20240604", symbol="MA", wh_id="0841", warehouse="厂库",
                     unit="张", vol=volume, vol_chg=0) for volume in (250, 500)]
        with patch("xlrd.open_workbook", return_value=book):
            observed = lake.warehouse_observation("MA", current, rows,
                                                   czce_workbook=lambda day: czce.local_workbook(root, day, download))
        self.assertEqual(observed["total_vol"], 750)
        evidence = json.loads(observed["warehouses"])["pickup_evidence"]
        self.assertTrue(evidence["source_url"].endswith(".xls"))
        self.assertEqual(len(calls), 2)

        from xlrd import XL_CELL_ERROR
        kinds = [[0] * len(row) for row in cells]
        kinds[-1][3], cells[-1][3] = XL_CELL_ERROR, 15
        sheet.row_types = kinds.__getitem__
        with patch("xlrd.open_workbook", return_value=book):
            with self.assertRaises(ValueError):
                czce.official_pickups(workbook, current, "MA")

    def test_czce_glass_pickups_require_matching_official_rows_and_totals(self):
        current = date(2026, 9, 29)
        rows = [
            dict(trade_date="20260929", symbol="FG", fut_name="玻璃", wh_id="0922",
                 warehouse="永安资本（厂库）", unit="张", vol=vol, vol_chg=change)
            for vol, change in ((250, 75), (500, 500))
        ]
        workbook = pickup_workbook((
            ("品种：玻璃FG 单位：张 日期：2026-09-29",),
            ("仓库编号", "仓库简称", "提货地点", "仓单数量", "当日增减"),
            ("0922", "永安资本（厂库）", "永安当阳库", "500", "500"),
            (None, None, "永安沙河库", "250", "75"),
            ("小计", None, None, "750", "575"),
            ("总计", None, None, "750", "575"),
        ))
        with self.assertRaisesRegex(ValueError,"Conflicting warehouse totals"):
            lake.warehouse_observation("FG",current,rows)
        reader = lambda _: workbook
        record = lake.warehouse_observation("FG",current,rows,czce_workbook=reader)
        self.assertEqual(record["total_vol"],750)
        self.assertEqual(json.loads(record["warehouses"])["warehouses"],2)
        self.assertNotIn("place",rows[0])
        with self.assertRaisesRegex(ValueError,"czce_pickup_evidence_rejected"):
            lake.warehouse_observation("FG",current,[dict(rows[0],vol_chg=74),rows[1]],czce_workbook=reader)

    def test_czce_methanol_keeps_identical_quantities_at_different_pickups(self):
        current = date(2025,11,3)
        rows = [dict(trade_date="20251103",symbol="MA",wh_id="0841",warehouse="国贸石化（厂库）",
                     unit="张",vol=300,vol_chg=0)]*2
        workbook = pickup_workbook((
            ("品种：甲醇MA 单位：张 日期：2025-11-03",),
            ("仓库编号","仓库简称","提货地点","仓单数量(完税)","仓单数量(保税)","当日增减"),
            ("0841","国贸石化（厂库）","南沙","300","0","0"),
            (None,None,"泉州","250","50","0"),
            ("小计",None,None,"550","50","0"),
            ("总计",None,None,"550","50","0"),
        ))
        self.assertEqual(lake.warehouse_observation("MA",current,rows)["total_vol"],300)
        reconciled = lake.warehouse_observation("MA",current,rows,czce_workbook=lambda _:workbook)
        self.assertEqual(reconciled["total_vol"],600)

    def test_expiry_settlement_preserves_quantity_without_an_executable_open(self):
        expiry = date(2026, 1, 16)
        code = "FG2601.ZCE"
        contract = dict(exchange="CZCE", underlying="FG", list_date=date(2025, 10, 1),
                        delist_date=expiry, multiplier=20.)
        raw = dict(ts_code=code, trade_date="20260116", open=None, high=None, low=None, close=943.,
                   settle=943., pre_settle=943., vol=240., oi=0., amount=452.64)
        row, = lake.daily_rows([raw], expiry, "CZCE", {code: contract})
        lake.validate_daily([row])
        self.assertEqual((row["open"], row["settle"], row["vol"], row["amount"]), (None, 943., 240., 452.64))

    def test_fg1901_settlement_only_retains_zero_oi_and_quantity(self):
        expiry = date(2019, 1, 15)
        code = "FG1901.ZCE"
        contracts = {code: dict(exchange="CZCE", underlying="FG", list_date=date(2018, 1, 16),
                                delist_date=expiry, multiplier=20.)}
        raw = dict(ts_code=code, trade_date="20190115", open=None, high=None, low=None, close=None,
                   settle=1353., pre_settle=1360., vol=116., oi=0., amount=313.9)
        row, = lake.daily_rows([raw], expiry, "CZCE", contracts)
        zero = dict(raw, open=0, high="0.0", low=0, close=0)
        self.assertEqual(list(lake.daily_rows([zero], expiry, "CZCE", contracts)), [row])
        lake.validate_daily([row], contracts)
        self.assertEqual(tuple(row[key] for key in ("open", "high", "low", "close", "vol", "oi", "amount")),
                         (None, None, None, None, 116., 0., 313.9))
        for change in (dict(open=1353.), dict(close=0.), dict(settle=0.), dict(pre_settle=0.)):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    list(lake.daily_rows([dict(raw, **change)], expiry, "CZCE", contracts))
                with self.assertRaises(ValueError):
                    lake.validate_daily([dict(row, **change)])
        book = cta.Book(450_000)
        self.assertFalse(cta.executable(book, cta.Quote(None, 1353., 20., expiry, None, None), -1))
        self.assertEqual(book.unavailable_open_orders, 1)

    def test_fg2206_delivery_settlement_only_requires_window_and_all_ohlc_missing(self):
        current, expiry = date(2022,6,8), date(2022,6,15)
        code = "FG2206.ZCE"
        contracts = {code: dict(exchange="CZCE", underlying="FG", list_date=date(2021,6,16),
                                delist_date=expiry, multiplier=20.)}
        raw = dict(ts_code=code, trade_date="20220608", open=None, high=None, low=None, close=None,
                   settle=1769., pre_settle=1762., vol=133., oi=667., amount=473.48)
        row, = lake.daily_rows([raw], current, "CZCE", contracts)
        lake.validate_daily([row], contracts)
        self.assertEqual(row["oi"],667.)
        self.assertTrue(all(row[k] is None for k in ("open","high","low","close")))
        for change in (dict(open=1769.), dict(high=1770., low=1760.), dict(settle=0.), dict(pre_settle=0.)):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    list(lake.daily_rows([dict(raw,**change)], current, "CZCE", contracts))
                with self.assertRaises(ValueError):
                    lake.validate_daily([dict(row,**change)], contracts)
        boundary = expiry-timedelta(days=31)
        self.assertEqual(len(list(lake.daily_rows([dict(raw,trade_date=boundary.isoformat())],
                                                boundary, "CZCE", contracts))),1)
        earlier = boundary-timedelta(days=1)
        with self.assertRaises(ValueError):
            list(lake.daily_rows([dict(raw,trade_date=earlier.isoformat())],earlier,"CZCE",contracts))
        with self.assertRaisesRegex(ValueError,"outside the delivery window"):
            lake.validate_daily([dict(row,trade_date=earlier)], contracts)
        quote = cta.Quote(None,1769.,20.,expiry,None,None)
        book = cta.Book(450_000)
        book.positions["FG"] = cta.Position(code,2,1762.,20.,.1)
        pnl = defaultdict(float)
        book.mark_to({code:quote},pnl,at_open=True)
        self.assertFalse(cta.executable(book,quote,-1))
        self.assertEqual(book.equity,450_000.)
        book.mark_to({code:quote},pnl,at_open=False)
        self.assertEqual(book.equity,450_280.)

    def test_delivery_month_trade_without_auction_prices_is_admitted_and_defers_fill(self):
        current, expiry = date(2025, 12, 4), date(2025, 12, 12)
        code = "I2512.DCE"
        contract = dict(exchange="DCE", underlying="I", list_date=date(2024, 12, 13),
                        delist_date=expiry, multiplier=100.)
        contracts = {code: contract}
        raw = dict(ts_code=code, trade_date="20251204", open=None, high=None, low=None, close=795.,
                   settle=795., pre_settle=795., vol=73., oi=503., amount=580.35)
        for prices in ((None, None, None), ("", None, " "), (0, "0.0", 0)):
            with self.subTest(prices=prices):
                supplied = dict(raw, **dict(zip(lake.OHL, prices)))
                expected, = lake.normalize_untraded_quotes([supplied], contracts)
                self.assertEqual(expected, raw)
                row, = lake.daily_rows([supplied], current, "DCE", contracts)
                lake.validate_daily([row], contracts)
                self.assertEqual((row["open"], row["high"], row["low"], row["close"], row["vol"]),
                                 (None, None, None, 795., 73.))
        for change in (dict(close=0), dict(open=795., low=794.),
                       dict(settle=0), dict(pre_settle=0),
                       dict(open=795., high=794., low=793.), dict(open=795., high=800., low=796.)):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    list(lake.daily_rows([dict(raw, **change)], current, "DCE", contracts))
                with self.assertRaises(ValueError):
                    lake.validate_daily([dict(row, **change)])
        with self.assertRaisesRegex(ValueError, "listing interval"):
            lake.validate_daily([dict(row, trade_date=expiry+timedelta(days=1))], contracts)

        days = weekdays(current-timedelta(weeks=13), 70)
        self.assertEqual(days[65], current)
        signals, quotes = tape_for(days, ("I",), price=795.)
        for session in days:
            signals[session]["I"] = replace(signals[session]["I"], contract=code)
            quotes[session][code] = replace(quotes[session].pop("IA"), expiry=expiry)
        quotes[current][code] = replace(quotes[current][code], open=row["open"])
        book = cta.replay(days, signals, quotes, {days[64]}, start=days[0], campaign=cta.CAMPAIGNS[0],
                          target_vol=.10, capital=2_000_000, products=("I",))
        self.assertEqual(book.fills[0].day, days[66])
        self.assertEqual(book.unavailable_open_orders, 1)

    def test_existing_close_only_admission_outside_delivery_window(self):
        current = date(2020,11,6)
        code = "I2107.DCE"
        contracts = {code:dict(exchange="DCE",underlying="I",list_date=date(2020,7,15),
                               delist_date=date(2021,7,14),multiplier=100.)}
        raw = dict(ts_code=code,trade_date="20201106",open=None,high=None,low=None,
                   close=700.5,settle=700.5,pre_settle=700.5,vol=19.,oi=377.,amount=133.78)
        row, = lake.daily_rows([raw],current,"DCE",contracts)
        self.assertEqual(row["close"],700.5)
        self.assertIsNone(row["open"])
        lake.validate_daily([row],contracts)
        with self.assertRaises(ValueError):
            list(lake.daily_rows([dict(raw,close=None)],current,"DCE",contracts))

    def test_range_and_daily_lakes_match_with_saturated_warehouse_parents(self):
        days = weekdays(date(2025, 1, 6), 14)
        first = Path(self.enterContext(TemporaryDirectory()))
        second = Path(self.enterContext(TemporaryDirectory()))
        provider = FuturesProvider(days)
        audit = {}
        with patch.object(lake, "WSR_LIMIT", 6):
            daily = lake.synchronize(first, provider, lake.MACRO_PRODUCTS, days[0], days[-1], mode="daily")
            provider.calls.clear()
            ranged = lake.synchronize(second, provider, lake.MACRO_PRODUCTS, days[0], days[-1],
                                      mode="range", audit=audit)
            self.assertEqual(daily, ranged)
            self.assertEqual(audit["observed_products"], sorted(lake.MACRO_PRODUCTS))
            self.assertGreater(audit["warehouse_split_slices"], 0)
            self.assertEqual(audit["saturated_terminal_slices"], 0)
            self.assertTrue(all("ts_code" in params and "start_date" in params for api, params in provider.calls
                                if api == "fut_daily"))
            for name, order in (("v_cn_futures_daily_bars", "trade_date,contract_code"),
                                ("v_phase21_futures_roll", "trade_date,underlying"),
                                ("v_cn_futures_warehouse_receipts", "trade_date,underlying")):
                with (connect(first / "meta/catalog.duckdb", read_only=True) as lhs,
                      connect(second / "meta/catalog.duckdb", read_only=True) as rhs):
                    sql = f"select * from {name} order by {order}"
                    self.assertEqual(lhs.execute(sql).fetchall(), rhs.execute(sql).fetchall())
            provider.calls.clear()
            self.assertEqual(lake.synchronize(second, provider, lake.MACRO_PRODUCTS, days[0], days[-1],
                                              mode="range", resume=True), ranged)
            self.assertTrue(all(api == "fut_basic" for api, _ in provider.calls))

    def test_missing_limits_cannot_use_intraday_unlock(self):
        quote = cta.Quote(96., 96., 100., date(2025, 5, 1), None, None,
                          96., 96., 96., 100.)
        decisions, audits = [], []
        for bar in (quote, replace(quote, high=100., low=95., close=99.)):
            book = cta.Book(2_000_000)
            decisions.append(cta.executable(book, bar, -1))
            audits.append((book.blocked_orders, book.missing_limit_orders))
        self.assertEqual(decisions, [False, False])
        self.assertEqual(audits, [(1, 1), (1, 1)])

    def test_weekly_reprices_unchanged_trimmed_and_increased_exposure(self):
        day = date(2025, 4, 2)
        signals, tape = tape_for([day], ("CU", "AL"), price=1000., multiplier=100.)
        for old_lots, desired in ((1, 1), (2, 1), (1, 2)):
            with self.subTest(old=old_lots, desired=desired):
                book = cta.Book(2_000_000)
                book.positions["CU"] = cta.Position("CUA", old_lots, 1000., 100., .10)
                pending = {"CU": cta.Target(.021 * desired, .40), "AL": cta.Target(.012, .20)}
                cta.execute_open(book, day, signals[day], tape[day], pending, {}, .10, defaultdict(float))
                self.assertEqual(book.positions["CU"].lots, 1)
                self.assertNotIn("AL", book.positions)
                self.assertEqual(book.exposure()[1][cta.BUCKET["CU"]], 40_000.)

    def test_weekly_total_risk_cap_blocks_addition_in_an_empty_bucket(self):
        day = date(2025, 4, 2)
        retained = ("CU", "RB", "SC", "AU")
        signals, tape = tape_for([day], (*retained, "M"), price=1000., multiplier=100.)
        book = cta.Book(2_000_000)
        for product in retained:
            book.positions[product] = cta.Position(product + "A", 3, 1000., 100., .10)
        pending = {product: cta.Target(.023, .15) for product in retained}
        pending["M"] = cta.Target(.013, .25)
        cta.execute_open(book, day, signals[day], tape[day], pending, {}, .10, defaultdict(float))
        self.assertNotIn("M", book.positions)
        self.assertEqual({p: h.lots for p, h in book.positions.items()}, dict.fromkeys(retained, 3))
        self.assertEqual(sum(book.exposure()[1].values()), 180_000.)

    def test_coverage_rejects_tail_only_and_names_in_sample_gap(self):
        late = date(2025, 11, 3)
        days = [study.START, study.IS_END, late]
        panel, tape = tape_for([late], products=tuple(cta.BUCKET))
        root = Path(self.enterContext(TemporaryDirectory()))
        calendar = root / "calendar.csv"
        calendar.write_text("date,week_end\n" + "".join(f"{day},0\n" for day in days), encoding="utf8")
        args = SimpleNamespace(out=root / "out", calendar=calendar, opening_limits=None,
                               end=late, coverage_only=True)
        with (patch.object(study, "load_segment", return_value=(panel, tape)),
              patch.object(study, "connect") as db, patch.object(study, "register_phase20"),
              patch.object(study, "register_futures"), patch.object(study, "lock_candidates", side_effect=AssertionError("IS reached lock with a tail-only tape")) as lock):
            db.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
                (product, study.START) for product in cta.BUCKET]
            with self.assertRaisesRegex(ValueError, r"IS.*CU.*missing_signal=2"):
                study.run(args)
        lock.assert_not_called()

    def test_coverage_rejects_missing_official_price_and_oos_session(self):
        days = weekdays(date(2025, 11, 3), 3)
        panel, tape = tape_for(days, products=tuple(cta.BUCKET))
        tape[days[0]]["CUA"] = replace(tape[days[0]]["CUA"], down_limit=None)
        del panel[days[1]]["CU"]
        with self.assertRaisesRegex(ValueError, r"OOS.*CU.*missing_signal=1.*invalid_limits=1"):
            study.validate_coverage(days, panel, tape, dict.fromkeys(cta.BUCKET, days[0]),
                                    days[0], days[-1], "OOS")

    def test_study_admits_authenticated_first_listing_through_coverage_entry(self):
        launch, next_day = date(2018, 3, 26), date(2018, 3, 27)
        last = date(2023, 1, 23)
        days = [study.START, launch, next_day, study.IS_END, last]
        panel, tape = tape_for(days, products=tuple(cta.BUCKET))
        del panel[study.START]["SC"], panel[launch]["SC"]
        root = Path(self.enterContext(TemporaryDirectory()))
        calendar = root / "calendar.csv"
        calendar.write_text("date,week_end\n" + "".join(f"{d},0\n" for d in days), encoding="utf8")
        args = SimpleNamespace(out=root / "out", calendar=calendar, opening_limits=None,
                               end=last, coverage_only=True)
        receipt = dict(date=launch.isoformat(), contracts=["SCA"])
        with (patch.object(study, "load_segment", return_value=(panel, tape)),
              patch.object(study, "connect") as db, patch.object(study, "register_phase20"),
              patch.object(study, "register_futures"),
              patch.object(study, "validate_listing_days", create=True,
                           side_effect=[{"SC": receipt}, {}])):
            db.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
                (p, launch if p == "SC" else study.START) for p in cta.BUCKET]
            result = study.run(args)
        self.assertEqual(result["coverage"]["IS"]["SC"]["listing_no_signal"], receipt)
        self.assertEqual(result["coverage"]["IS"]["SC"]["expected_sessions"], 3)
        self.assertFalse(args.out.exists())

    def test_first_listing_requires_complete_evidence_and_preceding_session_rank(self):
        first, launch, following, later = weekdays(date(2021, 1, 7), 4)
        codes = ("LH2109.DCE", "LH2111.DCE")
        root = Path(self.enterContext(TemporaryDirectory()))
        notice = root / "listing.html"
        notice.write_bytes(b"fixture: only two first-listed contracts")
        listing = dict(launch_date=launch.isoformat(), next_session=following.isoformat(), exchange="DCE",
                       contracts=list(codes), source="https://example.test/listing", artifact=notice.name,
                       sha256=digest(notice))
        panel, tape = tape_for((first, launch, following, later), products=("LH", "CU"))
        del panel[first]["LH"], panel[launch]["LH"]
        del tape[launch]["LHA"]
        tape[launch][codes[0]] = tape[launch]["CUA"]
        tape[launch][codes[1]] = replace(tape[launch]["CUA"], open=None)
        panel[following]["LH"] = replace(panel[following]["LH"], contract=codes[0])
        tape[following][codes[0]] = tape[following]["LHA"]
        listed = {"LH": launch, "CU": first}
        with connect() as db:
            db.execute("""
                CREATE TABLE v_cn_futures_contracts(contract_code VARCHAR, underlying VARCHAR, exchange VARCHAR,
                    list_date DATE, delist_date DATE, multiplier DOUBLE);
                CREATE TABLE v_cn_futures_daily_bars(trade_date DATE, underlying VARCHAR, exchange VARCHAR,
                    contract_code VARCHAR, vol DOUBLE, oi DOUBLE);
                CREATE TABLE v_phase21_futures_roll(trade_date DATE, underlying VARCHAR, dominant_contract VARCHAR,
                    oi_as_of DATE, is_roll_day BOOLEAN);
            """)
            db.executemany("INSERT INTO v_cn_futures_contracts VALUES (?, 'LH', 'DCE', ?, DATE '2030-01-01', 100)",
                           [(code, launch) for code in codes])
            db.executemany("INSERT INTO v_cn_futures_daily_bars VALUES (?, 'LH', 'DCE', ?, ?, ?)",
                           [(launch, codes[0], 100, 200), (launch, codes[1], 0, 0)])
            db.execute("INSERT INTO v_phase21_futures_roll VALUES (?, 'LH', ?, ?, false)",
                       [following, codes[0], launch])
            evidence = {(launch, code): dict(up_limit=140., down_limit=60., source="fixture",
                        artifact_sha256=digest(notice), available_at=f"{launch}T08:55:00+08:00",
                        first_match_at=f"{launch}T08:59:00+08:00") for code in codes}

            def validate(**kwargs):
                return study.validate_listing_days(db, [first, launch, following, later], panel, tape,
                                                  listed, first, later, {"LH": listing}, root, evidence, **kwargs)

            with patch.object(study, "BUCKET", {"LH": "agriculture", "CU": "metals"}):
                audited = validate()
                coverage = study.validate_coverage([first, launch, following, later], panel, tape,
                                                   listed, first, later, "IS", listing_days=audited)
                self.assertEqual(coverage["LH"]["expected_sessions"], 3)
                self.assertEqual(coverage["LH"]["missing_signal"], 0)
                self.assertEqual(coverage["LH"]["listing_no_signal"]["date"], launch.isoformat())
                self.assertEqual(coverage["LH"]["listing_no_signal"]["contracts"], list(codes))
                del panel[later]["LH"]
                with self.assertRaisesRegex(ValueError, "LH missing_signal=1"):
                    study.validate_coverage([first, launch, following, later], panel, tape,
                                            listed, first, later, "IS", listing_days=audited)

            snapshot = evidence.pop((launch, codes[1]))
            with self.assertRaisesRegex(ValueError, "opening-limit evidence"):
                validate()
            quarantined = {(launch, codes[1])}
            audit = validate(quarantined=quarantined)["LH"]
            self.assertEqual(audit["unverified_opening_limits"], [codes[1]])
            self.assertEqual(list(audit["opening_limits"]), [codes[0]])
            self.assertEqual((audit["signal_count"], audit["orders_allowed"]), (0, 0))
            missing_bar = tape[launch].pop(codes[1])
            with self.assertRaisesRegex(ValueError, "daily bars or missing quote"):
                validate(quarantined=quarantined)
            tape[launch][codes[1]] = missing_bar
            evidence[launch, codes[1]] = snapshot
            quote = tape[launch][codes[0]]
            tape[launch][codes[0]] = replace(quote, open=150.)
            with self.assertRaisesRegex(ValueError, "opening limit"):
                validate()
            tape[launch][codes[0]] = quote
            db.execute("UPDATE v_phase21_futures_roll SET oi_as_of=trade_date")
            with self.assertRaisesRegex(ValueError, "first dominant"):
                validate()
            db.execute("UPDATE v_phase21_futures_roll SET oi_as_of=?", [launch])
            db.execute("UPDATE v_cn_futures_daily_bars SET oi=400 WHERE contract_code=?", [codes[1]])
            with self.assertRaisesRegex(ValueError, "first dominant"):
                validate()
            db.execute("INSERT INTO v_cn_futures_daily_bars SELECT * FROM v_cn_futures_daily_bars LIMIT 1")
            with self.assertRaisesRegex(ValueError, "daily bars"):
                validate()
            db.execute("DELETE FROM v_cn_futures_daily_bars WHERE contract_code=?", [codes[0]])
            with self.assertRaisesRegex(ValueError, "daily bars"):
                validate()
            notice.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "listing notice"):
                validate()

    def test_opening_limit_receipt_rejects_late_conflicting_and_modified_evidence(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        artifact = root / "original.csv"
        artifact.write_bytes(b"fixture original")
        receipt = root / "receipt.csv"
        header = ("trade_date,contract_code,up_limit,down_limit,available_at,first_match_at,"
                  "source,artifact,sha256\n")
        base = (f"2026-01-30,CU2603.SHF,140,60,2026-01-29T20:58:59+08:00,"
                f"2026-01-29T20:59:00+08:00,fixture,{artifact.name},{digest(artifact)}\n")
        receipt.write_text(header + base, encoding="utf8")
        key = date(2026, 1, 30), "CU2603.SHF"
        evidence = study.load_opening_limit_evidence(receipt)
        self.assertEqual(evidence[key]["down_limit"], 60.)
        gaps = root / "gaps.csv"
        gaps.write_text("date,contract,reason\n2026-01-30,CU2603.SHF,invalid_limit\n", encoding="utf8")
        day, code = key
        keys = tuple(study.snapshot_gap_keys(gaps, day, day))
        quote = cta.Quote(100., 100., 5., date(2026, 3, 1), 140., 60.)
        with self.assertRaisesRegex(ValueError, "verified=0 missing_or_invalid=1"):
            study.validate_snapshot_gaps(keys, {day: {code: quote}}, {})
        with self.assertRaisesRegex(ValueError, "mismatched"):
            study.validate_snapshot_gaps(keys, {day: {code: replace(quote, up_limit=141.)}}, evidence)
        verified = study.validate_snapshot_gaps(keys, {day: {code: quote}}, evidence)
        self.assertEqual((len(verified), verified[0]["contract"]), (1, code))
        for invalid, reason in (
                (base.replace("20:58:59", "20:59:00"), "before first matching"),
                (base + base.replace(",140,", ",141,"), "duplicate"),
                (base.replace(",60,", ",nan,"), "invalid prices"),
                (base.replace("2026-01-29T20:58:59", "2026-01-30T08:55:00"), "before first matching"),
        ):
            with self.subTest(reason=reason):
                receipt.write_text(header + invalid, encoding="utf8")
                with self.assertRaisesRegex(ValueError, reason):
                    study.load_opening_limit_evidence(receipt)
        receipt.write_text(header + base, encoding="utf8")
        artifact.write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "digest"):
            study.load_opening_limit_evidence(receipt)

    def test_replay_first_listing_has_no_order_and_rejects_a_pending_order(self):
        days = weekdays(date(2024, 1, 1), 71)
        launch = days[67]
        signals, quotes = tape_for(days, products=("LH", "CU"))
        for day in days[:68]:
            del signals[day]["LH"]
        kwargs = dict(start=days[0], campaign=cta.CAMPAIGNS[0], target_vol=.10, capital=2_000_000,
                      products=("LH", "CU"), listing_days={launch: {"LH"}})
        weekly = {days[66], launch}
        baseline = cta.replay(days, signals, quotes, weekly, **kwargs)
        quotes[launch]["LHA"] = replace(quotes[launch]["LHA"], settle=9999., high=15000., close=1000.)
        changed = cta.replay(days, signals, quotes, weekly, **kwargs)
        self.assertEqual((changed.fills, changed.daily), (baseline.fills, baseline.daily))
        self.assertTrue(any(fill.product == "CU" and fill.day == launch for fill in changed.fills))
        self.assertFalse(any(fill.product == "LH" for fill in changed.fills))
        self.assertEqual(changed.missing_limit_orders, 0)
        signals[launch]["LH"] = signals[days[-1]]["LH"]
        with self.assertRaisesRegex(ValueError, "First listing has signal or order state"):
            cta.replay(days, signals, quotes, weekly, **kwargs)
        del signals[launch]["LH"]
        with patch.object(cta, "allocate", return_value={"LH": cta.Target(.02, .10)}):
            with self.assertRaisesRegex(ValueError, "First listing has signal or order state"):
                cta.replay(days, signals, quotes, weekly, **kwargs)

    def test_official_guard_defers_locks_missing_limits_and_unavailable_opens(self):
        days = weekdays(date(2024, 7, 1), 70)
        signals, quotes = tape_for(days)
        d = days[65]
        quotes[d]["CUA"] = replace(quotes[d]["CUA"], open=104., high=104., low=104., close=104.,
                                   pre_settle=100., up_limit=None, down_limit=None)
        quotes[days[66]]["CUA"] = replace(quotes[d]["CUA"], open=None, high=None, low=None, close=None)
        quote = quotes[d]["CUA"]
        self.assertFalse(cta.executable(cta.Book(450_000), quote, -1))
        self.assertFalse(cta.executable(cta.Book(450_000), replace(
            quote, open=96., high=96., low=96., close=96.), -1))
        self.assertFalse(cta.executable(cta.Book(450_000), replace(
            quote, open=103., high=103., low=103., close=103.), 10))
        self.assertFalse(cta.executable(cta.Book(450_000), replace(
            quote, up_limit=104., down_limit=95.), 1))
        self.assertTrue(cta.executable(cta.Book(450_000), replace(quote, up_limit=105., down_limit=95.), 1))
        book = cta.replay(days, signals, quotes, {days[64]}, start=days[0], campaign=cta.CAMPAIGNS[0],
                          target_vol=.10, capital=2_000_000, products=("CU",))
        self.assertEqual(book.fills[0].day, days[67])
        self.assertEqual(book.missing_limit_orders, 2)
        self.assertEqual(book.unavailable_open_orders, 1)

    def test_historical_baseline_adapter_covers_both_capitals_on_common_days(self):
        days = weekdays(date(2023, 1, 20), 150)
        signed = {(route, capital): dict(first=0, end=len(days), nav=np.arange(500_000, 500_000 + len(days)))
                  for route in ("E4M", "THREE_PILLAR_60_40") for capital in cta.CAPITALS}
        with patch.object(study, "rebuild_signed_baselines",
                          return_value=([d.isoformat() for d in days], signed)) as rebuild:
            benchmarks = study.read_benchmarks(days[-1])
        rebuild.assert_called_once_with(study.ROOT)
        books = {capital: cta.Book(capital) for capital in cta.CAPITALS}
        for capital, book in books.items():
            book.daily = [dict(day=d, equity=capital * (1 + i * .001), margin=0., bucket_pnl={})
                          for i, d in enumerate(days)]
        result = study.review(books, benchmarks, days[-1])
        for capital in cta.CAPITALS:
            for mix in result["mixes_by_capital"][str(capital)].values():
                oos = mix["OOS"]
                self.assertEqual((oos["draws"], oos["block_sessions"], oos["core"]["sessions"]), (200, 20, 149))

    def test_receipt_rank_and_opening_limit_evidence_use_only_dated_rows(self):
        days = weekdays(date(2024, 7, 1), 125)
        provider = FuturesProvider(days)
        root = Path(self.enterContext(TemporaryDirectory()))
        lake.synchronize(root, provider, ["CU"], days[0], days[-1])
        path = root / "limits.parquet"
        pq.write_table(pa.Table.from_pylist([
            dict(trade_date=days[1], contract_code="CU2505.SHFE", up_limit=120., down_limit=90.)]), path)
        with connect(root / "meta/catalog.duckdb", read_only=True) as db:
            rank = dict(db.execute("SELECT trade_date,wsr_rank_120d FROM v_cn_futures_cta_panel").fetchall())
            self.assertIsNone(rank[days[118]])
            self.assertEqual(rank[days[119]], 1.)
            signals, quotes = study.load_segment(db, days[0], days[-1], path)
            self.assertEqual(signals[days[1]]["CU"].contract, "CU2505.SHFE")
            self.assertEqual(quotes[days[1]]["CU2505.SHFE"].up_limit, 120.)
            self.assertIsNone(quotes[days[2]]["CU2505.SHFE"].up_limit)

    def test_annualized_panel_volatility_matches_tsmom_horizons(self):
        days = weekdays(date(2025, 1, 6), 67)
        provider = FuturesProvider(days)
        root = Path(self.enterContext(TemporaryDirectory()))
        read = provider.day_rows

        def priced_rows(api, params, day):
            rows = read(api, params, day)
            if api == "fut_daily":
                for row in rows:
                    for field in ("open", "high", "low", "close", "settle"):
                        row[field] += (day - days[0]).days % 7
            return rows

        with patch.object(provider, "day_rows", side_effect=priced_rows):
            lake.synchronize(root, provider, ["CU"], days[0], days[-1])
        with connect(root / "meta/catalog.duckdb", read_only=True) as db:
            v20, v60 = db.execute("""
                SELECT vol_20d, vol_60d FROM v_cn_futures_cta_panel
                WHERE underlying='CU' AND trade_date=?
            """, [days[-1]]).fetchone()
            daily_returns = [row[0] for row in db.execute("""
                SELECT cont_ret FROM v_cn_futures_dominant_bars
                WHERE underlying='CU' ORDER BY trade_date DESC LIMIT 60
            """).fetchall()]
        self.assertAlmostEqual(v20, np.std(daily_returns[:20], ddof=1) * np.sqrt(242), places=12)
        self.assertAlmostEqual(v60, np.std(daily_returns, ddof=1) * np.sqrt(242), places=12)
        daily_risk = np.sqrt(1 / 242)
        annual_sharpe = 1.5
        base = cta.Signal("CUA", 100., 5., 0., 0., v20, v60)
        trend20 = replace(base, ret20=annual_sharpe * v20 * 20 / 242)
        trend60 = replace(base, ret60=annual_sharpe * v60 * 60 / 242)
        for horizon, signal in ((20, trend20), (60, trend60)):
            expected = .5 * annual_sharpe * daily_risk * np.sqrt(horizon)
            self.assertAlmostEqual(cta.trend_score(signal), expected, places=12)
        same_scale = replace(base, ret20=v20 * np.sqrt(20 / 242), ret60=v60 * np.sqrt(60 / 242))
        self.assertAlmostEqual(cta.trend_score(same_scale), 1.0, places=12)
        self.assertAlmostEqual(cta.score(replace(same_scale, carry=.15), cta.CAMPAIGNS[1]), 1.0, places=12)

    def test_decomposition_changes_only_direction_and_sizing_targets(self):
        day = date(2025, 4, 2)
        products = ("CU", "FG")
        signals, quotes = tape_for([day], products, price=100., multiplier=20., volatility=.04)
        signals[day]["FG"] = replace(signals[day]["FG"], ret20=-2., ret60=-3., vol60=.05)
        streak = dict.fromkeys(products, cta.WARMUP)
        positions = {}
        equity = 2_000_000
        for cell in cta.DECOMPOSITION:
            targets = cta.allocate(signals[day], streak, cell, .10, equity, equity, products)
            positions[cell] = tuple(targets[p].lots(equity, quotes[day][p + "A"]) for p in products)
        self.assertEqual(positions["LONG_FIXED"], (500, 500))
        self.assertEqual(positions["TSMOM_FIXED"], (500, -500))
        self.assertEqual(positions["LONG_SCALED"], (750, 600))
        self.assertEqual(positions["TSMOM_SCALED"], (750, -600))

    def test_wsr_resonance_and_missing_factor_fallback(self):
        original = cta.Signal("CUA", 100., 5., .5, .7, .15, .18, carry=.30, destock=.15)
        first, second, half, veto = cta.CAMPAIGNS
        combined = cta.score(original, second)
        self.assertGreater(combined, 0)
        self.assertEqual(cta.score(original, half), combined)
        opposing = replace(original, destock=-.20)
        self.assertEqual(cta.score(opposing, half), .5 * combined)
        self.assertEqual(cta.score(opposing, veto), 0)
        self.assertEqual(cta.score(replace(opposing, destock=-.05), veto), combined)
        self.assertEqual(cta.score(opposing, veto, cash_settled=True), combined)
        self.assertEqual(cta.score(replace(original, destock=None), half), combined)
        self.assertEqual(cta.score(replace(original, carry=None), second), cta.score(original, first))

    def test_real_settlement_and_blocked_atomic_roll(self):
        days = weekdays(date(2024, 7, 1), 72)
        signals, quotes = tape_for(days)
        for day in days[67:]:
            signals[day]["CU"] = replace(signals[day]["CU"], contract="CUB", settle=10_000., roll=day == days[67])
            quotes[day]["CUB"] = replace(quotes[day]["CUA"], open=120., settle=123., up_limit=140.)
        quotes[days[68]]["CUB"] = replace(quotes[days[68]]["CUB"], open=130., up_limit=130.)
        quotes[days[69]]["CUA"] = replace(quotes[days[69]]["CUA"], open=101., settle=105.)
        book = cta.replay(days, signals, quotes, {days[64]}, start=days[0], campaign=cta.CAMPAIGNS[0],
                          target_vol=.10, capital=2_000_000, products=("CU",))
        buy, close, roll = book.fills
        self.assertEqual((buy.day, close.day, roll.day), (days[65], days[69], days[69]))
        self.assertEqual((buy.contract, close.contract, roll.contract), ("CUA", "CUA", "CUB"))
        self.assertEqual((buy.price, close.price, roll.price), (120., 81., 140.))
        self.assertEqual(book.official_lock_orders, 1)
        self.assertEqual(close.lots, -buy.lots)
        for fill in book.fills:
            quote = quotes[fill.day][fill.contract]
            self.assertLessEqual(quote.down_limit, fill.price)
            self.assertLessEqual(fill.price, quote.up_limit)
            self.assertEqual(fill.fee, round(abs(fill.lots) * fill.price * 100 * .00015, 2))
            self.assertEqual(fill.slippage, abs(fill.lots) * 20 * 100)
        expected = round(book.daily[68]["equity"] + buy.lots * 100 + 300 * roll.lots
                         - close.fee - close.slippage - roll.fee - roll.slippage, 2)
        self.assertEqual(book.daily[69]["equity"], expected)
        self.assertGreater(book.blocked_orders, 0)
        self.assertTrue(all(abs(sum(row["bucket_pnl"].values()) -
                                (row["equity"] - previous["equity"])) < .01
                            for previous, row in zip(book.daily, book.daily[1:])))

    def test_bucket_and_margin_caps_light_filter_and_warmup(self):
        days = weekdays(date(2024, 7, 1), 68)
        for volatility in (.1, .005):
            signals, quotes = tape_for(days, volatility=volatility)
            book = cta.replay(days, signals, quotes, {days[63], days[64]}, start=days[0], campaign=cta.CAMPAIGNS[0],
                              target_vol=.10, capital=2_000_000, products=("CU",))
            self.assertEqual(book.fills[0].day, days[65])
            row = book.daily[65]
            self.assertLessEqual(row["margin"] / row["equity"], .40)
            self.assertLessEqual(row["bucket_risk"]["ai_export_metals"] / row["equity"], .03)
            if volatility == .005:
                self.assertGreater(row["margin"] / row["equity"], .38)
        signals, quotes = tape_for(days, products=("CU", "SN"), price=1000., multiplier=250.)
        light = cta.replay(days, signals, quotes, {days[64]}, start=days[0], campaign=cta.CAMPAIGNS[0],
                           target_vol=.10, capital=450_000, products=("CU", "SN"))
        self.assertEqual(light.fills, [])
        full = cta.replay(days, signals, quotes, {days[64]}, start=days[0], campaign=cta.CAMPAIGNS[0],
                          target_vol=.10, capital=2_000_000, products=("CU", "SN"))
        self.assertTrue(full.fills)

    def test_is_lock_ignores_future_data_and_paired_null_is_repeatable(self):
        days = weekdays(date(2022, 8, 1), 135)
        signals, quotes = tape_for(days, products=tuple(cta.BUCKET), price=1_000., multiplier=10.)
        weekly = {d for d in days if d.weekday() == 4}
        before = study.lock_candidates(days, signals, quotes, weekly)
        future = next(d for d in days if d > study.IS_END)
        signals[future]["CU"] = replace(signals[future]["CU"], ret20=-5., destock=-.99)
        quotes[future].clear()
        self.assertEqual(study.lock_candidates(days, signals, quotes, weekly), before)
        self.assertEqual(len(before["candidates"]), 8)
        self.assertEqual(max(row["last"] for row in before["candidates"] if row["status"] == "ok"), "2023-01-20")
        measured = study.paired_test(np.zeros(200), np.full(200, .01))
        self.assertEqual(measured, study.paired_test(np.zeros(200), np.full(200, .01)))
        self.assertEqual((measured["draws"], measured["blocks"]), (200, 10))
        self.assertLessEqual(measured["p_upper"], .05)

    def test_study_writes_the_lock_before_loading_oos_and_uses_signed_benchmark_columns(self):
        days = weekdays(study.START, 2080)
        signals, quotes = tape_for(days, products=tuple(cta.BUCKET), price=1_000., multiplier=10.)
        root = Path(self.enterContext(TemporaryDirectory()))
        calendar = root / "calendar.csv"
        calendar.write_text("date,week_end\n" + "".join(f"{d},{int(d.weekday() == 4)}\n" for d in days), encoding="utf-8")
        benchmark = root / "signed_fixture.csv"
        benchmark.write_text("trade_date,E4M,THREE_PILLAR_60_40\n" + "".join(
            f"{d},{1000 + i},{1000 + 2 * i}\n" for i, d in enumerate(days)), encoding="utf-8")
        limits = root / "limits.parquet"
        limits.touch()
        # This synthetic universe is already listed at START.
        listing_policy = root / "listing_policy.json"
        listing_policy.write_text("{}", encoding="utf8")
        out = root / "report"
        args = SimpleNamespace(out=out, calendar=calendar, opening_limits=limits, end=days[-1],
                               benchmark_nav=benchmark, benchmark_sha256=digest(benchmark), three_pillar_db=None)
        calls = []

        def load(_db, begin, end, _limits):
            self.assertEqual((out / "phase24_is_lock.json").is_file(), begin == study.OOS_START)
            calls.append((begin, end))
            return ({d: signals[d] for d in days if begin <= d <= end},
                    {d: quotes[d] for d in days if begin <= d <= end})

        with (patch.object(study, "load_segment", side_effect=load),
              patch.object(study, "connect") as db, patch.object(study, "register_phase20"),
              patch.object(study, "register_futures"), patch.object(study, "LISTING_POLICY", listing_policy)):
            db.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [
                (product, study.START) for product in cta.BUCKET]
            result = study.run(args)
            self.assertEqual(result["market_http_requests"], 0)
            self.assertEqual(result["verdict"], "ARCHIVE_ONLY")
            self.assertEqual(result["benchmark_coverage"]["E4M"]["observations"], len(days))
            self.assertEqual(result["mixes"]["E4M"]["OOS"]["draws"], 200)
            self.assertEqual(set(result["decomposition_2x2"]), {"2000000", "450000"})
            for comparison in result["decomposition_2x2"].values():
                self.assertEqual(tuple(comparison["cells"]), tuple(cta.DECOMPOSITION))
                for cell in comparison["cells"].values():
                    self.assertIn("OOS", cell["windows"])
            self.assertGreater(result["score_distribution"]["tsmom"]["observations"], 0)
            self.assertTrue((out / "phase24_report.md").is_file())
            self.assertTrue((out / "phase24_verdict.json").is_file())
            with self.assertRaisesRegex(ValueError, "already contains"):
                study.run(args)
        self.assertEqual(calls, [(date(2015, 12, 15), study.IS_END), (study.OOS_START, days[-1])])

    def test_study_quarantines_known_snapshot_and_counts_the_actual_rejection(self):
        days = [study.START, *weekdays(date(2022, 9, 27), 110)]
        first_oos = next(day for day in days if day >= study.OOS_START)
        panel, tape = tape_for(days, price=1000., multiplier=10.)
        panel[study.IS_END]["CU"] = replace(panel[study.IS_END]["CU"], ret20=-2., ret60=-3.)
        valid_quote = tape[first_oos]["CUA"]
        tape[first_oos]["CUA"] = replace(valid_quote, high=1500., low=900., close=1350.)
        root = Path(self.enterContext(TemporaryDirectory()))
        calendar = root / "calendar.csv"
        calendar.write_text("date,week_end\n" + "".join(f"{d},{int(d.weekday() == 4)}\n" for d in days), encoding="utf8")
        policy = root / "listing_policy.json"
        policy.write_text("{}", encoding="utf8")
        gaps = root / "gaps.csv"
        gaps.write_text(f"date,contract,reason\n{first_oos},CUA,invalid_limit\n", encoding="utf8")
        benchmark = root / "benchmark.csv"
        benchmark.write_text("trade_date,E4M,THREE_PILLAR_60_40\n" + "".join(
            f"{d},{1000 + i},{1000 + 2 * i}\n" for i, d in enumerate(days)), encoding="utf8")
        out = root / "report"
        args = SimpleNamespace(out=out, calendar=calendar, opening_limits=None, end=days[-1],
                               coverage_only=True, benchmark_nav=benchmark, benchmark_sha256=digest(benchmark))

        def load(_db, begin, end, _limits):
            if not args.coverage_only:
                self.assertEqual((out / "phase24_is_lock.json").exists(), begin == study.OOS_START)
            return ({d: panel[d] for d in days if begin <= d <= end},
                    {d: tape[d].copy() for d in days if begin <= d <= end})

        with (patch.object(study, "load_segment", side_effect=load),
              patch.object(study, "connect") as db, patch.object(study, "register_phase20"),
              patch.object(study, "register_futures"), patch.object(study, "LISTING_POLICY", policy),
              patch.object(study, "OPENING_SNAPSHOT_GAPS", gaps), patch.object(study, "BUCKET", {"CU": cta.BUCKET["CU"]})):
            db.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = [("CU", study.START)]
            result = study.run(args)
            self.assertEqual(result["coverage"]["OOS"]["CU"]["quarantined_limits"], 1)
            self.assertEqual(result["verified_opening_snapshots"], 0)
            self.assertFalse(args.out.exists())

            tape[first_oos]["CUA"] = replace(valid_quote, settle=None)
            with self.assertRaisesRegex(ValueError, "missing_signal=1"):
                study.run(args)
            tape[first_oos]["CUA"] = valid_quote
            next_oos = next(day for day in days if day > first_oos)
            tape[next_oos]["CUA"] = replace(valid_quote, up_limit=None)
            with self.assertRaisesRegex(ValueError, "invalid_limits=1"):
                study.run(args)
            tape[next_oos]["CUA"] = valid_quote

            args.coverage_only = False
            result = study.run(args)
        self.assertEqual(result["missing_limit_orders"], 2)
        self.assertEqual(result["verdict"], "ARCHIVE_ONLY")
        self.assertFalse(result["gates"]["opening_limit_evidence"])
        self.assertEqual(result["opening_evidence"]["quarantined"], [
            {"trade_date": first_oos.isoformat(), "contract": "CUA"}])

    def test_phase24_request_does_not_relax_phase23_or_frozen_paths(self):
        payload = dict(products=list(lake.MACRO_PRODUCTS), start_date="2025-01-01", allow_market_http=True)
        with self.assertRaises(ValueError):
            DataCenterFuturesRequest(task_type="lake_futures_sync", **payload)
        self.assertEqual(Phase24FuturesRequest(task_type="lake_futures_sync_phase24", **payload).products, payload["products"])
        actual = verify_frozen_locks(ROOT)
        self.assertEqual({k: actual[k] for k in APPROVED_V4}, APPROVED_V4)
        for path, expected in phase24_contents().items():
            self.assertEqual(path.read_bytes(), expected.encode("utf-8"))
        protected = ["engine.py", "offline/engine.js", "deploy/requirements-cloud.txt", "backend/requirements-api.txt",
                     "docker-compose.yml", "reports", *[path.relative_to(ROOT).as_posix()
                         for path in (ROOT / "backend").glob("openapi*.json") if path.name != "openapi_phase24.json"]]
        status = subprocess.run(["git", "diff", "--exit-code", "HEAD",
                                 "--", *protected], cwd=ROOT, capture_output=True, check=False,
                                env=dict(os.environ, GIT_CONFIG_COUNT="0"))
        self.assertEqual(status.returncode, 0, status.stderr.decode("utf-8", errors="replace"))


class Phase24ApiTests(TestCase):
    def test_macro_submission_and_history_use_the_additive_contract(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        settings = replace(Settings.from_env(), shadow_dir=root, database=root / "shadow_v7a.sqlite3",
                           api_read_only=False, live_quotes_enabled=False, basic_auth_user="", basic_auth_password="")
        client = self.enterContext(TestClient(create_app(settings), base_url="http://localhost"))
        path = "/api/v1/data-center"
        request = Phase24FuturesRequest(task_type="lake_futures_sync_phase24", products=list(lake.MACRO_PRODUCTS),
                                        allow_market_http=True)
        job = Phase24FuturesRun(id=uuid4(), task_type=request.task_type, request=request, state="queued",
                                created_at=runner.ops.now(), stage="queued", message="queued")
        with (forbid_http() as audit, patch.object(runner, "start_run", return_value=job) as start,
              patch.object(runner, "reconcile_runs", return_value=[job])):
            response = client.post(path + "/phase24/runs", json=request.model_dump(mode="json"),
                                   headers={"Origin": "http://localhost", "X-Shadow-Ops": "1"})
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.json()["request"]["products"], list(lake.MACRO_PRODUCTS))
            start.assert_called_once_with(settings, request)
            self.assertEqual(client.get(path + "/runs").json(), [])
            self.assertEqual(client.get(path + "/phase24/runs").json()[0]["id"], str(job.id))
            self.assertNotIn(path + "/phase24/runs", client.get("/openapi.json").json()["paths"])
            self.assertIn(path + "/phase24/runs", client.get(path + "/phase24/openapi.json").json()["paths"])
        self.assertEqual(audit["market_http_requests"], 0)
