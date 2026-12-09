"""Reconcile execution-session membership across paper fills, the unified book and labels."""

from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException

from backend.app.config import Settings as APISettings
from backend.app.phase26_schemas import PaperCreate, PaperRebalanceRequest
from backend.app.services import paper_portfolio_service as paper
from backend.app.services.paper_analytics import fractional_orders
from backend.app.services.paper_market import Bar, Market, Model, Signal, Target
from backend.app.services.phase19_offline import forbid_http
from research.v2 import phase25_native_factors as native
from research.v2.eligibility import CONSTITUENT_STOCK_MODELS
from research.v2.frictions import SLIP_TICK
from research.v2.phase25_arena import tail_preserving_horizon_returns
from research.v2.unified_book import Account, ETF, STOCK, Settings, targets


DAYS = ("2026-11-23", "2026-11-24", "2026-11-25")
STOCK_CODE = "600001.SH"
FUND_CODE = "510300.SH"
CASH = 1_020_000  # Half covers 500 shares at RMB 10 including costs in both books.


@pytest.fixture(autouse=True)
def offline():
    with forbid_http() as audit:
        yield
        assert audit["market_http_requests"] == 0


@pytest.fixture
def api(tmp_path):
    return replace(APISettings.from_env(), shadow_dir=tmp_path, database=tmp_path / "shadow.sqlite3",
                   paper_rebalance_min_trade_rmb=0, paper_rebalance_min_drift_pct=0)


def markets(members, *, etf=False, required=None):
    code = FUND_CODE if etf else STOCK_CODE
    asset = "etf" if etf else "stock"
    panel = np.array(members).reshape(-1, 1)
    tradable = np.ones(panel.shape, dtype=bool)
    ticks = (np.full(panel.shape, 1000), np.full(panel.shape, 10000))
    tape = SimpleNamespace(days=DAYS, codes=(STOCK_CODE,), member=panel, opened=tradable,
                           buyable=tradable, sellable=tradable, star=[False], panel={"open": ticks[STOCK] / 100},
                           marks=ticks[STOCK], terminal={}, events={}, transfer_credit={}, transfer_records={})
    market = SimpleNamespace(days=DAYS, ordinals=[date.fromisoformat(d).toordinal() for d in DAYS],
                             member=panel, open_ticks=ticks, upper=tuple(p * 11 // 10 for p in ticks),
                             lower=tuple(p * 9 // 10 for p in ticks), adv=tuple(np.full_like(p, CASH) for p in ticks),
                             buyable=(tradable, tradable), sellable=(tradable, tradable))
    opening = 10000 if etf else 1000
    bar = Bar(opening, opening, opening * 11 // 10, opening * 9 // 10)
    signal = Signal(DAYS[0], (Target(code, "资格样例", asset, .5),))
    official = dict.fromkeys(DAYS, 100.)
    model = Model("E4M", [signal], official, constituent_required=required)
    simulated = Market(list(DAYS[:2]), {"E4M": model}, {(d, code): bar for d in DAYS}, official,
                       membership={(d, code): m for d, m in zip(DAYS, members, strict=True) if m is not None})
    return tape, market, simulated


def open_paper(api, monkeypatch, simulated):
    monkeypatch.setattr(paper, "load_market", lambda _: simulated)
    return paper.create(api, PaperCreate(name="执行日成分资格", model_key="E4M",
                                        initial_cash_cents=CASH))["portfolio"]["id"]


def trade_book(book, market, session, pending, sleeve=STOCK, *, sell=False):
    chosen = [(), ()]
    if not sell:
        chosen[sleeve] = (0,)
    return targets(book, market, session, pending, chosen, (CASH // 2, CASH // 2), (1, 1), None)


def check_fills(api, uid, book, code, expected):
    research = [(f["day"], "SELL" if f["sell"] else "BUY", f["shares"], f["price"], f["gross_cents"])
                for f in book.fills]
    with paper.connection(api) as db:
        fills = paper.fill_rows(db, uid)
        assert all(f["code"] == code for f in fills)
        actual = [(f["trade_day"], f["side"], f["shares"], f["price_ticks"], f["gross_cents"]) for f in fills]
        assert actual == research == expected
        assert paper.account_row(db, uid)["cash_cents"] == book.cash
        sleeve = ETF if code == FUND_CODE else STOCK
        position = book.positions[sleeve].get(0)
        assert paper.positions(db, uid).get(code, {}).get("shares", 0) == (position.shares if position else 0)


@pytest.mark.parametrize(("member", "reason", "retry"), [
    (False, "not_constituent", False), (None, "membership_unknown", True),
])
def test_ineligible_next_open_records_reason_and_only_unknown_retries(api, monkeypatch, member, reason, retry):
    tape, market, simulated = markets([True, member, True])
    uid = open_paper(api, monkeypatch, simulated)
    book = Account(CASH, Settings("E4M", slip=SLIP_TICK, real=True), detail=True)
    pending = ({0}, set())
    assert trade_book(book, market, 1, pending) == {0: reason}
    assert book.stats[reason] == 1 and bool(pending[STOCK]) == retry

    monkeypatch.setattr(native, "HORIZONS", (1,))
    labels, audit = native.tail_audit(tape, {0: (np.array([0]), {})}, {0}, end=len(DAYS))
    label = labels[0, 1]
    assert label.reason.tolist() == ["not_entered"] and label.entry_blocker.tolist() == [reason]
    assert np.isnan(label.returns[0]) and label.available_session[0] == label.exit_session[0] == -1
    assert audit["1"]["entry_blockers"] == {reason: 1} and audit["1"]["tail_preserving"]["count"] == 0

    request = PaperRebalanceRequest()
    preview = paper.rebalance(api, uid, request, execute=False)
    assert [(b["code"], b["side"], b["reason"]) for b in preview["blockers"]] == [(STOCK_CODE, "BUY", reason)]
    assert preview["diff_legs"] == [] and preview["estimated_cash_after_cents"] == CASH
    assert preview["total_fee_cents"] == preview["total_slippage_cents"] == 0
    with pytest.raises(HTTPException) as conflict:
        paper.rebalance(api, uid, request, execute=True)
    assert conflict.value.status_code == 409 and conflict.value.detail["blockers"] == preview["blockers"]
    with paper.connection(api) as db:
        assert paper.rebalance_row(db, uid, DAYS[0])["status"] == ("pending_retry" if retry else "completed")
    check_fills(api, uid, book, STOCK_CODE, [])
    fractional_retries = set()
    assert fractional_orders(simulated, DAYS[1], simulated.model("E4M").latest, {}, CASH, DAYS[0],
                             constituent_required=True, membership_retries=fractional_retries) == (CASH, {})
    assert fractional_retries == ({STOCK_CODE} if retry else set())

    simulated.days.append(DAYS[2])
    trade_book(book, market, 2, pending)
    if retry:
        paper.rebalance(api, uid, request, execute=True)
        check_fills(api, uid, book, STOCK_CODE, [(DAYS[2], "BUY", 500, 1001, 500_500)])
    else:
        with pytest.raises(HTTPException) as completed:
            paper.rebalance(api, uid, request, execute=True)
        assert completed.value.status_code == 409
        check_fills(api, uid, book, STOCK_CODE, [])


def test_eligible_buy_and_sale_after_leaving_match_in_both_ledgers_and_label(api, monkeypatch):
    tape, market, simulated = markets([True, True, False])
    uid = open_paper(api, monkeypatch, simulated)
    book = Account(CASH, Settings("E4M", slip=SLIP_TICK, real=True), detail=True)
    label = tail_preserving_horizon_returns(tape, 1, horizon=1)
    assert label.reason.tolist() == ["scheduled_open"] and label.entry_blocker.tolist() == [None]
    assert label.exit_session[0] == label.available_session[0] == 2 and label.returns[0] == 0.
    assert trade_book(book, market, 1, ({0}, set())) == {}
    paper.rebalance(api, uid, PaperRebalanceRequest(), execute=True)
    bought = (DAYS[1], "BUY", 500, 1001, 500_500)
    check_fills(api, uid, book, STOCK_CODE, [bought])

    simulated.days.append(DAYS[2])
    simulated.model("E4M").signals.append(Signal(DAYS[1], ()))
    assert trade_book(book, market, 2, ({0}, set()), sell=True) == {}
    paper.rebalance(api, uid, PaperRebalanceRequest(), execute=True)
    check_fills(api, uid, book, STOCK_CODE, [bought, (DAYS[2], "SELL", 500, 999, 499_500)])


@pytest.mark.parametrize("etf", [False, True], ids=["unrestricted-stock", "registered-model-etf"])
def test_membership_outside_stock_mandate_does_not_block_execution(api, monkeypatch, etf):
    tape, market, simulated = markets([False, None, False], etf=etf, required=etf)
    uid = open_paper(api, monkeypatch, simulated)
    strategy = Settings("E4M", slip=SLIP_TICK, real=True, constituent_required=etf)
    book = Account(CASH, strategy, detail=True)
    sleeve, code = (ETF, FUND_CODE) if etf else (STOCK, STOCK_CODE)
    pending = (set(), {0}) if etf else ({0}, set())
    assert trade_book(book, market, 1, pending, sleeve) == {}
    paper.rebalance(api, uid, PaperRebalanceRequest(), execute=True)
    price, gross = (10002, 500_100) if etf else (1001, 500_500)
    check_fills(api, uid, book, code, [(DAYS[1], "BUY", 500, price, gross)])
    _, fractional = fractional_orders(simulated, DAYS[1], simulated.model("E4M").latest, {}, CASH, DAYS[0],
                                      constituent_required=etf)
    assert fractional[code][0] > 0
    if not etf:  # The native label is defined for the stock sleeve.
        label = tail_preserving_horizon_returns(tape, 1, horizon=1, constituent_required=False)
        assert label.reason.tolist() == ["scheduled_open"] and label.returns[0] == 0.


def test_unrestricted_cached_label_cannot_supply_constituent_training_sample(monkeypatch):
    tape, _, _ = markets([True, False, True])
    monkeypatch.setattr(native, "HORIZONS", (1,))
    monkeypatch.setattr(native, "HORIZON", 1)
    frames = {0: (np.array([0]), {"ValueDiv_v2": np.array([1.])})}
    args = tape, frames, {0}, len(DAYS)
    full_cache, _ = native.tail_audit(*args, constituent_required=False)
    samples = native.training_samples(*args, keys=("ValueDiv_v2",), labels=full_cache, constituent_required=False)
    assert samples[0][1].tolist() == [0.] and samples[0][2].tolist() == [2]
    with pytest.raises(ValueError, match="membership"):
        native.training_samples(*args, keys=("ValueDiv_v2",), labels=full_cache)
    restricted_cache, _ = native.tail_audit(*args)
    samples = native.training_samples(*args, keys=("ValueDiv_v2",), labels=restricted_cache)
    assert np.isnan(samples[0][1][0]) and samples[0][2].tolist() == [-1]


def test_default_paper_and_research_settings_follow_the_registered_model():
    assert "E4M" in CONSTITUENT_STOCK_MODELS
    assert Model("E4M", [], {}).constituent_required is True
    for key in (*CONSTITUENT_STOCK_MODELS, "MACRO_GNB_SHARPE_INVVOL", "ALL_STOCKS_TEST"):
        required = key in CONSTITUENT_STOCK_MODELS
        assert Model(key, [], {}).constituent_required is required
        assert Settings(key).stock_requires_membership is required
