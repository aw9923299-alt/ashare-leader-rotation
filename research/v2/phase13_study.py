"""Phase 13 experiment matrix, signed anchors, forecasts and paired inference."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date
from functools import lru_cache
from itertools import product
from math import fsum

import numpy as np

from research.pit.pit_backtest_engine import read_rows, statistics
from research.v2 import phase12_accuracy as accuracy, portfolio_blend
from research.v2.frictions import SLIP_TICK
from research.v2.inputs import Market
from research.v2.phase10_factors import Features
from research.v2.phase13_artifacts import ROOT
from research.v2.phase13_track_a import (
    BOND, ETFMomentum, IVOL_RULES, RISK_ADDITIONS, X3_RULES, ivol_vetoes,
    replay_defense, replay_x3, x3_weights,
)
from research.v2.study import CAPITALS, SPANS, Study, case_id, phase6
from research.v2.unified_book import ANN, CONT, Settings
from scripts.run_phase10_multialpha import phase9b_choice
from scripts.run_phase7c_v5_placebo_addendum import stable_seed
from scripts.run_phase9b_xasset_tr import ROTATION, TIMING, Case, Experiment, weighted_replay

BASE = "E4M_ANN"
RAW = X3_RULES[0]
BLEND_BASE = "BLEND_60_40_RAW"
BLEND_A = "BLEND_60_40_TRACK_A"
X3_BLENDS = {f"BLEND_60_40_{key}": key for key in X3_RULES[1:]}
DRAWS = 200
BLOCK = 20
PRIMARY = CAPITALS[0]
HITS = ("stock_hit_rate_20d_pct", "etf_hit_rate_pct")
FIELDS = ("calmar", *HITS)


def make_settings(model, clock, level):
    return Settings(model, clock, SLIP_TICK, real=True, cash_yield=1.5 if level == 4 else 0.)


def assert_paths(book, signed, fields=("nav", "cash", "gross", "costs")):
    for field in fields:
        assert np.array_equal(book[field], signed[field]), field


class Phase13Study:
    def __init__(self):
        phase6.runtime()
        self.base = Market(ROOT)
        self.study = Study(self.base, ROOT)
        _, data, *_ = phase9b_choice()
        self.signed_x3 = Experiment(self.base, self.study, data)
        self.cross = self.signed_x3.market
        codes = self.cross.etf.codes
        self.bond = codes.index(BOND)
        self.risk = tuple(codes.index(c) for c in (*self.base.etf.codes, *RISK_ADDITIONS))
        assert set(codes) == {*self.base.etf.codes, *RISK_ADDITIONS, BOND}
        self.momentum = ETFMomentum(self.cross.etf.adjusted, self.cross.etf.opened)
        stock = self.base.stock
        terminal = {code: pack["delisting"]["delist_date"]
                    for code, pack in stock.panel["corporate_actions"].items() if pack["delisting"]}
        delisted = {code: date.fromisoformat(value).isoformat() for code, value in terminal.items()}
        self.features = Features(stock)
        self.evidence = accuracy.Evidence(self.base.days, stock.codes, self.features.adjusted, stock.opened,
                                          self.base.member, codes, self.cross.etf.adjusted, self.cross.etf.opened,
                                          stock.index_close, delisted)
        self.score = lru_cache(maxsize=40000)(self.score)
        self.coverage = dict(self.base.coverage)
        for c in (*self.risk, self.bond):
            sessions = np.flatnonzero(self.cross.etf.opened[:, c])
            self.coverage["etf_coverage"][codes[c]] = dict(rows=len(sessions), first=self.base.days[sessions[0]],
                                                         last=self.base.days[sessions[-1]], availability="trade_date_close")
        self.vetoes = {key: (dict(), force) for key, (_, force) in IVOL_RULES.items()}
        self.schedules = {key: {} for key in X3_RULES}
        self.blends = {BLEND_BASE: (BASE, RAW), **{k: (BASE, x) for k, x in X3_BLENDS.items()}}
        self.prepared_to = 0
        self.books = {}
        self.stock_archive = self.archive("phase9a_v2_engine/phase9a_waterfall_summary.csv")
        self.x_archive = self.archive("phase9b_xasset_and_docker/phase9b_summary.csv")

    @staticmethod
    def archive(name):
        return {(r["key"], r["window"], int(r["capital"]), int(r["level"])): r
                for r in read_rows(ROOT / "reports" / name)}

    def prepare(self, window):
        end = bisect_right(self.base.days, SPANS[window][1])
        if end <= self.prepared_to:
            return
        self.study.prepare(end)
        added = [i for i in self.study.defense[True] if self.prepared_to <= i < end]
        for key, days in ivol_vetoes(self.base, self.features, added).items():
            self.vetoes[key][0].update(days)
        for i in sorted(self.cross.month_end):
            if self.prepared_to <= i < end:
                for key, schedule in self.schedules.items():
                    schedule[i] = x3_weights(self.momentum, i, self.risk, self.bond, key)
        self.prepared_to = end

    def run(self, key, window, capital, level, clock=ANN):
        if key == "E4M_CONT":
            clock = CONT
        tag = key, window, capital, level, clock
        if tag not in self.books:
            self.books[tag] = self.replay(key, window, capital, level, clock)
        return self.books[tag]

    def replay(self, key, window, capital, level, clock):
        self.prepare(window)
        span = SPANS[window]
        settings = make_settings("DEF50" if key == "DEF50" else "E4M", clock, level)
        if key in self.blends:
            defense_key, etf_key = self.blends[key]
            defense = self.run(defense_key, window, capital, level, clock)
            x3 = self.run(etf_key, window, capital, level, clock)
            book = portfolio_blend.blend({"E4M": defense, "XAsset": x3},
                                         portfolio_blend.WEIGHTS["BLEND_E4M_XASSET_60_40"], self.base.days)
            return dict(book, holdings=defense["holdings"], forecasts=defense["forecasts"],
                        etf_forecasts=x3["etf_forecasts"], x3=True)
        if key in X3_RULES:
            return dict(replay_x3(self.cross, span, capital, settings, self.schedules[key]), x3=True)
        attack = self.study.attack[True] if key != "DEF50" else {}
        rules = self.vetoes.get(key, ())
        if rules and isinstance(rules[0], dict):
            rules = (rules,)
        assert key in (BASE, "E4M_CONT", "DEF50") or rules, key
        book = replay_defense(self.base, span, capital, settings, self.study.defense[True], attack, rules)
        return dict(book, etf_forecasts={i: {c: 1. for c in picks} for i, picks in attack.items()}, x3=False)

    def anchors(self, windows):
        rows = []
        for window, capital, level, (key, clock) in product(
                windows, CAPITALS, (3, 4), (("DEF50", ANN), (BASE, ANN), ("E4M_CONT", CONT))):
            model = "DEF50" if key == "DEF50" else "E4M"
            book = self.run(key, window, capital, level, clock)
            assert_paths(book, self.study.run(model, level, None if model == "DEF50" else clock, window, capital))
            signed_key = case_id(model, level, None if model == "DEF50" else clock)
            row = self.stock_archive[signed_key, window, capital, level]
            assert book["nav"][-1] == round(float(row["final_nav_rmb"]) * 100)
            rows.append(dict(key=key, window=window, clock=clock, capital=capital, level=level,
                             daily_nav_and_cash_max_error_cents=0, archive_final_nav_error_cents=0))
        for window, capital, level, clock in product(windows, CAPITALS, (3, 4), (ANN, CONT)):
            self.prepare(window)
            case = Case(ROTATION[2], clock)
            signed = self.signed_x3.run(case, window, capital, level)
            sidecar = tuple(c for c in self.signed_x3.columns if c != self.bond)
            end = bisect_right(self.base.days, SPANS[window][1])
            schedules = {}
            for i in sorted(self.cross.month_end):
                if i < end:
                    weights = x3_weights(self.momentum, i, sidecar, self.bond, RAW)
                    # Preserve signed risk/bond slot order, including duplicate bond seats.
                    schedules[i] = tuple(c for c, w in weights.items() for _ in range(round(2 * w)))
            replay = weighted_replay(self.cross, SPANS[window], capital, make_settings("E4M", clock, level),
                                     self.study.defense[True], schedules, ROTATION[2],
                                     self.signed_x3.states[TIMING[1]], self.bond)
            assert_paths(replay, signed)
            row = self.x_archive[case.key, window, capital, level]
            assert replay["nav"][-1] == int(row["nav_cents"])
            rows.append(dict(key=case.key, window=window, clock=clock, capital=capital, level=level,
                             daily_nav_and_cash_max_error_cents=0, archive_final_nav_error_cents=0))
        return rows

    def score(self, day, kind, code, old_code, through):
        return accuracy.score_prediction(self.evidence, accuracy.prediction(day, kind, code=code,
                                                                             old_code=old_code), through)

    def outcomes(self, book):
        days = self.base.days
        first, end = book["first"], book["end"]
        stock_codes = self.base.stock.codes
        rows = []
        previous = ()
        for i, holdings in enumerate(book.get("holdings", ()), first):
            current = tuple(stock_codes[c] for c in holdings)
            for event in accuracy.swap_predictions(days[i], previous, current):
                rows.append(self.score(days[i], "swap", event["code"], event["old_code"], days[end - 1]))
            previous = current
        for i, picks in book.get("forecasts", {}).items():
            rows.extend(self.score(days[i], "stock", stock_codes[c], None, days[end - 1]) for c in picks)
        leg_rows = []
        for i, weights in book["etf_forecasts"].items():
            if not first <= i < end or not weights:
                continue
            kind = "x3" if book["x3"] else "etf5"
            slots = [self.score(days[i], kind, self.cross.etf.codes[c], None, days[end - 1]) for c in weights]
            excess = [r.get("month_excess_pp") for r in slots]
            outcome = fsum(w * result for w, result in zip(weights.values(), excess)) if None not in excess else None
            rows.append(dict(slots[0], month_excess_pp=outcome))
            leg_rows.extend(r for c, r in zip(weights, slots) for _ in range(2 if c == self.bond and len(slots) == 1 else 1))
        result = accuracy.summarize(rows)
        kind = "x3_etf" if book["x3"] else "etf_top1"
        result.update(etf_hit_rate_pct=result[f"{kind}_hit_rate_pct"],
                      etf_avg_excess_pp=result[f"{kind}_avg_excess_pp"],
                      etf_slot_hit_rate_pct=accuracy.summarize(leg_rows)[f"{kind}_hit_rate_pct"])
        metrics = ("stock_hit_rate_5d_pct", *HITS, "avg_excess_20d_pp", "swap_win_rate_pct",
                   "swap_avg_alpha_20d_pp", "etf_avg_excess_pp", "etf_slot_hit_rate_pct")
        counts = np.zeros((2, end - first, 2), dtype=np.int64)
        for row in rows:
            for h, field, kinds in ((0, "excess_20d_pp", ("stock",)), (1, "month_excess_pp", ("etf5", "x3"))):
                if row["kind"] in kinds and row.get(field) is not None:
                    j = bisect_left(days, row["day"]) - first
                    counts[h, j] += [row[field] > 0, 1]
        return {k: result[k] for k in metrics}, counts

    def row(self, key, baseline, window, capital, level, clock):
        if key == "E4M_CONT":
            clock = CONT
        if baseline == BASE and clock == CONT:
            baseline = "E4M_CONT"
        book = self.run(key, window, capital, level, clock)
        wins, _ = self.outcomes(book)
        return dict(key=key, baseline=baseline, window=window, capital=capital, level=level, clock=clock,
                    **statistics(book, self.base.days), **wins, nav_cents=int(book["nav"][-1]))

    def matrix(self, comparison, clocks):
        rows = []
        for window in SPANS:
            for (key, baseline), level, capital in product(comparison.items(), (3, 4), CAPITALS):
                for clock in clocks.get(key, (ANN,)):
                    rows.append(self.row(key, baseline, window, capital, level, clock))
            print(f"Phase 13 {window} 已完成 {len(rows)} 行", flush=True)
            self.books.clear()
        return rows


def turnover_delta(candidate, baseline):
    t = "ann_oneway_turnover_pct_true"
    return 100 * (candidate[t] / baseline[t] - 1) if baseline[t] else (0. if not candidate[t] else None)


def choose(study, candidates, baseline, hit):
    reference = study.row(baseline, baseline, "IS", PRIMARY, 3, ANN)
    evaluated = []
    for key in candidates:
        row = study.row(key, baseline, "IS", PRIMARY, 3, ANN)
        change = turnover_delta(row, reference)
        qualified = change is not None and change <= 30 and row["calmar"] >= reference["calmar"] - .02
        evaluated.append(dict(key=key, eligible=qualified, calmar=row["calmar"], hit_rate=row[hit],
                              turnover_delta_pct=change, calmar_delta=row["calmar"] - reference["calmar"]))
    eligible = [row for row in evaluated if row["eligible"]]
    winner = max(eligible, key=lambda r: (r["hit_rate"] if r["hit_rate"] is not None else -1.,
                                         r["calmar"], r["key"]))["key"] if eligible else baseline
    return winner, dict(winner=winner, baseline=baseline, candidates=evaluated)


def paired_draws(study, track, selected):
    rows, tested_keys = [], set()
    for key, baseline in selected.items():
        for window in ("IS", "OOS"):
            books = [study.run(case, window, PRIMARY, 3) for case in (key, baseline)]
            assert (books[0]["first"], books[0]["end"]) == (books[1]["first"], books[1]["end"])
            steps = np.array([portfolio_blend.returns(book) for book in books])
            outcomes = [study.outcomes(book) for book in books]
            stats = [statistics(book, study.base.days) for book in books]
            first, end = books[0]["first"], books[0]["end"]
            n = end - first
            duration = (date.fromisoformat(study.base.days[end - 1]) - date.fromisoformat(study.base.days[first])).days
            mask_columns = np.arange(n) // BLOCK
            seed = stable_seed(2026112713, key, window, 0)
            rng = np.random.default_rng(seed)
            mask = rng.integers(0, 2, size=(DRAWS, mask_columns[-1] + 1), dtype=np.int8)[:, mask_columns]
            observed = [s["calmar"] for s in stats]
            # Swap paired strategy labels within contiguous blocks on the same calendar.
            returns = np.stack((np.where(mask, steps[1], steps[0]), np.where(mask, steps[0], steps[1])))
            nav = np.cumprod(1 + returns, axis=-1)
            peak = np.maximum.accumulate(np.maximum(nav, 1.), axis=-1)
            dd = -(nav / peak - 1).min(axis=-1)
            calmar = np.divide(nav[:, :, -1] ** (365.25 / duration) - 1, dd,
                               out=np.full(dd.shape, np.nan), where=dd > 0)
            tests = {"calmar": (observed, calmar)}
            for h, metric in enumerate(HITS):
                a, b = (result[1][h] for result in outcomes)
                counts = np.stack((np.where(mask[:, :, None], b, a).sum(axis=1),
                                   np.where(mask[:, :, None], a, b).sum(axis=1)))
                den = counts[:, :, 1]
                ratios = np.divide(100. * counts[:, :, 0], den, out=np.full(den.shape, np.nan), where=den > 0)
                tests[metric] = ([result[0][metric] for result in outcomes], ratios)
            for metric, (actual, trials) in tests.items():
                if None in actual:
                    continue
                values = trials[0] - trials[1]
                assert len(values) == DRAWS and np.isfinite(values).all(), (key, window, metric)
                delta = actual[0] - actual[1]
                tag = dict(track=track, key=key, baseline=baseline, window=window, metric=metric,
                           block_sessions=BLOCK, seed=seed)
                rows.extend(dict(tag, kind="draw", draw=j, delta=float(value)) for j, value in enumerate(values, 1))
                rows.append(dict(tag, kind="distribution", delta=delta,
                                 p_upper=float((1 + np.count_nonzero(values >= delta - 1e-12)) / (DRAWS + 1)),
                                 p_lower=float((1 + np.count_nonzero(values <= delta + 1e-12)) / (DRAWS + 1))))
            print(f"Phase 13 {key} {window} 配对置换 {DRAWS} 次", flush=True)
        tested_keys.add(key)
    assert set(selected).issubset(tested_keys)
    verify_draws(selected, rows)
    return rows


def verify_draws(selected, rows):
    draws = defaultdict(list)
    for row in rows:
        if row["kind"] == "draw":
            draws[row["key"], row["window"], row["metric"]].append(int(row["draw"]))
    tested_keys = {key for key in selected if all(
        sorted(draws[key, w, "calmar"]) == list(range(1, DRAWS + 1))
        and any(sorted(draws[key, w, metric]) == list(range(1, DRAWS + 1)) for metric in HITS)
        for w in ("IS", "OOS"))}
    assert set(selected).issubset(tested_keys), (selected, tested_keys)
