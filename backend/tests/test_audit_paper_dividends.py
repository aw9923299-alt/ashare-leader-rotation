from dataclasses import replace
import sqlite3
from types import SimpleNamespace

import pytest

from backend.app.config import Settings
from backend.app.db import read_snapshot
from backend.app.services import paper_portfolio_service as paper
from scripts.audit_paper_dividends import archive_events, audit


def test_audit_finds_missing_same_day_sale_entitlement_from_snapshot(tmp_path):
    before, ex_day = '2015-06-09', '2015-06-10'
    settings = replace(Settings.from_env(), shadow_dir=tmp_path, database=tmp_path / 'shadow.sqlite3')
    view = SimpleNamespace(dates=[before, ex_day], fund_dates=[], cols={}, fund_cols={}, events={})
    with paper.connection(settings, write=True) as db:
        for uid in ('credited', 'missing'):
            db.execute('''INSERT INTO paper_portfolios
                          (id,name,model_key,initial_cash_cents,cash_cents,start_day,last_synced_day,created_at,updated_at)
                          VALUES (?,?, 'C3',100000,100000,?,?,?,?)''', (uid, uid, before, ex_day, before, ex_day))
            db.executemany('''INSERT INTO paper_nav_daily
                              (portfolio_id,day,nav_cents,cash_cents,holdings_value_cents,daily_return,turnover_cents,holding_count)
                              VALUES (?,?,100000,100000,0,0,0,0)''', [(uid, before), (uid, ex_day)])
            paper.save_fill(db, uid, ex_day, before, dict(
                code='002714.SZ', name='牧原股份', asset_class='stock', side='SELL', shares=100,
                price_ticks=1000, gross_cents=100000, commission_cents=0, stamp_cents=0, transfer_fee_cents=0,
                slippage_cents=0, reference_price_ticks=1000, standard_slippage_cents=0), 'manual_override')
        db.executemany('''INSERT INTO paper_corporate_actions
                          (portfolio_id,day,code,event_key,action_type,shares_delta,cash_delta_cents,tax_cents,created_at)
                          VALUES ('credited',?,'002714.SZ',?,?,?,?,0,?)''', [
            (ex_day, 'cash', 'dividend', 0, 610, before), (ex_day, 'shares', 'bonus', 100, 0, before)])
        # The credited account sold both its overnight shares and the new shares.
        db.execute("UPDATE paper_fills SET shares=200 WHERE portfolio_id='credited'")

    path = paper.paper_path(settings)
    before_bytes = path.read_bytes()
    with read_snapshot(path) as db:
        gaps, coverage, days = audit(db, view, archive_events(view))
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('DELETE FROM paper_portfolios')
    assert gaps == [('missing', 'missing', '002714.SZ', ex_day, 610, 610, 100)]
    assert coverage['distribution_days'] == 2
    assert days == [before, ex_day]
    assert path.read_bytes() == before_bytes
