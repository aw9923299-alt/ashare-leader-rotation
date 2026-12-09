"""Offline regression tests for the independent Micro-CTA research path."""

from collections import defaultdict
import csv
from dataclasses import replace
from datetime import date, timedelta
import gzip
import json
from math import sin, sqrt

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from backend.app.services.phase19_offline import forbid_http
from research.cn_futures.cta_backtest import Quote, Signal, WARMUP
from research.cn_futures.micro_cta import Contract, LIMIT_COUNTERS, MODELS, SCALED_TIER, TIERS, Target, replay, scaled_lots
from research.cn_futures.products import ALL_PRODUCT_SPECS, MICRO_BUCKETS, MICRO_PRESETS, VOL_SESSIONS
from research.lake.cn_futures import CONTRACT
from research.lake.phase21_storage import atomic_parquet
from research.lake.schemas import FUT_BARS, RECEIPTS_PHASE21, ROLL_PHASE21
from scripts import run_phase24_micro_cta_study as study
from scripts import sync_phase24_opening_limits as sync_limits

FIRST = date(2022, 1, 3)
END = date(2030, 12, 31)
K4, K3 = TIERS


@pytest.fixture(autouse=True)
def offline():
    with forbid_http() as audit:
        yield
    assert audit["market_http_requests"] == 0


def weekdays(first, last):
    return [d for i in range((last - first).days + 1)
            if (d := first + timedelta(days=i)).weekday() < 5]


def history(products, sessions=6):
    days = weekdays(FIRST, FIRST + timedelta(days=(WARMUP + sessions) * 2))[:WARMUP + sessions]
    contracts = {p: Contract(p, END) for p in products}
    panel = {d: {p: indicator(p, 1.8) for p in products} for d in days}
    routes = {d: {p: (contracts[p],) for p in products} for d in days}
    tape = {d: {p: Quote(2500., 2500., 10., END, 3500., 1500.) for p in products} for d in days}
    return days, panel, tape, routes, contracts


def indicator(code, strength):
    return Signal(code, 2500., 10., strength * .25 * sqrt(20 / VOL_SESSIONS),
                  strength * .25 * sqrt(60 / VOL_SESSIONS), .25, .25)


def play(h, buckets, tier=K4, *, weekly=None, model=MODELS[0], frequency="weekly"):
    days, panel, tape, routes, contracts = h
    if weekly is None:
        weekly = {days[WARMUP - 1]}
    return replay(days, panel, tape, weekly, start=days[0], model=model, tier=tier, capital=100_000,
                  buckets=buckets, routes=routes, contracts=contracts, following=dict(zip(days, days[1:])),
                  rebalance_freq=frequency)


def test_physical_lot_limit_and_costs():
    h = history(("RB", "MA"))
    day = h[0][WARMUP]
    h[2][day]["MA"] = replace(h[2][day]["MA"], open=10_000., settle=10_000., up_limit=11_000.)
    book = play(h, MICRO_BUCKETS["micro4"])
    fill, = book.fills
    assert (fill.day, fill.product, fill.lots, fill.price, fill.fee, fill.slippage) == (
        day, "RB", 1, 2502., 3.75, 20.)
    assert book.daily[-1]["equity"] == 99976.25


def test_rank_slots_sector_and_two_lot_leverage():
    products = ("RB", "FG", "MA", "TA", "M", "C")
    h = history(products)
    book = play(h, MICRO_BUCKETS["micro6"], K3)
    assert [(fill.product, fill.lots) for fill in book.fills] == [("C", 2), ("FG", 2), ("M", 2)]
    assert book.daily[-1]["active_slots"] == 3
    # A third same-sector product loses to the first two on the ticker tie.
    buckets = {"test": ("RB", "FG", "MA"), "energy": ("TA",), "agri": ("M", "C")}
    book = play(h, buckets)
    assert [f.product for f in book.fills] == ["C", "FG", "M", "MA"]
    # A 40k contract fits individually. The third 2-lot proposal must fall back
    # to one lot after fees push the equity below 100k.
    for quotes in h[2].values():
        for p in products:
            quotes[p] = replace(quotes[p], open=3990., settle=3990., up_limit=5000.)
    book = play(h, MICRO_BUCKETS["micro6"], K3)
    assert [(fill.product, fill.lots) for fill in book.fills] == [("C", 2), ("FG", 2), ("M", 1)]
    assert book.daily[-1]["leverage"] < 2.


def test_margin_blocks_second_lot_before_leverage_cap():
    h = history(("NI", "LC", "PS"))
    for quotes in h[2].values():
        for p in quotes:
            quotes[p] = replace(quotes[p], open=3900., settle=3900., up_limit=5000.)
    book = play(h, {"metal": ("NI", "LC"), "chem": ("PS",)}, K3)
    assert [(f.product, f.lots) for f in book.fills] == [("LC", 2), ("NI", 1)]
    assert book.daily[-1]["margin_ratio"] < .30 and book.daily[-1]["leverage"] < 1.5


def test_hysteresis_and_next_open_signal():
    h = history(("RB",), sessions=8)
    days, panel = h[:2]
    start = WARMUP - 1
    for offset, strength in enumerate((.44, .45, .30, .20, .19, -.44, -.45, .49)):
        current = days[start + offset]
        panel[current]["RB"] = indicator("RB", strength)
    book = play(h, MICRO_BUCKETS["micro4"], weekly=set(days[start:]))
    assert [(fill.day, fill.lots) for fill in book.fills] == [
        (days[start + 2], 1), (days[start + 5], -1), (days[start + 7], -1),
        (days[start + 8], 1), (days[start + 8], 1)]
    assert book.daily[start + 8]["positions"]["RB"] == ("RB", 1)


def test_rejections_use_only_official_limits_and_open():
    h = history(("RB",))
    day, locked, unavailable, clear = h[0][WARMUP:WARMUP + 4]
    original = h[2][day]["RB"]
    h[2][day]["RB"] = replace(original, up_limit=None, down_limit=None, high=2500., low=2500., close=2500.)
    h[2][locked]["RB"] = replace(original, up_limit=2500., high=2500., low=2000., close=2200.)
    h[2][unavailable]["RB"] = replace(original, open=None)
    book = play(h, MICRO_BUCKETS["micro4"])
    assert [getattr(book, key) for key in LIMIT_COUNTERS] == [1, 1, 1, 0]
    assert [row["day"] for row in book.rejected_orders] == [day, locked, unavailable]
    assert [fill.day for fill in book.fills] == [clear]


def band_history(frequency, side, open_price, sessions):
    h = history(("RB",), sessions=35)
    days, panel, tape, routes, contracts = h
    if frequency == "weekly":
        signal = WARMUP - 1
    elif frequency == "biweekly":
        signal = next(i for i in range(9, len(days), 10) if i >= WARMUP - 1)
    else:
        signal = next(i for i in range(WARMUP - 1, len(days) - 1) if days[i].month != days[i + 1].month)
    days = days[:signal + 1 + sessions]
    for day in days:
        panel[day]["RB"] = indicator("RB", side * 1.8)
        tape[day]["RB"] = replace(tape[day]["RB"], open=open_price, settle=open_price,
                                  down_limit=90., up_limit=110.)
    return days, panel, tape, routes, contracts


@pytest.mark.parametrize("preset", ["micro4", "micro6"])
@pytest.mark.parametrize("frequency", ["weekly", "biweekly", "monthly"])
@pytest.mark.parametrize(("side", "opening", "gate"), [
    (1, 109., "slippage_limit_orders"), (-1, 91., "slippage_limit_orders"),
    (1, 110., "official_lock_orders"), (-1, 90., "official_lock_orders"),
])
def test_open_rejects_two_tick_crossing_and_sealed_limits(preset, frequency, side, opening, gate):
    h = band_history(frequency, side, opening, sessions=1)
    day = h[0][-1]
    if gate == "official_lock_orders":
        h[2][day]["RB"] = replace(h[2][day]["RB"], low=opening, high=opening, close=opening)
    book = play(h, MICRO_BUCKETS[preset], frequency=frequency, model=MODELS[-1])
    assert not book.fills and not book.positions and book.equity == 100_000.
    assert book.blocked_orders == 1
    assert {key: getattr(book, key) for key in LIMIT_COUNTERS} == {key: int(key == gate) for key in LIMIT_COUNTERS}
    reject, = book.rejected_orders
    assert (reject["day"], reject["contract"], reject["lots"], reject["reason"], reject["gates"]) == (
        day, "RB", side, frequency, [gate])
    assert (reject["filled_lots"], reject["fee"], reject["slippage"]) == (0, 0., 0.)
    if gate == "slippage_limit_orders":
        assert reject["rejection_reason"] == "slippage_out_of_limit_band"


@pytest.mark.parametrize("preset", ["micro4", "micro6"])
@pytest.mark.parametrize("frequency", ["weekly", "biweekly", "monthly"])
@pytest.mark.parametrize(("side", "opening", "price", "fee"), [
    (1, 105., 107., .16), (-1, 95., 93., .14),
    (1, 108., 110., .16), (-1, 92., 90., .13),
])
def test_two_tick_fill_uses_legal_price_and_actual_cost(preset, frequency, side, opening, price, fee):
    h = band_history(frequency, side, opening, sessions=1)
    book = play(h, MICRO_BUCKETS[preset], frequency=frequency, model=MODELS[-1])
    fill, = book.fills
    assert (fill.day, fill.lots, fill.open, fill.price, fill.fee, fill.slippage) == (
        h[0][-1], side, opening, price, fee, 20.)
    assert book.daily[-1]["positions"] == {"RB": ("RB", side)}
    assert book.equity == pytest.approx(100_000. - fee - 20., abs=1e-8)
    assert not book.rejected_orders and book.blocked_orders == 0


@pytest.mark.parametrize("frequency", ["weekly", "biweekly"])
@pytest.mark.parametrize(("old_open", "new_open", "rejected_contract", "side"), [
    (91., 105., "RB", -1), (95., 109., "RB_new", 1),
])
def test_roll_checks_each_contract_band_before_booking_either_leg(frequency, old_open, new_open,
                                                                  rejected_contract, side):
    h = band_history(frequency, 1, 100., sessions=3)
    days, _, tape, routes, contracts = h
    opening, blocked, retry = days[-3:]
    old, new = Contract("RB", END - timedelta(days=90)), Contract("RB_new", END)
    contracts.update(RB=old, RB_new=new)
    for day in days:
        routes[day]["RB"] = (old,) if day < blocked else (new, old)
        tape[day]["RB"] = replace(tape[day]["RB"], expiry=old.expiry)
    for day, exit_price, entry_price in ((blocked, old_open, new_open), (retry, 95., 105.)):
        tape[day]["RB"] = replace(tape[day]["RB"], open=exit_price, settle=exit_price)
        tape[day]["RB_new"] = replace(tape[day]["RB"], open=entry_price, settle=entry_price, expiry=new.expiry)
    book = play(h, MICRO_BUCKETS["micro6"], frequency=frequency, model=MODELS[-1])
    assert [(f.day, f.contract, f.lots, f.price, f.fee, f.slippage) for f in book.fills] == [
        (opening, "RB", 1, 102., .15, 20.), (retry, "RB", -1, 93., .14, 20.),
        (retry, "RB_new", 1, 107., .16, 20.)]
    previous, rejected_day, rolled = book.daily[-3:]
    assert rejected_day["positions"] == previous["positions"] == {"RB": ("RB", 1)}
    assert (rejected_day["fills"], rejected_day["slippage_limit_orders"], book.blocked_orders) == ([], 1, 1)
    assert rejected_day["equity"] == pytest.approx(previous["equity"] + (old_open - 100.) * 10., abs=1e-8)
    assert rolled["positions"] == {"RB": ("RB_new", 1)}
    rejected, = book.rejected_orders
    assert (rejected["day"], rejected["contract"], rejected["lots"], rejected["reason"]) == (
        blocked, rejected_contract, side, "roll")
    assert (rejected["rejection_reason"], rejected["filled_lots"], rejected["fee"], rejected["slippage"]) == (
        "slippage_out_of_limit_band", 0, 0., 0.)


def test_expiry_exit_before_last_trading_date_even_when_new_leg_locked():
    h = history(("RB",))
    days, _, tape, routes, contracts = h
    prior, expiry, after = days[WARMUP + 1:WARMUP + 4]
    old, new = Contract("RB", expiry), Contract("RB_new", END)
    contracts.update(RB=old, RB_new=new)
    for day in days:
        old_quote = replace(tape[day]["RB"], expiry=expiry)
        tape[day]["RB"] = old_quote
        tape[day]["RB_new"] = replace(old_quote, expiry=END, up_limit=2500. if day == prior else 3500.)
        routes[day]["RB"] = (old, new) if day < expiry else (new,)
    book = play(h, MICRO_BUCKETS["micro4"])
    assert [(f.day, f.contract, f.lots, f.reason) for f in book.fills] == [
        (days[WARMUP], "RB", 1, "weekly"), (prior, "RB", -1, "expiry_roll"),
        (expiry, "RB_new", 1, "weekly")]
    assert all(row["positions"].get("RB", [""])[0] != old.code for row in book.daily if row["day"] >= expiry)
    assert book.official_lock_orders == 1 and after > expiry
    tape[prior]["RB"] = replace(tape[prior]["RB"], down_limit=2500.)
    with pytest.raises(ValueError, match="pre-expiry exit unavailable"):
        play(h, MICRO_BUCKETS["micro4"])


def test_open_trim_and_settlement_hard_fail():
    h = history(("RB", "MA", "M", "FG"))
    days, panel, tape, _, _ = h
    # Four shorts comfortably fit at 25k. The larger overnight move hits both
    # ratios before orders. Opening reductions use the largest exposure first.
    panel[days[WARMUP - 1]] = {p: indicator(p, -1.8) for p in panel[days[WARMUP - 1]]}
    day = days[WARMUP + 1]
    for p, price in (("RB", 4400.), ("MA", 3400.), ("M", 3400.), ("FG", 3400.)):
        tape[day][p] = replace(tape[day][p], open=price, settle=price, up_limit=5000.)
    book = play(h, MICRO_BUCKETS["micro4"])
    trims = [f for f in book.fills if f.reason == "risk_trim"]
    assert trims[0].product == "RB" and trims[0].day == day
    row = next(row for row in book.daily if row["day"] == day)
    assert row["open_margin"] / row["open_equity"] <= .30 and row["leverage"] <= 2.
    for p, current in tape[day].items():
        tape[day][p] = replace(current, open=2500.)
    with pytest.raises(ValueError, match=f"{day}: .*at settlement"):
        play(h, MICRO_BUCKETS["micro4"])


@pytest.mark.parametrize("frequency", ["biweekly", "monthly"])
def test_v2_only_evaluates_targets_on_the_schedule(frequency):
    h = history(("RB",), sessions=65)
    days, panel = h[:2]
    if frequency == "biweekly":
        evaluations = days[9::10]
    else:
        evaluations = [day for day, following in zip(days, days[1:]) if day.month != following.month]
    first, second = [day for day in evaluations if days.index(day) >= WARMUP - 1][:2]
    opening = days[days.index(first) + 1]
    reversal = days[days.index(second) + 1]
    for day in days[days.index(opening):]:
        panel[day]["RB"] = indicator("RB", -1.8)
    book = play(h, MICRO_BUCKETS["micro4"], frequency=frequency)
    assert [(fill.day, fill.lots, fill.reason) for fill in book.fills] == [
        (opening, 1, frequency), (reversal, -1, frequency), (reversal, -1, frequency)]


@pytest.mark.parametrize("frequency", ["biweekly", "monthly"])
def test_v2_roll_and_open_risk_trim_execute_off_schedule(frequency):
    h = history(("RB", "FG", "MA", "M"), sessions=65)
    days, panel, tape, routes, contracts = h
    evaluations = (days[9::10] if frequency == "biweekly" else
                   [day for day, following in zip(days, days[1:]) if day.month != following.month])
    idx = next(days.index(day) for day in evaluations if days.index(day) >= WARMUP - 1)
    opening, stress, expiry = days[idx + 1:idx + 4]
    assert stress not in evaluations and stress != opening
    old, new = Contract("RB", expiry), Contract("RB_new", END)
    contracts.update(RB=old, RB_new=new)
    for day in days:
        panel[day] = {product: indicator(product, -1.8) for product in panel[day]}
        tape[day]["RB"] = replace(tape[day]["RB"], expiry=expiry)
        tape[day]["RB_new"] = replace(tape[day]["RB"], open=1600., settle=1600., expiry=END)
        routes[day]["RB"] = (old, new) if day < expiry else (new,)
    for product, price in (("MA", 6000.), ("FG", 4000.), ("M", 3500.)):
        tape[stress][product] = replace(tape[stress][product], open=price, settle=price, up_limit=7000.)
    book = play(h, MICRO_BUCKETS["micro4"], frequency=frequency)
    orders = [fill for fill in book.fills if fill.day == stress]
    assert orders[0].product == "MA" and orders[0].reason == "risk_trim"
    assert [(fill.contract, fill.lots) for fill in orders if fill.reason == "expiry_roll"] == [
        ("RB", 1), ("RB_new", -1)]
    assert not any(fill.reason == frequency for fill in orders)


def test_v2_scaled_lot_budgets_and_strong_signal_minimum():
    quote = Quote(2400., 2400., 10., END, 2900., 1900.)
    assert scaled_lots(100_000, quote, Target(1.3, 2, .1)) == 1
    assert scaled_lots(150_000, quote, Target(1.3, 2, .1)) == 2
    assert scaled_lots(100_000, quote, Target(1.3, -2, .5)) == -1
    assert scaled_lots(100_000, quote, Target(.9, 2, .5)) == 0
    assert scaled_lots(100_000, replace(quote, open=4501.), Target(1.3, 2, .5)) == 0


def test_v2_entry_buffer_absorbs_the_fixture_settlement_shock():
    h = history(("NI", "LC", "PS", "EC"))
    days, panel, tape = h[:3]
    stress = days[WARMUP]
    for day in days:
        for product, signal in panel[day].items():
            panel[day][product] = replace(signal, ret20=-signal.ret20 * .4, ret60=-signal.ret60 * .4,
                                          vol20=.10, vol60=.10)
            tape[day][product] = replace(tape[day][product], open=1690., settle=1800. if day == stress else 1690.)
    book = play(h, {"metals": ("NI", "LC"), "other": ("PS", "EC")}, SCALED_TIER)
    row = next(row for row in book.daily if row["day"] == stress)
    assert sum(abs(fill.lots) for fill in row["fills"]) == 7
    assert row["open_margin"] / row["open_equity"] <= .27
    assert row["open_gross_notional"] / row["open_equity"] <= 1.45
    assert row["margin_ratio"] <= .30 and row["leverage"] <= 1.6
    # The eighth short alone would push this exact settlement above the hard cap,
    # even without counting that extra lot's entry friction.
    assert (row["margin"] + 18000 * .20) / (row["equity"] - (1800 - 1690) * 10) > .30


def test_v2_idle_cash_interest_never_enters_the_formal_ledger():
    h = history(("RB",))
    book = play(h, MICRO_BUCKETS["micro4"], weekly=set())
    rows = study.v2_metrics(book, h[0][0], h[0][-1])
    assert rows["net"] == rows["annual_return"] == 0
    assert rows["cash_diagnostic_interest_rmb"] > 0 and rows["cash_diagnostic_cagr"] > 0
    assert rows["longest_underwater_sessions"] == 0


def test_flat_is_candidate_is_rejected(monkeypatch):
    h = history(("RB",))
    monkeypatch.setattr(study, "START", h[0][0])
    monkeypatch.setattr(study, "IS_END", h[0][-1])
    rows, winner = study.lock_candidates(
        lambda model, tier: play(h, MICRO_BUCKETS["micro4"], tier, weekly=set(), model=model))
    assert winner is None
    assert len(rows) == 6 and all(row["status"] == "ineligible" and row["fills"] == 0 for row in rows)


def local_fixture(root, products):
    days = weekdays(study.WARMUP_START, study.END)
    calendar = root / "calendar.csv"
    with calendar.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("date", "week_end"))
        writer.writerows((day, int(day.weekday() == 4)) for day in days)
    contracts, rolls, warehouse, limits = [], [], [], []
    bars = defaultdict(list)
    for offset, product in enumerate(products):
        spec = ALL_PRODUCT_SPECS[product]
        venue = spec.exchange
        suffix = "SHF" if venue == "SHFE" else "ZCE" if venue == "CZCE" else venue
        code = f"{product}3012.{suffix}"
        contracts.append(dict(contract_code=code, underlying=product, exchange=venue, multiplier=10.,
                              list_date=date(2010, 1, 1), delist_date=END, price_unit="yuan"))
        for i, day in enumerate(days):
            price = round(2500 + 120 * sin(i / 27 + offset), 2)
            bars[venue, day.year].append(dict(
                trade_date=day, contract_code=code, underlying=product, exchange=venue,
                open=price, high=price, low=price, close=price, settle=price, pre_settle=price,
                vol=10., oi=10., amount=100., multiplier=10.))
            if i:
                rolls.append(dict(trade_date=day, underlying=product, dominant_contract=code, next_contract=None,
                                  oi_as_of=days[i - 1], roll_ratio=1., roll_spread=0., is_roll_day=False))
            warehouse.append(dict(trade_date=day, underlying=product, exchange=venue,
                                  total_vol=1000 + 100 * sin(i / 31 + offset), unit="lot", warehouses="{}"))
            limits.append(dict(trade_date=day, contract_code=code, up_limit=3500., down_limit=1500.))
    lake = root / "lake" / "cn_futures"
    for path, rows, schema in (
        ("contracts.parquet", contracts, CONTRACT), ("dominant_map/part.parquet", rolls, ROLL_PHASE21),
        ("warehouse_receipts/part.parquet", warehouse, RECEIPTS_PHASE21),
        ("opening_limits/part.parquet", limits, sync_limits.LIMITS),
    ):
        atomic_parquet(lake / path, pa.Table.from_pylist(rows, schema=schema))
    for (venue, year), rows in bars.items():
        atomic_parquet(lake / f"daily_bars/exchange={venue}/year={year}/part.parquet",
                       pa.Table.from_pylist(rows, schema=FUT_BARS))
    return calendar, days


@pytest.mark.parametrize(("preset", "mode"), [("micro4", "v1"), ("micro6", "v1"), ("micro6", "v2")])
def test_is_lock_and_oos_end_to_end(preset, mode, tmp_path, monkeypatch):
    calendar, days = local_fixture(tmp_path, MICRO_PRESETS[preset])
    monkeypatch.setenv("ASHARE_LAKE_DIR", str(tmp_path / "lake"))
    nav = {name: {d: 100 + i / 50 + sin(i / 27 + n) for i, d in enumerate(days)}
           for n, name in enumerate(study.BENCHMARKS)}
    monkeypatch.setattr(study, "read_benchmarks", lambda end: {study.BASELINE_CAPITAL: nav})
    out = tmp_path / "output"
    original = study.load_segment
    stem = "micro_cta_v2" if mode == "v2" else "micro_cta"

    def check_sequence(db, products, cal, begin, end, limits):
        assert (out / f"{stem}_is_lock.json").is_file() == (begin == study.OOS_START)
        if begin == study.OOS_START and mode == "v2":
            saved = json.loads((out / f"{stem}_is_lock.json").read_bytes())
            assert len(saved["candidates"]) == 4
            assert all("OOS" not in candidate for candidate in saved["candidates"])
        return original(db, products, cal, begin, end, limits)

    monkeypatch.setattr(study, "load_segment", check_sequence)
    mode_args = ["--study-mode", "v2"] if mode == "v2" else []
    assert study.main(["--preset", preset, "--calendar", str(calendar), "--out", str(out), *mode_args]) == 0
    verdict = json.loads((out / f"{stem}_verdict.json").read_bytes())
    lock = json.loads((out / f"{stem}_is_lock.json").read_bytes())
    if mode == "v2":
        assert lock["winner"] == verdict["winner"] in study.V2_CANDIDATES
        assert set(verdict["candidates"]) == set(study.V2_CANDIDATES)
        champion = verdict["candidates"][verdict["winner"]]
        assert champion["OOS"]["last"] == study.END.isoformat()
        assert champion["OOS"]["cash_diagnostic_cagr"] > champion["OOS"]["annual_return"]
        assert champion["mixes"]["THREE_PILLAR_60_40"]["OOS"]["sign_permutation"]["draws"] == 200
        assert verdict["market_http_requests"] == 0
        assert (out / f"{stem}_daily.csv.gz").is_file() and (out / f"{stem}_report.md").is_file()
        return
    assert lock["winner"] == verdict["winner"]
    assert verdict["market_http_requests"] == 0
    assert verdict["windows"]["IS"]["active_session_ratio"] >= .3
    assert verdict["windows"]["IS"]["fills"] >= 20
    assert verdict["windows"]["OOS"]["last"] == study.END.isoformat()
    assert verdict["sign_permutation"]["OOS"]["draws"] == 200
    assert len(verdict["decomposition_2x2"]) == 4
    assert set(verdict["mixes"]) == set(study.BENCHMARKS)
    with gzip.open(out / "micro_cta_daily.csv.gz", "rt", encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == verdict["windows"]["W1"]["sessions"]
    assert any(json.loads(row["fills"]) for row in rows)
    assert len(verdict["years"]) == 11
    assert (out / "micro_cta_yearly.csv").is_file() and (out / "micro_cta_report.md").is_file()


def test_micro6_stops_when_ta_c_are_missing(tmp_path, monkeypatch):
    calendar, _ = local_fixture(tmp_path, MICRO_PRESETS["micro4"])
    monkeypatch.setenv("ASHARE_LAKE_DIR", str(tmp_path / "lake"))
    out = tmp_path / "output"
    assert study.main(["--preset", "micro6", "--calendar", str(calendar), "--out", str(out)]) == 1
    audit = json.loads((out / "micro_cta_coverage_audit.json").read_bytes())
    assert audit["market_http_requests"] == 0
    assert all(audit["windows"]["IS"]["products"][p]["signal_sessions"] == 0 for p in ("TA", "C"))
    assert not (out / "micro_cta_is_lock.json").exists()
    assert not (out / "micro_cta_verdict.json").exists()


def test_incremental_opening_limit_sync_preserves_macro_file(tmp_path, monkeypatch):
    root = tmp_path / "cn_futures/opening_limits"
    market = root / "part.parquet"
    market.parent.mkdir(parents=True)
    market.write_bytes(b"existing macro partition")
    monkeypatch.setenv("ASHARE_LAKE_DIR", str(tmp_path))

    class Provider:
        receipts = []

        def __init__(self, _root):
            pass

        def query(self, api, params, fields):
            assert api == "ft_limit" and fields == sync_limits.FIELDS
            code = {"TA": "TA2501.ZCE", "C": "C2501.DCE"}[params["cont"]]
            return [dict(trade_date="2024-12-03", ts_code=code, up_limit=3500., down_limit=1500.)]

    monkeypatch.setattr(sync_limits, "TushareClient", Provider)
    for product in ("TA", "C"):
        monkeypatch.setattr(sync_limits.sys, "argv", [
            "sync", "--products", product, "--start-date", "2024-12-03", "--end-date", "2024-12-03"])
        assert sync_limits.main() == 0
    assert [row["contract_code"] for row in pq.read_table(root / "incremental/part.parquet").to_pylist()] == [
        "C2501.DCE", "TA2501.ZCE"]
    assert market.read_bytes() == b"existing macro partition"
