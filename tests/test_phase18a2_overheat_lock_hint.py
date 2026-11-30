"""Run position hint tests without external sockets or SQLite access."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from backend.app.services import workbench_service
from backend.app.services.overheat_lock_service import overheat_metrics, position_overheat_hint
from scripts.run_phase5a_multi_shadow import forbid_http

CODE = "601398.SH"


def market(closes, factors=None, *, etf=False):
    days = [(date(2026, 10, 1) + timedelta(days=i)).isoformat() for i in range(len(closes))]
    columns = {CODE: 0}
    panel = dict(close=np.asarray(closes, dtype=float)[:, None],
                 adj_factor=np.asarray(factors if factors is not None else np.ones(len(closes)))[:, None])
    return SimpleNamespace(dates=days, fund_dates=days, as_of=days[-1], cols={} if etf else columns,
                           fund_cols=columns if etf else {},
                           series=lambda code: (panel, np.ones(len(closes), dtype=bool), columns[code]))


class OverheatLockTests(TestCase):
    def setUp(self):
        super().setUp()
        self.net = self.enterContext(forbid_http())
        self.enterContext(patch("sqlite3.connect", side_effect=AssertionError("Overheat cannot access SQLite")))
        self.addCleanup(lambda: self.assertEqual(self.net["attempts"], 0))

    def test_signed_price_cutoff_ignores_later_price_and_adjustment_factor(self):
        current = market([100] * 19 + [110, 3, 500])
        edited = market([100] * 19 + [110, 200, 1], [1] * 20 + [30, 80])
        signed_day = current.dates[19]
        original = position_overheat_hint(current, CODE, signed_day)
        self.assertEqual(original, position_overheat_hint(edited, CODE, signed_day))
        self.assertEqual(original.as_of.isoformat(), signed_day)
        self.assertEqual(original.level, "overheated")
        self.assertAlmostEqual(original.bias_20d_pct, 100 * (110 / 100.5 - 1))
        self.assertAlmostEqual(original.ret_10d_pct, 10)
        self.assertEqual(original.rsi_14, 100)
        self.assertEqual(original.ma10_trailing_price, 101)

    def test_normal_warming_and_missing_history(self):
        flat = market([100] * 20, etf=True)
        self.assertEqual(position_overheat_hint(flat, CODE, flat.as_of).level, "normal")
        self.assertEqual(overheat_metrics([100] * 20)["rsi_14"], 50)
        slow = market(range(1000, 1020))
        self.assertEqual(position_overheat_hint(slow, CODE, slow.as_of).level, "warming")
        thin = market([100] * 19)
        self.assertEqual(position_overheat_hint(thin, CODE, thin.as_of).level, "unavailable")
        self.assertIsNone(position_overheat_hint(flat, CODE, None).bias_20d_pct)

    def test_calibrated_levels_and_trend_boundary(self):
        view = market([100] * 20)
        for bias, rsi, level in ((8.48, 71.23, "overheated"), (6.65, 65.05, "normal"),
                                 (8., 70., "overheated"), (8., 69.99, "warming"),
                                 (7.99, 70., "warming")):
            with self.subTest(bias=bias, rsi=rsi), patch(
                "backend.app.services.overheat_lock_service.overheat_metrics",
                return_value=dict(bias_20d_pct=bias, rsi_14=rsi),
            ):
                hint = position_overheat_hint(view, CODE, view.as_of)
                self.assertEqual(hint.level, level)
                self.assertEqual(hint.rsi_threshold, 70.)
                self.assertIn("震荡市", hint.boundary_note)
                self.assertIn("分批锁利", hint.boundary_note)
                self.assertIn("强趋势", hint.boundary_note)
                self.assertIn("MA10", hint.boundary_note)
                self.assertIn("右侧保护", hint.boundary_note)

    def test_position_analysis_keeps_existing_verdict_and_future_has_no_hint(self):
        future = "IF2612.CFFEX"
        key = (future, "SHORT")
        account = SimpleNamespace(rows=[dict(symbol=future, direction="SHORT", name="沪深300", asset_class="cn_future",
                                             market_value_rmb=100., action_advice="WATCH", action_label="继续观察")],
                                  futures_dimensions={key: []}, futures_snapshot={"day": "2026-11-24"}, as_of=None)
        with (patch.object(workbench_service, "build_portfolio", return_value=account),
              patch.object(workbench_service, "kpis", return_value={"total_equity_rmb": 1000})):
            detail = workbench_service.position_analysis(object(), future, "SHORT")
        self.assertIsNone(detail["overheat_lock_hint"])
        self.assertEqual(detail["verdict_headline"], "沪深300 · 继续观察")

    def test_position_analysis_attaches_signed_hint_without_changing_action(self):
        view = market([100] * 19 + [110])
        factors = SimpleNamespace(view=view, pool=set(), dimensions=lambda code: [{"key": "trend", "score": 62}])
        position = dict(symbol=CODE, direction="LONG", name="工商银行", asset_class="cn_equity",
                        market_value_rmb=1100., price_as_of=view.as_of, model_status="IN_MODEL_HOLDING",
                        action_advice="HOLD", action_label="继续持有")
        account = SimpleNamespace(rows=[position], factors=factors, as_of=view.as_of)
        with (patch.object(workbench_service, "build_portfolio", return_value=account),
              patch.object(workbench_service, "kpis", return_value={"total_equity_rmb": 10_000})):
            detail = workbench_service.position_analysis(object(), CODE, "LONG")
        self.assertEqual(detail["overheat_lock_hint"].level, "overheated")
        self.assertEqual(detail["position"]["action_advice"], "HOLD")
        self.assertEqual(detail["verdict_headline"], "工商银行 · 继续持有")
