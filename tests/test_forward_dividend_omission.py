"""Offline admission of official forward-dividend evidence."""

from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from backend.app.services.phase19_offline import forbid_http
from scripts import collect_forward_session as collector


class ForwardDividendTests(TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.audit["market_http_requests"], 0))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.market = Mock()
        self.market.get.return_value = []

    def evidence(self, day, code, **changes):
        path = self.root / "data/verified/forward_dividends" / day / (code + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        pdf = b"%PDF-1.7\nfixture\n%%EOF"
        path.with_suffix(".pdf").write_bytes(pdf)
        item = dict(ts_code=code, announcement_date="2026-11-20", record_date="2026-12-02",
                    ex_date=day, pay_date=day, holder_cash=.0789, ref_cash=.0789, bonus=0,
                    source_url="https://static.sse.com.cn/disclosure/example.pdf",
                    announcement_sha256=collector.fs.digest(pdf))
        collector.fs.write(path, item | changes)
        return path

    def test_official_omission_remains_subject_to_ex_reference_reconciliation(self):
        day, code = "2026-12-03", "601816.SH"
        self.evidence(day, code)
        self.evidence(day, "601618.SH", announcement_sha256="invalid_for_non_target")
        with patch.object(collector.fs, "ROOT", self.root):
            result = collector.security_events(self.market, day, {code}, {code: {"close": 5.28}},
                                               {code: {"pre_close": 5.20}})
            self.assertEqual(len(result), 1)
            self.assertEqual((result[0]["holder_cash"], result[0]["ref_cash"]), (.0789, .0789))
            self.assertEqual(result[0]["source"], "verified_official_notice")
            self.assertIn("announcement_sha256", result[0]["reference_evidence"])
            with self.assertRaisesRegex(collector.Invalid, "除权参考价"):
                collector.security_events(self.market, day, {code}, {code: {"close": 5.28}},
                                          {code: {"pre_close": 5.21}})
        self.assertEqual(self.market.get.call_args.args[1], {"ex_date": "20261203"})

    def test_invalid_official_notice_is_rejected(self):
        day, code = "2026-12-03", "601816.SH"
        invalid = (
            {"announcement_sha256": "0" * 64},
            {"announcement_date": day},
            {"record_date": day},
            {"pay_date": "2026-12-02"},
            {"ex_date": "2026-12-02"},
            {"ts_code": "601618.SH"},
            {"bonus": -1},
            {"ref_cash": .09},
        )
        with patch.object(collector.fs, "ROOT", self.root):
            for changes in invalid:
                with self.subTest(changes=changes):
                    self.evidence(day, code, **changes)
                    with self.assertRaisesRegex(collector.Invalid, "官方分红"):
                        collector.security_events(self.market, day, {code}, {code: {"close": 5.28}},
                                                  {code: {"pre_close": 5.20}})
            self.evidence(day, code).with_suffix(".pdf").unlink()
            with self.assertRaisesRegex(collector.Invalid, "官方分红"):
                collector.security_events(self.market, day, {code}, {code: {"close": 5.28}},
                                          {code: {"pre_close": 5.20}})

    def test_existing_differentiated_dividend_preserves_upstream_event(self):
        day, code = "2026-11-26", "601618.SH"
        self.evidence(day, code, record_date="2026-11-25", holder_cash=.056, ref_cash=.055)
        self.market.get.return_value = [dict(ts_code=code, div_proc="实施", imp_ann_date="20261120",
                                            record_date="20261125", ex_date="20261126", pay_date="20261126",
                                            div_listdate=None, cash_div_tax=".056", stk_bo_rate=0, stk_co_rate=0)]
        with patch.object(collector.fs, "ROOT", self.root):
            result = collector.security_events(self.market, day, {code}, {code: {"close": 5.285}},
                                               {code: {"pre_close": 5.23}})
        self.assertEqual(len(result), 1)
        self.assertEqual((result[0]["holder_cash"], result[0]["ref_cash"]), (.056, .055))
        self.assertNotIn("source", result[0])
        self.assertEqual(date.fromisoformat(result[0]["announced"]), date(2026, 11, 20))
