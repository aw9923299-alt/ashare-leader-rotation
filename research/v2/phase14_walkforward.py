"""Expanding prefix locks, out-of-sample splicing and paired block inference."""

from collections import defaultdict
from datetime import date
from itertools import product

import numpy as np

from research.pit.pit_backtest_engine import statistics
from research.v2 import portfolio_blend
from research.v2.phase13_artifacts import write
from research.v2.phase14_artifacts import OUT
from research.v2.phase14_books import BASE, SOFT
from research.v2.phase14_study import LEGACY, PRIMARY, START, cap_totals, exposure_matrix, slice_book
from research.v2.study import SPANS
from scripts.run_phase7c_v5_placebo_addendum import stable_seed

FOLDS = (
    ("2019-12-31", "2020-01-02", "2020-12-31"),
    ("2020-12-31", "2021-01-04", "2021-12-31"),
    ("2021-12-31", "2022-01-04", "2022-12-30"),
    ("2022-12-30", "2023-01-03", "2023-12-29"),
    ("2023-12-29", "2024-01-02", "2024-12-31"),
    ("2024-12-31", "2025-01-02", "2026-11-20"),
)
WF_SPAN = (FOLDS[0][1], FOLDS[-1][2])
WF_MACRO = "WF_MACRO_SELECTOR"
WF_DEFENSE = "WF_DEFENSE_SELECTOR"
WF_FULL = "WF_FULL_THREE_PILLAR"
ROUTES = (WF_MACRO, WF_DEFENSE, WF_FULL, BASE, LEGACY)
TURN = "ann_oneway_turnover_pct_true"
DRAWS = 200
BLOCK = 20


def relative_turn(row, base):
    if not base[TURN]:
        raise ValueError("Baseline annual turnover must be positive")
    return 100 * (row[TURN] / base[TURN] - 1)


def select_in_train(study, train_end):
    span = START, train_end
    baseline = statistics(study.book(BASE, span), study.days)
    tested = {}
    for key in (*study.macros, *SOFT):
        stats = statistics(study.book(key, span), study.days)
        turn = relative_turn(stats, baseline)
        eligible = key in study.macros or turn <= 15
        tested[key] = dict(calmar=stats["calmar"], sharpe=stats["sharpe"], cagr_pct=stats["cagr_pct"],
                           turnover_change_pct=turn, eligible=eligible)
    def winner(keys, default):
        eligible = [k for k in keys if tested[k]["eligible"] and tested[k]["calmar"] is not None]
        return min(eligible, key=lambda k: (-tested[k]["calmar"], -(tested[k]["sharpe"] or 0), k)) if eligible else default
    return dict(train=list(span), macro=winner(study.macros, None), defense=winner(SOFT, BASE), candidates=tested,
                ordering="Calmar desc, Sharpe desc, case key asc")


def static_lock(study):
    lock = select_in_train(study, SPANS["IS"][1])
    lock["selected"] = [lock["macro"], lock["defense"], "STATIC_THREE_PILLAR"]
    lock["capital"] = PRIMARY
    lock["level"] = 3
    write(OUT / "phase14_is_selection_lock.json", lock)
    study.cached.clear()
    return lock


def splice(chunks, switches, capital=PRIMARY):
    """Roll forward observed returns and charge 10 bp per side on changed capital."""
    assert chunks and len(chunks) == len(switches)
    labels = tuple(sorted({label for b in chunks for label in b.get("industries", ())}))
    first, end = chunks[0]["first"], chunks[-1]["end"]
    nav, cash, gross, weights, holdings = [], [], [], [], []
    forecasts, etf, cap_days = {}, {}, {}
    value = capital * 100.
    fee_cents = 0
    expected = first
    for book, switched in zip(chunks, switches, strict=True):
        assert book["first"] == expected and 0 <= switched <= 1
        expected = book["end"]
        exposure = exposure_matrix(book, labels)
        previous = np.r_[book["initial"], book["nav"][:-1]]
        shares = book["cash"] / book["nav"]
        for j, (step, turnover) in enumerate(zip(portfolio_blend.returns(book), book["daily_gross"] / previous, strict=True)):
            two_legs = 2 * switched * value if j == 0 else 0.
            fee = round(.001 * two_legs)
            fee_cents += fee
            value -= fee
            gross.append(round(two_legs + value * turnover))
            value *= 1 + step
            nav.append(round(value))
            cash.append(round(value * shares[j]))
            weights.append(exposure[j])
        holdings.extend(book.get("holdings", []))
        forecasts.update(book.get("forecasts", {}))
        etf.update({i: w for i, w in book["etf_forecasts"].items() if book["first"] <= i < book["end"]})
        cap_days.update({i: w for i, w in book.get("etf_cap_days", {}).items() if book["first"] <= i < book["end"]})
    return dict(first=first, end=end, initial=capital * 100, nav=np.array(nav), cash=np.array(cash),
                daily_gross=np.array(gross), gross=sum(gross), holdings=holdings, forecasts=forecasts, etf_forecasts=etf,
                x3=True, pnl={}, idle=None, costs=dict(blend_transfer_cost_cents=fee_cents), industry_exposure=np.array(weights),
                industries=labels, etf_cap_days=cap_days, etf_cap_hits=cap_totals(cap_days, first, end))


def fold_beats(candidate, reference):
    better_calmar = candidate["calmar"] is not None and reference["calmar"] is not None and candidate["calmar"] > reference["calmar"]
    return bool(better_calmar or candidate["max_dd_pct"] > reference["max_dd_pct"])


def walkforward(study):
    locks, rows = [], []
    chunks, fees = defaultdict(list), defaultdict(list)
    prior = None
    for n, (train_end, test_start, test_end) in enumerate(FOLDS, 1):
        j = study.days.index(test_start)
        assert study.days[j - 1] == train_end
        lock = select_in_train(study, train_end)
        lock.update(fold=n, test=[test_start, test_end])
        locks.append(lock)
        write(OUT / "phase14_walkforward_locks.json", dict(folds=locks, capital=PRIMARY, level=3, clock="ANN"))
        print(f"Phase 14 第 {n} 折锁定 {lock['defense']} / {lock['macro']}", flush=True)
        train_through_test = START, test_end
        scope = test_start, test_end
        books = {WF_MACRO: study.book(lock["macro"], train_through_test),
                 WF_DEFENSE: study.book(lock["defense"], train_through_test),
                 WF_FULL: study.combination(lock["defense"], lock["macro"], 60, train_through_test),
                 BASE: study.book(BASE, train_through_test), LEGACY: study.book(LEGACY, train_through_test)}
        change_macro = bool(prior and prior["macro"] != lock["macro"])
        change_defense = bool(prior and prior["defense"] != lock["defense"])
        impacts = {WF_MACRO: float(change_macro), WF_DEFENSE: float(change_defense),
                   WF_FULL: .60 * change_defense + .40 * change_macro, BASE: 0., LEGACY: 0.}
        fold_books = {key: slice_book(book, study.days, scope) for key, book in books.items()}
        priced_books = {key: splice([book], [impacts[key]]) for key, book in fold_books.items()}
        base = statistics(priced_books[BASE], study.days)
        legacy = statistics(priced_books[LEGACY], study.days)
        for key, book in fold_books.items():
            chunks[key].append(book)
            fees[key].append(impacts[key])
            priced = priced_books[key]
            record, _ = study.summary(priced, fold=n, key=key, clock="ANN", level=3, capital=PRIMARY,
                                      train_end=train_end, macro=lock["macro"], defense=lock["defense"],
                                      switch_fraction=impacts[key])
            rows.append(dict(record, beats_e4m=fold_beats(record, base), beats_phase10=fold_beats(record, legacy)))
        prior = lock
        study.cached.clear()
    stitched = {key: splice(chunks[key], fees[key]) for key in ROUTES}
    for key, book in stitched.items():
        row, _ = study.summary(book, fold="STITCHED", key=key, clock="ANN", level=3, capital=PRIMARY,
                               train_end=locks[-1]["train"][1])
        rows.append(dict(row, beats_e4m=sum(int(r["beats_e4m"]) for r in rows if r["key"] == key),
                         beats_phase10=sum(int(r["beats_phase10"]) for r in rows if r["key"] == key)))
    return rows, stitched, locks


def calmar_and_dd(returns, days, first, end):
    duration = (date.fromisoformat(days[end - 1]) - date.fromisoformat(days[first])).days
    wealth = np.cumprod(1 + returns, axis=-1)
    drawdown = -(wealth / np.maximum.accumulate(np.maximum(wealth, 1.), axis=-1) - 1).min(axis=-1)
    calmar = np.divide(wealth[..., -1] ** (365.25 / duration) - 1, drawdown,
                       out=np.full(drawdown.shape, np.nan), where=drawdown > 0)
    return calmar, -100 * drawdown


def paired(study, selected, pairs):
    rows, coverage = [], defaultdict(set)
    for key, window, candidate, benchmarks in pairs:
        for name, base in benchmarks.items():
            first, end = candidate["first"], candidate["end"]
            assert (first, end) == (base["first"], base["end"])
            steps = [portfolio_blend.returns(b) for b in (candidate, base)]
            blocks = np.arange(end - first) // BLOCK
            seed = stable_seed(2026112714, key + "/" + name, window, 0)
            rng = np.random.default_rng(seed)
            mask = rng.integers(0, 2, size=(DRAWS, blocks[-1] + 1), dtype=np.int8)[:, blocks].astype(bool)
            shuffled = np.stack((np.where(mask, steps[1], steps[0]), np.where(mask, steps[0], steps[1])))
            actual = calmar_and_dd(np.stack(steps), study.days, first, end)
            draws = calmar_and_dd(shuffled, study.days, first, end)
            items = [(metric, observed[0] - observed[1], sample[0] - sample[1])
                     for metric, observed, sample in zip(("calmar", "max_dd_improvement_pp"), actual, draws)]
            wins = [study.prior.outcomes(book) for book in (candidate, base)]
            a, b = (row[1][0] for row in wins)
            key20 = "stock_hit_rate_20d_pct"
            if all(row[0][key20] is not None for row in wins):
                counts = np.stack((np.where(mask[:, :, None], b, a).sum(axis=1), np.where(mask[:, :, None], a, b).sum(axis=1)))
                trials = 100 * counts[:, :, 0] / counts[:, :, 1]
                items.append((key20, wins[0][0][key20] - wins[1][0][key20], trials[0] - trials[1]))
            for metric, observed, samples in items:
                assert np.isfinite(observed) and len(samples) == DRAWS and np.isfinite(samples).all(), (key, window, name, metric)
                tag = dict(key=key, window=window, baseline=name, metric=metric, seed=seed, block_sessions=BLOCK)
                rows.extend(dict(tag, kind="draw", draw=i, delta=float(v)) for i, v in enumerate(samples, 1))
                rows.append(dict(tag, kind="distribution", delta=float(observed),
                                 p_upper=float((1 + np.count_nonzero(samples >= observed - 1e-12)) / (1 + DRAWS)),
                                 p_lower=float((1 + np.count_nonzero(samples <= observed + 1e-12)) / (1 + DRAWS))))
            coverage[key].add((window, name))
    tested_keys = {key for key, done in coverage.items() if done == set(product(
        ("WF_OOS",) if key in (WF_MACRO, WF_DEFENSE, WF_FULL) else ("IS", "OOS"), (BASE, LEGACY)))}
    assert set(selected).issubset(tested_keys), (selected, tested_keys)
    return rows
