from dataclasses import replace

import pytest

from backend.app.config import Settings
from backend.app.phase26_schemas import PaperAnalytics, PaperCompare, PaperCreate
from backend.app.services import paper_portfolio_service as paper
from backend.app.services.paper_market import Bar, Market, Model, Signal


DAYS = ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"]
CODE = "600001.SH"


@pytest.fixture
def account(tmp_path, monkeypatch):
    settings = replace(Settings.from_env(), shadow_dir=tmp_path, database=tmp_path / "shadow.sqlite3")
    market = Market(DAYS[:1], {"E4M": Model("E4M", [Signal(DAYS[0], ())], dict.fromkeys(DAYS, 100.))},
                    {}, dict.fromkeys(DAYS, 100.))
    monkeypatch.setattr(paper, "load_market", lambda _: market)
    uid = paper.create(settings, PaperCreate(name="估值回归", model_key="E4M", initial_cash_cents=200_000))["portfolio"]["id"]
    return settings, market, uid


def snapshot(settings, uid):
    return PaperAnalytics.model_validate(paper.analytics(settings, uid))


def opening_position(settings, uid):
    # Imported opening holding with no FIFO fill history. Cost is known, value is not.
    with paper.connection(settings, write=True) as db:
        db.execute("UPDATE paper_portfolios SET cash_cents=100000 WHERE id=?", (uid,))
        db.execute("INSERT INTO paper_positions VALUES(?,?,?,?,?,?,?)",
                   (uid, CODE, "样本", "stock", 100, 1000, DAYS[1]))


def test_cash_requires_no_quotes(account):
    settings, market, uid = account
    market.days.append(DAYS[1])
    paper.sync(settings)
    result = snapshot(settings, uid)
    assert [(p.valuation_status, p.nav_cents, p.holdings_value_cents) for p in result.curve] == [
        ("cash", 200_000, 0), ("cash", 200_000, 0)]
    assert result.metrics.total_return_pct == result.metrics.max_drawdown_pct == 0


def test_unknown_and_next_day_return_repaired_after_historical_quote(account):
    settings, market, uid = account
    opening_position(settings, uid)
    market.days.extend(DAYS[1:3])
    market.bars[DAYS[2], CODE] = Bar(1100, 1100, None, None)
    paper.sync(settings)
    result = snapshot(settings, uid)
    gap, next_day = result.curve[1:]
    assert (gap.holdings_value_cents, gap.nav_cents, gap.daily_return, gap.valuation_status) == (None, None, None, "unpriceable")
    assert CODE in gap.valuation_reason
    assert next_day.nav_cents == 210_000 and next_day.daily_return is None
    assert result.metrics.total_return_pct is result.metrics.max_drawdown_pct is result.monthly[0].return_pct is None
    assert DAYS[1] in result.metrics.valuation_reason
    assert result.tracking.cumulative_gap_bp is None
    compared = PaperCompare.model_validate(paper.compare(settings, [uid], "inception")).items[0]
    assert compared.curve[1].nav_norm is compared.curve[2].drawdown_pct is compared.official_gap_bp is None

    market.bars[DAYS[1], CODE] = Bar(1000, 1000, None, None)
    assert paper.sync(settings)["nav_days_written"] == 2
    repaired = snapshot(settings, uid)
    assert [p.nav_cents for p in repaired.curve] == [200_000, 200_000, 210_000]
    assert [p.daily_return for p in repaired.curve] == pytest.approx([0., 0., .05])
    assert repaired.metrics.total_return_pct == pytest.approx(5.)
    assert repaired.metrics.max_drawdown_pct == 0
    assert paper.sync(settings)["nav_days_written"] == 0


def test_unpriced_position_and_stale_price_are_distinct(account):
    settings, market, uid = account
    opening_position(settings, uid)
    market.days.append(DAYS[1])
    paper.sync(settings)
    unknown = snapshot(settings, uid)
    position, = unknown.positions
    assert (position.market_value_cents, position.weight_pct, position.unrealized_pnl_cents) == (None, None, None)
    assert unknown.portfolio.valuation_status == position.valuation_status == "unpriceable"
    assert unknown.portfolio.nav_cents is None and unknown.assets["现金"] is None
    market.bars[DAYS[1], CODE] = Bar(1000, 1000, None, None)
    market.days.append(DAYS[2])
    paper.sync(settings)
    stale = snapshot(settings, uid)
    assert stale.portfolio.valuation_status == stale.metrics.valuation_status == "stale"
    assert stale.positions[0].mark_day.isoformat() == DAYS[1]
    assert stale.curve[-1].holdings_value_cents == 100_000 and stale.curve[-1].is_provisional
    assert stale.metrics.total_return_pct == stale.metrics.max_drawdown_pct == 0


def test_old_provisional_subtotal_is_hidden_before_migration_and_repriced(account):
    import sqlite3
    from contextlib import closing

    settings, market, uid = account
    opening_position(settings, uid)
    market.days.append(DAYS[1])
    paper.sync(settings)
    # v1 stored cash + zero for a position with no available close.
    path = paper.paper_path(settings)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE paper_nav_daily SET nav_cents=cash_cents, holdings_value_cents=0, daily_return=-0.5 "
                   "WHERE day=?", (DAYS[1],))
        db.execute("ALTER TABLE paper_nav_daily DROP COLUMN valuation_status")
        db.execute("ALTER TABLE paper_nav_daily DROP COLUMN valuation_reason")
        db.execute("PRAGMA user_version=1")
    before = snapshot(settings, uid)
    assert before.metrics.max_drawdown_pct is None and before.curve[-1].nav_cents is None
    with paper.connection(settings) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("SELECT nav_cents FROM paper_nav_daily WHERE day=?", (DAYS[1],)).fetchone()[0] == 100_000
    market.bars[DAYS[1], CODE] = Bar(1000, 1000, None, None)
    paper.sync(settings)
    after = snapshot(settings, uid)
    assert after.metrics.max_drawdown_pct == 0 and after.curve[-1].nav_cents == 200_000
    with paper.connection(settings) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == paper.SCHEMA_VERSION


def test_imported_holdings_before_first_nav_are_not_reported_as_cash(account):
    settings, market, uid = account
    opening_position(settings, uid)
    market.days.append(DAYS[1])
    with paper.connection(settings, write=True) as db:
        db.execute("DELETE FROM paper_nav_daily WHERE portfolio_id=?", (uid,))
    result = snapshot(settings, uid)
    assert result.portfolio.nav_cents is result.metrics.total_return_pct is result.metrics.max_drawdown_pct is None
    assert result.portfolio.valuation_status == "unpriceable" and CODE in result.metrics.valuation_reason
