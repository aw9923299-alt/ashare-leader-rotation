from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from fastapi import HTTPException

from backend.app.config import Settings
from backend.app.phase26_schemas import PaperCreate, PaperRebalanceRequest
from backend.app.services import paper_portfolio_service as paper
from backend.app.services.paper_market import Bar, Market, Model, Signal, Target


CODE = "600001.SH"
DAYS = ("2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26")
EXECUTED_CENTS = 100_100  # 100 shares at the simulated buy price of RMB 10.01


@pytest.fixture
def settings(tmp_path):
    return replace(Settings.from_env(), shadow_dir=tmp_path, database=tmp_path / "shadow.sqlite3",
                   paper_rebalance_min_trade_rmb=0, paper_rebalance_min_drift_pct=0)


@pytest.fixture
def market(monkeypatch):
    target = Target(CODE, "测试股", "stock", .95)
    model = Model("E4M", [Signal(DAYS[0], (target,))], dict.fromkeys(DAYS, 100.0))
    market = Market(list(DAYS[:3]), {"E4M": model}, {
        (day, CODE): Bar(1000, 1000, 1100, 900) for day in DAYS
    }, dict.fromkeys(DAYS, 100.0), membership={(day, CODE): True for day in DAYS})
    monkeypatch.setattr(paper, "load_market", lambda settings: market)
    monkeypatch.setattr(market, "adv_cap", lambda day, code: EXECUTED_CENTS)
    return market


def create_account(settings):
    payload = PaperCreate(name="成交额回归", model_key="E4M", initial_cash_cents=1_000_000)
    return paper.create(settings, payload)["portfolio"]["id"]


def rebalance(settings, uid, *, execute):
    return paper.rebalance(settings, uid, PaperRebalanceRequest(), execute=execute)


def assert_single_fill(plan, side="BUY", gross=EXECUTED_CENTS):
    assert [(leg["code"], leg["side"], leg["shares"], leg["gross_cents"])
            for leg in plan["diff_legs"]] == [(CODE, side, 100, gross)]


def assert_remaining(blockers, cents):
    assert [(row["code"], row["reason"]) for row in blockers] == [(CODE, "liquidity_cap")]
    assert f"当日剩余额度 {cents} 分" in blockers[0]["detail"]


def account_state(settings, uid):
    with paper.connection(settings) as db:
        return (paper.account_row(db, uid), paper.positions(db, uid), paper.fill_rows(db, uid),
                paper.curve_rows(db, uid), paper.action_rows(db, uid))


def assert_rejected_without_fill(settings, uid, remaining):
    before = account_state(settings, uid)
    with pytest.raises(HTTPException) as exc:
        rebalance(settings, uid, execute=True)
    assert exc.value.status_code == 409
    assert_remaining(exc.value.detail["blockers"], remaining)
    assert account_state(settings, uid) == before


@pytest.mark.parametrize("remaining", [0, 50_000], ids=["exhausted", "less-than-one-lot"])
def test_retry_cannot_spend_daily_allowance_twice(settings, market, monkeypatch, remaining):
    monkeypatch.setattr(market, "adv_cap", lambda day, code: EXECUTED_CENTS + remaining)
    uid = create_account(settings)
    assert_single_fill(rebalance(settings, uid, execute=True))
    preview = rebalance(settings, uid, execute=False)
    assert preview["diff_legs"] == []
    assert_remaining(preview["blockers"], remaining)
    assert_rejected_without_fill(settings, uid, remaining)


def test_allowance_follows_trading_day_and_account_across_signals(settings, market):
    first = create_account(settings)
    second = create_account(settings)
    first_plan = rebalance(settings, first, execute=True)
    assert first_plan["signal_day"] == DAYS[0] and first_plan["trade_day"] == DAYS[2]
    assert_single_fill(first_plan)

    # The delayed first signal and a newer signal are both executable on DAYS[2].
    market.models["E4M"].signals.append(Signal(DAYS[1], (Target(CODE, "测试股", "stock", .85),)))
    preview = rebalance(settings, first, execute=False)
    assert preview["signal_day"] == DAYS[1] and preview["trade_day"] == DAYS[2]
    assert preview["diff_legs"] == []
    assert_remaining(preview["blockers"], 0)
    assert_rejected_without_fill(settings, first, 0)
    assert_single_fill(rebalance(settings, second, execute=True))

    market.days.append(DAYS[3])
    next_plan = rebalance(settings, first, execute=True)
    assert next_plan["signal_day"] == DAYS[1] and next_plan["trade_day"] == DAYS[3]
    assert_single_fill(next_plan)
    with paper.connection(settings) as db:
        assert [(f["trade_day"], f["gross_cents"]) for f in paper.fill_rows(db, first)] == [
            (DAYS[2], EXECUTED_CENTS), (DAYS[3], EXECUTED_CENTS)]
        assert [(f["trade_day"], f["gross_cents"]) for f in paper.fill_rows(db, second)] == [
            (DAYS[2], EXECUTED_CENTS)]


def test_two_write_connections_share_one_daily_allowance(settings, market):
    uid = create_account(settings)
    ready = Barrier(2, timeout=10)

    def execute():
        ready.wait()
        try:
            return rebalance(settings, uid, execute=True)
        except HTTPException as exc:
            assert exc.status_code == 409
            assert_remaining(exc.detail["blockers"], 0)
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(execute) for _ in range(2)]
        outcomes = [future.result(timeout=15) for future in futures]
    assert outcomes.count(None) == 1
    assert_single_fill(next(plan for plan in outcomes if plan is not None))
    with paper.connection(settings) as db:
        fills = paper.fill_rows(db, uid)
        assert [(f["shares"], f["gross_cents"]) for f in fills] == [(100, EXECUTED_CENTS)]
        assert paper.positions(db, uid)[CODE]["shares"] == 100
        assert paper.account_row(db, uid)["cash_cents"] == 1_000_000 - EXECUTED_CENTS - paper.fee_total(fills[0])


def test_sale_consumes_capacity_for_later_buy_on_same_day(settings, market):
    market.days[:] = DAYS[:2]
    uid = create_account(settings)
    assert_single_fill(rebalance(settings, uid, execute=True))

    market.days.extend(DAYS[2:])
    model = market.models["E4M"]
    model.signals.append(Signal(DAYS[1], ()))
    assert_single_fill(rebalance(settings, uid, execute=True), "SELL", 99_900)
    model.signals.append(Signal(DAYS[2], (Target(CODE, "测试股", "stock", .95),)))
    assert_rejected_without_fill(settings, uid, 200)


def test_odd_lot_exit_waits_when_remaining_capacity_is_below_one_lot(settings, market, monkeypatch):
    market.days[:] = DAYS[:2]
    uid = create_account(settings)
    assert_single_fill(rebalance(settings, uid, execute=True))
    market.events[CODE] = [{"day": DAYS[2], "kind": "ex", "shares_per_share": .5}]
    market.days.append(DAYS[2])
    market.models["E4M"].signals.append(Signal(DAYS[1], ()))
    assert_single_fill(rebalance(settings, uid, execute=True), "SELL", 99_900)
    with paper.connection(settings) as db:
        assert paper.positions(db, uid)[CODE]["shares"] == 50

    market.days.append(DAYS[3])
    # 50 shares cost 49,950 cents, but the 50,000-cent allowance cannot cover a lot.
    monkeypatch.setattr(market, "adv_cap", lambda day, code: 50_000)
    preview = rebalance(settings, uid, execute=False)
    assert preview["diff_legs"] == []
    assert_remaining(preview["blockers"], 50_000)
    assert_rejected_without_fill(settings, uid, 50_000)
