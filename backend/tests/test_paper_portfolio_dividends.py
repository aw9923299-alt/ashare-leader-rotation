import csv
from dataclasses import replace
from decimal import Decimal

import pytest

from backend.app.config import ROOT, Settings
from backend.app.services import paper_portfolio_service as paper
from backend.app.services.market_service import record_event
from backend.app.services.paper_market import Bar, Market


@pytest.mark.parametrize(
    ("before", "ex_day", "buy_recorded", "cash_cents", "tax_cents", "nav_cents", "bonus_shares"),
    [
        pytest.param("2017-07-10", "2017-07-11", False, 6910, 0, 294410, 0, id="opening-position-snapshot"),
        pytest.param("2017-07-10", "2017-07-11", True, 5528, 1382, 293028, 0, id="short-holding-fifo-tax"),
        pytest.param("2015-06-09", "2015-06-10", False, 610, 0, 985010, 100, id="cash-and-stock-distribution"),
    ],
)
def test_sync_archived_cash_dividend(tmp_path, before, ex_day, buy_recorded, cash_cents, tax_cents, nav_cents, bonus_shares):
    code = "002714"
    archive = ROOT / "data" / "verified"
    with (archive / "legacy_002714.csv").open(encoding="utf-8-sig", newline="") as stream:
        bars = {(row["date"], code): Bar(int(Decimal(row["open"]) * 100),
                                       int(Decimal(row["close"]) * 100), None, None)
                for row in csv.DictReader(stream) if row["date"] in (before, ex_day)}
    with (archive / "actions.csv").open(encoding="utf-8-sig", newline="") as stream:
        events = [record_event(row["ex_date"], row) for row in csv.DictReader(stream)
                  if row["code"] == code and row["ex_date"] == ex_day]
    assert len(events) == 1
    market = Market([before, ex_day], {}, bars, {}, events={code: events})
    settings = replace(Settings.from_env(), shadow_dir=tmp_path, database=tmp_path / "shadow.sqlite3")
    price = bars[before, code].close
    initial_cents = price * 100

    with paper.connection(settings, write=True) as db:
        db.execute("""INSERT INTO paper_portfolios
                      (id,name,model_key,initial_cash_cents,cash_cents,start_day,created_at,updated_at)
                      VALUES ('archive','归档回归','C3',?,0,?,?,?)""", (initial_cents, before, before, before))
        account = paper.account_row(db, "archive")
        held = {code: dict(code=code, name="牧原股份", asset_class="stock", shares=100, avg_cost_cents=price)}
        paper.save_position(db, account["id"], code, held, before)
        if buy_recorded:
            paper.save_fill(db, account["id"], before, before, dict(
                code=code, name="牧原股份", asset_class="stock", side="BUY", shares=100, price_ticks=price,
                reference_price_ticks=price, gross_cents=initial_cents, commission_cents=0, stamp_cents=0,
                transfer_fee_cents=0, slippage_cents=0, standard_slippage_cents=0), "initial_build")
        assert paper.sync_days(db, account, market, settings=settings, automatic=False,
                               start=before, end=ex_day) == (0, 1, False)
        initial, = paper.curve_rows(db, account["id"])
        assert (initial["day"], initial["cash_cents"], initial["nav_cents"]) == (before, 0, initial_cents)

        # A second sync of the same date must not credit the dividend twice.
        for _ in range(2):
            assert paper.sync_days(db, account, market, settings=settings, automatic=False,
                                   start=ex_day) == (0, 1, False)
        assert paper.account_row(db, account["id"])["cash_cents"] == cash_cents
        current = paper.curve_rows(db, account["id"])[-1]
        assert (current["day"], current["cash_cents"], current["holdings_value_cents"], current["nav_cents"]) == (
            ex_day, cash_cents, nav_cents - cash_cents, nav_cents)
        assert paper.positions(db, account["id"])[code]["shares"] == 100 + bonus_shares
        expected_actions = [(ex_day, "dividend", cash_cents, tax_cents, 0)]
        if bonus_shares:
            expected_actions.append((ex_day, "bonus", 0, 0, bonus_shares))
        assert [(a["day"], a["action_type"], a["cash_delta_cents"], a["tax_cents"], a["shares_delta"])
                for a in paper.action_rows(db, account["id"])] == expected_actions
        assert len(paper.fill_rows(db, account["id"])) == int(buy_recorded)
