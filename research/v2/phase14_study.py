"""Phase 14 anchors, exposure-aware combinations and comparable review metrics."""

from bisect import bisect_left, bisect_right
from collections import Counter
from itertools import product
from math import fsum

import numpy as np

from research.pit.pit_backtest_engine import read_rows, statistics
from research.v2 import phase12_accuracy as accuracy, portfolio_blend
from research.v2.audit import digest
from research.v2.phase12_indcap import industries_for
from research.v2.phase13_study import Phase13Study, make_settings
from research.v2.phase14_artifacts import ACTIONS, COMPILED, DATA_MANIFEST, PANEL, ROOT, read
from research.v2.phase14_books import (ALL, BASE, BOND, DIV, GB, GNB, GOLD, NASDAQ, SOFT, defense_replay,
                                      join_etfs, macro_replay, macro_schedule, score_map)
from research.v2.study import CAPITALS, SPANS, case_id
from research.v2.unified_book import ANN
from scripts.run_phase9b_xasset_tr import ROTATION, Case, sleeve_weights

PRIMARY = CAPITALS[0]
LEGACY = "BLEND_E4M_XASSET_60_40"
START = SPANS["IS"][0]
STRESS = {"STRESS_2018": ("2018-02-05", "2018-10-18"), "STRESS_2026": ("2026-06-22", "2026-10-30")}
CAP_FIELDS = tuple("cap_hits_" + code for code in (NASDAQ, GOLD, BOND))


def load_compiled(compiled=COMPILED):
    manifest = read(compiled / DATA_MANIFEST)
    if not all(digest(compiled / k) == sha for k, sha in manifest["compiled_sha256"].items()):
        raise ValueError("Phase 14 ETF compiled input hash differs")
    with np.load(compiled / PANEL, allow_pickle=False) as data:
        panel = dict(data.items())
    all_codes = list(map(str, panel["codes"]))
    codes = manifest["eligible_etfs"]
    cols = [all_codes.index(code) for code in codes]
    actions = read(compiled / ACTIONS)
    assert set(actions) == set(codes) and (NASDAQ in codes) == (manifest["nasdaq_status"] == "verified")
    return manifest, {k: v[:, cols] if v.ndim == 2 else np.array(codes) if k == "codes" else v
                      for k, v in panel.items()}, actions


def add_caps(a, b):
    days = {}
    for i in a.keys() | b.keys():
        days[i] = dict(Counter(a.get(i, {})) + Counter(b.get(i, {})))
    return days


def cap_totals(days, first, end):
    total = Counter()
    for i, caps in days.items():
        if first <= i < end:
            total.update(caps)
    return dict(total)


def exposure_matrix(book, labels):
    result = np.zeros((len(book["nav"]), len(labels)))
    if book.get("industries"):
        result[:, [labels.index(label) for label in book["industries"]]] = book["industry_exposure"]
    return result


def blend(first_book, second_book, days, capital, defensive_weight):
    """Phase 10 fee convention, with independent v2 books and explicit sleeve capital."""
    books = first_book, second_book
    first, end = first_book["first"], first_book["end"]
    assert (first, end) == (second_book["first"], second_book["end"])
    weights = np.array((defensive_weight, 1 - defensive_weight))
    initial = capital * 100
    balances = initial * weights
    previous = np.column_stack([np.r_[b["initial"], b["nav"][:-1]] for b in books])
    returns = np.column_stack([b["nav"] for b in books]) / previous
    cash_fraction = np.column_stack([b["cash"] / b["nav"] for b in books])
    gross_fraction = np.column_stack([b["daily_gross"] for b in books]) / previous
    labels = tuple(sorted(set(first_book.get("industries", ())) | set(second_book.get("industries", ()))))
    exposures = [exposure_matrix(b, labels) for b in books]
    combined = np.zeros((end - first, len(labels)))
    nav, cash, gross = [], [], []
    fee_gross = 0.
    for j, i in enumerate(range(first, end)):
        transfer = 0.
        if j and days[i][:4] != days[i - 1][:4]:
            balances, transfer = portfolio_blend.transfer(balances, weights, .001)
            fee_gross += transfer
        gross.append(round(transfer + fsum(balances * gross_fraction[j])))
        balances *= returns[j]
        value = fsum(balances)
        nav.append(round(value))
        cash.append(round(fsum(balances * cash_fraction[j])))
        combined[j] = (exposures[0][j] * balances[0] + exposures[1][j] * balances[1]) / value
    cap_days = add_caps(first_book.get("etf_cap_days", {}), second_book.get("etf_cap_days", {}))
    return dict(first=first, end=end, initial=initial, nav=np.array(nav), cash=np.array(cash),
                daily_gross=np.array(gross), gross=sum(gross), idle=None, pnl={}, industries=labels, industry_exposure=combined,
                etf_cap_days=cap_days, etf_cap_hits=cap_totals(cap_days, first, end), x3=True,
                holdings=first_book.get("holdings", []), forecasts=first_book.get("forecasts", {}),
                etf_forecasts=second_book["etf_forecasts"], costs=dict(blend_transfer_cost_cents=round(.001 * fee_gross)))


def slice_book(book, days, span):
    first, end = bisect_left(days, span[0]), bisect_right(days, span[1])
    j, k = first - book["first"], end - book["first"]
    assert 0 <= j < k <= len(book["nav"]), (span, book["first"], book["end"])
    initial = int(book["nav"][j - 1]) if j else book["initial"]
    gross = book["daily_gross"][j:k]
    return dict(book, first=first, end=end, initial=initial, nav=book["nav"][j:k], cash=book["cash"][j:k],
                daily_gross=gross, gross=int(gross.sum()), pnl={}, costs={},
                industry_exposure=book["industry_exposure"][j:k], holdings=book.get("holdings", [])[j:k],
                etf_cap_hits=cap_totals(book.get("etf_cap_days", {}), first, end),
                forecasts={i: picks for i, picks in book.get("forecasts", {}).items() if first <= i < end})


class Study:
    def __init__(self):
        self.prior = Phase13Study()
        self.base = self.prior.base
        self.days = self.base.days
        self.data, self.panel, self.actions = load_compiled()
        assert tuple(map(str, self.panel["dates"])) == tuple(d.replace("-", "") for d in self.days)
        self.market = join_etfs(self.base, self.panel, self.actions)
        self.industries = industries_for(ROOT, self.base.stock.codes)
        self.codes = self.market.etf.codes
        self.macros = (*GB, *GNB, ALL) if NASDAQ in self.codes else (*GB, ALL)
        self.scores, self.cached, self.archive = {}, {}, {}
        self.legacy_case = Case(ROTATION[2], ANN)
        for row in read_rows(ROOT / "reports/phase10_multialpha/phase10_blend_summary.csv"):
            if row["key"] == LEGACY:
                self.archive[row["window"], int(row["capital"]), int(row["level"])] = row
        stock = self.base.stock
        existing = self.prior.evidence
        self.prior.evidence = accuracy.Evidence(self.days, stock.codes, self.prior.features.adjusted, stock.opened,
                                               self.base.member, self.codes, self.market.etf.adjusted,
                                               self.market.etf.opened, stock.index_close, {})
        self.prior.evidence.stock = existing.stock
        self.prior.evidence.etf5 = len(self.base.etf.codes)
        self.prior.cross = self.market
        self.prior.bond = self.codes.index(BOND)
        self.coverage = dict(self.base.coverage, etf_coverage={})
        for c, code in enumerate(self.codes):
            sessions = np.flatnonzero(self.market.etf.opened[:, c])
            self.coverage["etf_coverage"][code] = dict(rows=len(sessions), first=self.days[sessions[0]],
                                                      last=self.days[sessions[-1]], availability="trade_date_close")

    def prepare(self, span):
        end = bisect_right(self.days, span[1])
        self.prior.study.prepare(end)
        return end

    def book(self, key, span, capital=PRIMARY, level=3, clock=ANN):
        tag = key, span, capital, level, clock
        if tag not in self.cached:
            end = self.prepare(span)
            settings = make_settings("E4M", clock, level)
            stock = self.prior.study.defense[True]
            if key in self.macros:
                schedule = macro_schedule(self.market, key, end)
                result = macro_replay(self.market, span, capital, settings, key, schedule)
            elif key == LEGACY:
                result = self.legacy(span, capital, level, clock)
            else:
                assert key == BASE or key in SOFT
                unscored = {i: rank for i, rank in stock.items() if i < end and i not in self.scores}
                self.scores.update(score_map(self.base, unscored, end))
                result = defense_replay(self.market, span, capital, settings, key, stock, self.prior.study.attack[True],
                                        self.industries, self.scores)
            self.cached[tag] = result
        return self.cached[tag]

    def legacy(self, span, capital, level, clock):
        experiment = self.prior.signed_x3
        end = self.prepare(span)
        slots = experiment.schedule(ROTATION[2], end)
        codes = experiment.market.etf.codes
        schedule = {i: {self.codes.index(codes[c]): w for c, w in sleeve_weights(
            ROTATION[2], picks, False, experiment.bond).items()} for i, picks in slots.items() if i < end}
        x = defense_replay(self.market, span, capital, make_settings("E4M", clock, level), BASE,
                           self.prior.study.defense[True], schedule, self.industries, legacy_x3=True)
        e = self.book(BASE, span, capital, level, clock)
        return blend(e, x, self.days, capital, .60)

    def anchors(self):
        rows = []
        for window, level, capital in product(("IS", "W1", "OOS", "W_Bear"), (3, 4), CAPITALS):
            span = SPANS[window]
            book = self.book(BASE, span, capital, level)
            e4m = self.prior.study.run("E4M", level, ANN, window, capital)
            defense = self.prior.study.run("DEF50", level, None, window, capital)
            from research.v2.phase13_track_a import replay_defense
            dtrace = replay_defense(self.base, span, capital, make_settings("DEF50", ANN, level),
                                    self.prior.study.defense[True], {})
            phase9b = self.prior.signed_x3.run(self.legacy_case, window, capital, level)
            old = portfolio_blend.blend({"E4M": book, "XAsset": phase9b}, portfolio_blend.WEIGHTS[LEGACY], self.days)
            ph10 = self.book(LEGACY, span, capital, level)
            for k, candidate, reference in ((BASE, book, e4m), ("DEF50", dtrace, defense), (LEGACY, ph10, old)):
                assert all(np.array_equal(candidate[f], reference[f]) for f in ("nav", "cash", "gross")), (k, window, level, capital)
                archive = (self.archive.get((window, capital, level)) if k == LEGACY else
                           self.prior.stock_archive[case_id(k, level, ANN if k == BASE else None), window, capital, level])
                if archive:
                    assert int(candidate["nav"][-1]) == round(float(archive["final_nav_rmb"]) * 100)
                rows.append(dict(key=k, window=window, level=level, capital=capital, daily_max_error_cents=0,
                                 signed_final_nav_rmb=archive["final_nav_rmb"] if archive else None))
        self.cached.clear()
        return rows

    def combination(self, defense, macro, mix, span, capital=PRIMARY, level=3, clock=ANN):
        a = self.book(defense, span, int(capital * mix / 100), level, clock)
        b = self.book(macro, span, capital - int(capital * mix / 100), level, clock)
        return blend(a, b, self.days, capital, mix / 100)

    def summary(self, book, **tag):
        stats = statistics(book, self.days)
        wins, counts = self.prior.outcomes(book)
        costs = book.get("costs", {})
        cap = book.get("etf_cap_hits", {})
        return (dict(tag, **stats, **wins, final_nav_cents=int(book["nav"][-1]),
                     top_industry_max_pct=100 * float(np.max(book["industry_exposure"], initial=0.)),
                     **{f"cap_hits_{c}": cap.get(c, 0) for c in (NASDAQ, GOLD, BOND)},
                     **{k: costs.get(k) for k in ("dividend_tax_cents", "extra_tick_cents", "liquidity_cap_hits",
                                                  "blend_transfer_cost_cents")}), counts)
