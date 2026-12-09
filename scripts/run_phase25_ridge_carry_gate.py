"""Cross two complete Ridge IS checkpoints with three OOS cost gates."""

from collections import defaultdict
from copy import deepcopy
import csv
from dataclasses import dataclass, field
from datetime import date
import gzip
import hashlib
import json
from pathlib import Path
import pickle
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.offline import digest, dump, load
from research.pit.pit_dataset import writer_lock
from research.v2.frictions import SLIP_TICK, affordable, execution_price
from research.v2.phase10_factors import StockBook
from research.v2.phase25_arena import allows_swap, feature_frames, tail_preserving_horizon_returns
from research.v2.phase25_turnover_attribution import SLOTS, choose_targets
from research.v2.unified_book import STOCK, targets
from scripts import run_phase25_cost_calibration as sealed
from scripts import run_phase25_turnover_attribution as turnover

OUT = turnover.OUT / "ridge_450k_carry_gate"
CAPITAL = 450_000
CARRIES = ("ORIGINAL_COST", "UNIFORM_35BP")
GATES = (*CARRIES, "FEES_ONLY")
LABELS = dict(ORIGINAL_COST="原 COST", UNIFORM_35BP="固定 35 bp", FEES_ONLY="仅保留费用")


@dataclass
class ReplayState:
    book: StockBook
    pending: set = field(default_factory=set)
    chosen: tuple = ()
    plan: dict = field(default_factory=dict)
    decisions: list = field(default_factory=list)

    def fork(self):
        return deepcopy(self, {id(self.book.market): self.book.market, id(self.book.industries): self.book.industries})

    def fingerprint(self):
        # Hash the complete in-memory state, preserving aliased lots and distributions.
        book_state = {key: value for key, value in vars(self.book).items() if key not in ("market", "industries")}
        state = book_state, sorted(self.pending), self.chosen, self.plan, self.decisions
        return hashlib.sha256(pickle.dumps(state, protocol=5)).hexdigest()


def ridge_forecasts(market, industries, lock):
    days = market.days
    frames, _ = feature_frames(market, industries, len(days))
    frames = {day: frames[day] for day in sorted(market.month_end & frames.keys())}
    archived = load(sealed.OUT / "forecast_audit.json")["20D"][sealed.RIDGE]
    matched_days = {row["signal"] for row in archived if row["matched"]}
    matched = {i for i in frames if days[i] in matched_days}
    assert len(matched) == len(matched_days)
    labels = {(i, 20): tail_preserving_horizon_returns(market.stock, i+1, 20) for i in frames if i+21 < len(days)}
    fitted = lock["ridge"]["20D"]
    schedule = {i: fitted["is_alpha_by_signal"][days[i]] for i in frames if days[i] <= lock["last"]}
    design = sealed.monthly_designs(frames, (sealed.RIDGE,))[sealed.RIDGE]
    samples = sealed.model_samples(frames, design, labels, 20)
    forecast = sealed.causal_forecasts(design, samples, fitted["alpha"], horizon=20, alpha_by_signal=schedule)
    mapped = {sealed.RIDGE: forecast}
    audit = sealed.audit_forecasts({"20D": mapped}, market, frames, matched)
    assert audit["20D"][sealed.RIDGE] == archived
    rank, expected = sealed.replay_maps(frames, mapped, matched)
    return rank[sealed.RIDGE], expected[sealed.RIDGE], len(matched)


def select(ranks, held, prices, budget, day, gate, forecast):
    if gate != "FEES_ONLY":
        return choose_targets(ranks, held, prices, budget, day, gate, forecast)
    choices, original = choose_targets(ranks, held, prices, budget, day, "ORIGINAL_COST", forecast)
    chosen, decisions = list(choices), []
    for proposal in original:
        cost, tick = proposal["cost"], proposal["tick_cost"]
        threshold = cost-tick if cost is not None else None
        old, new = proposal["old"], proposal["new"]
        if threshold is not None:
            assert threshold > 0 and tick > 0
        passes = threshold is not None and allows_swap(forecast.get(new, np.nan), forecast.get(old, np.nan), threshold)
        assert not proposal["allowed"] or passes
        if passes and not proposal["allowed"]:
            chosen[chosen.index(old)] = new
        decisions.append(dict(proposal, allowed=passes, original_cost=cost, cost=threshold))
    return tuple(chosen), decisions


def advance(state, first, end, gate, scores, forecasts, *, observe=None):
    book, account, market = state.book, state.book.account, state.book.market
    assert first == book.first + len(book.nav)
    for session in range(first, end):
        previous = session - 1
        book.begin(session)
        if previous in scores:
            signal = scores[previous]
            ranks = sorted(signal, key=lambda code: (-signal[code], int(code)))
            budget = (book.nav[-1] if book.nav else account.initial) // SLOTS
            prices = market.close_ticks[STOCK][previous]
            state.chosen, proposals = select(ranks, book.positions, prices, budget, market.days[session],
                                             gate, forecasts.get(previous, {}))
            state.plan = {}
            for code in state.chosen:
                mark = int(prices[code])
                price = execution_price(mark, None, sell=False, mode=SLIP_TICK)
                state.plan[code] = budget, affordable(price, budget, budget//price, market.days[previous],
                                                       etf=False, transfer=True)
            state.pending = set(state.chosen) | book.positions.keys()
            account.stats["rebalance_events"] += 1
            state.decisions.append(dict(signal=market.days[previous], execution_session=market.days[session],
                                        gate=gate, proposals=proposals))
        if observe is not None:
            observe(state, session)
        if state.pending:
            targets(account, market, session, (state.pending, set()), (state.chosen, ()),
                    (book.equity(session, close=False), 0), (SLOTS, 1), state.plan)
        book.finish(session, state.pending)


def checkpoint_receipt(state, stop):
    book, account = state.book, state.book.account
    market = book.market
    stocks = market.stock.codes
    positions = []
    for code, pos in sorted(book.positions.items()):
        mark = int(market.close_ticks[STOCK][stop-1, code])
        lots = [dict(bought=date.fromordinal(lot.bought).isoformat(), shares=lot.shares, locked=lot.locked,
                     dividend_tax_bases=[dict(pay_session=payment.pay_session, paid=payment.paid,
                                              gross_cents=payment.gross_cents, deferred_tax_cents=payment.deferred_tax_cents,
                                              lot_basis_cents=basis) for payment, basis in lot.dividends.items()])
                for lot in pos.lots]
        positions.append(dict(code=stocks[code], shares=pos.shares, locked=pos.locked, close_ticks=mark,
                              market_value_cents=mark*pos.shares, lots=lots))
    return dict(full_state_sha256=state.fingerprint(), as_of=market.days[stop-1], next_session=market.days[stop],
                nav_cents=book.nav[-1], cash_cents=account.cash, virtual_cents=account.virtual.copy(),
                receivable_cents=account.receivable.copy(), positions=positions,
                pending_orders=[stocks[code] for code in sorted(state.pending)],
                targets=[stocks[code] for code in state.chosen],
                target_plan={stocks[code]: dict(budget_cents=budget, quantity=shares) for code, (budget, shares) in state.plan.items()},
                pending_distributions=sum(map(len, account.pending_cash.values())),
                pending_share_unlocks=sum(map(len, account.pending_shares.values())),
                transfer_records=len(account.recorded), settlement_records=len(account.settled_positions),
                cash_interest_state=vars(book.interest).copy(), cumulative_costs_cents=dict(account.stats),
                historical_fills=len(account.fills))


def prior_diagonals():
    prior = load(turnover.OUT / "verdict.json")
    for name, sha in prior["evidence_sha256"].items():
        assert digest(turnover.OUT / name) == sha, name
    for name, sha in prior["implementation_sha256"].items():
        assert digest(sealed.ROOT / name) == sha, name
    by_gate = defaultdict(list)
    with gzip.open(turnover.OUT / "daily_books.csv.gz", "rt", encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            if int(row["capital_rmb"]) == CAPITAL and row["model"] == sealed.RIDGE and row["mechanism"] in CARRIES:
                by_gate[row["mechanism"]].append((row["session"], int(row["prior_nav_cents"]),
                                                   int(row["nav_cents"]), int(row["gross_cents"])))
    assert set(by_gate) == set(CARRIES)
    return prior, by_gate


def daily_rows(book, days):
    prior = [book.account.initial, *book.nav[:-1]]
    return list(zip(days[book.first:book.first+len(book.nav)], prior, book.nav, book.daily_gross, strict=True))


def effects(rows):
    indexed = {(r["carry"], r["gate"]): r["OOS"]["net_return_pct"] for r in rows}
    orig, uni = CARRIES
    across = {gate: indexed[orig, gate] - indexed[uni, gate] for gate in GATES}
    within = {carry: {gate: indexed[carry, gate] - indexed[carry, orig] for gate in GATES if gate != orig}
              for carry in CARRIES}
    carry_part = (across[orig] + across[uni])/2
    gate_part = -(within[orig][uni] + within[uni][uni])/2
    diagonal = indexed[orig, orig] - indexed[uni, uni]
    assert np.isclose(diagonal, carry_part + gate_part)
    return dict(original_minus_uniform_carry_pp=across, gate_minus_original_with_fixed_carry_pp=within,
                symmetric_diagonal_decomposition_pp=dict(carry=carry_part, gate=gate_part, total=diagonal),
                carry_by_gate_interaction_pp=across[orig]-across[uni])


def report(result):
    lines = ["# Phase 25 · 45 万元 Ridge 带仓与门槛交叉回放", "",
             "沿用封存的 20D 排名、因果预期优势与 `retain=5`。各分支从对应的 IS 最后一日收盘账本复制，"
             "延续全部现金、持仓批次、税费、应收、订单目标和未完成订单。逐分重建并核对两份 IS 前缀与两个原对角路径。"
             "OOS 净收益以各自的 IS 末权益为起点。", "",
             "仅保留费用的门槛从原估计扣除双边各一跳的金额，保留原费率和原估计成交金额。"
             "所有分支使用相同的下一开盘撮合、费用、实际模拟滑点、容量限制与订单重试。", "",
             "## IS 收盘账本", "",
             "| 带仓来源 | 日期 | 权益元 | 现金元 | 应收元 | 持仓（股） | 未完成订单 |",
             "|---|---|---:|---:|---:|---|---|"]
    for name, receipt in result["checkpoints"].items():
        holdings = "、".join(f"{r['code']}（{r['shares']:,}）" for r in receipt["positions"])
        pending = "、".join(receipt["pending_orders"]) or "—"
        lines.append(f"| {LABELS[name]} | {receipt['as_of']} | {receipt['nav_cents']/100:,.2f} | {receipt['cash_cents']/100:,.2f} | "
                     f"{sum(receipt['receivable_cents'])/100:,.2f} | {holdings} | {pending} |")
    lines += ["", "## OOS 六组对照", "",
              "| IS 带仓 | OOS 门槛 | OOS 净收益 % | 年化 % | 最大回撤 % | Calmar | 年化单边换手 % | 建议 / 放行 |",
              "|---|---|---:|---:|---:|---:|---:|---:|"]
    for run in result["runs"]:
        row = run["OOS"]
        lines.append(f"| {LABELS[run['carry']]} | {LABELS[run['gate']]} | {row['net_return_pct']:.2f} | {row['cagr_pct']:.2f} | "
                     f"{row['max_dd_pct']:.2f} | {row['calmar']:.3f} | {row['ann_oneway_turnover_pct_true']:.2f} | "
                     f"{row['proposed_swaps']} / {row['allowed_swaps']} |")
    key = result["effects"]
    across, within = key["original_minus_uniform_carry_pp"], key["gate_minus_original_with_fixed_carry_pp"]
    decomp = key["symmetric_diagonal_decomposition_pp"]
    lines += ["", "## 带仓与门槛差值", "",
              "在同一 OOS 门槛下，从固定 35 bp 的 IS 账本换成原 COST 的 IS 账本，净收益差分别为 "
              + "、".join(f"{LABELS[gate]} {delta:+.2f} pp" for gate, delta in across.items()) + "。", "",
              "在同一 IS 起点下，相对原 COST 门槛的净收益差如下。", ""]
    for carry, values in within.items():
        lines.append(f"- {LABELS[carry]} 带仓下，固定 35 bp {values['UNIFORM_35BP']:+.2f} pp，"
                     f"仅保留费用 {values['FEES_ONLY']:+.2f} pp。")
    lines += ["", f"原版对角相差 {decomp['total']:+.3f} pp，按先换起点、先换门槛两个顺序取平均，"
              f"带仓份额为 {decomp['carry']:+.3f} pp，门槛份额为 {decomp['gate']:+.3f} pp。"
              f"对角所涉及两个门槛的带仓效果差为 {key['carry_by_gate_interaction_pp']:+.2f} pp。"
              "带仓效果包含 IS 末的仓位、现金和账本状态。这是历史路径差值。", "",
              "[IS 账本回执](checkpoints.json) · [六组逐日账本](oos_daily_books.csv.gz) · [逐笔门槛判定](oos_swap_decisions.csv) · [结果](verdict.json)", ""]
    return "\n".join(lines)


def run():
    require_runtime_guard()
    protected_paths = [p for p in sealed.OUT.rglob("*") if p.is_file() and not p.is_relative_to(OUT)]
    before = {path: digest(path) for path in protected_paths}
    with forbid_http() as audit:
        paths, days, lock, lock_sha = turnover.bound_inputs()
        prior, diagonals = prior_diagonals()
        assert prior["source_is_lock_sha256"] == lock_sha
        market, _, _, _, industries, _ = sealed.baseline_context(sealed.ROOT, paths, days)
        scores, forecasts, matched = ridge_forecasts(market, industries, lock)
        _, stop = sealed.windows(days, sealed.PERIODS["IS"])
        first_oos, end = sealed.windows(days, sealed.PERIODS["OOS"])
        assert stop == first_oos and days[stop-1] == lock["last"]
        rows, snapshots, daily, proposals = [], {}, [], []
        for carry in CARRIES:
            prefix = ReplayState(StockBook(market, sealed.SPANS["W1"], CAPITAL, 3, detail=True, industries=industries))
            advance(prefix, prefix.book.first, stop, carry, scores, forecasts)
            assert daily_rows(prefix.book, days) == diagonals[carry][:stop-prefix.book.first]
            receipt = checkpoint_receipt(prefix, stop)
            snapshots[carry] = receipt
            print(f"Verified {carry} IS checkpoint and sealed cent-level prefix", flush=True)
            for gate in GATES:
                branch = prefix.fork()
                assert branch.fingerprint() == receipt["full_state_sha256"]
                assert branch.book.account is not prefix.book.account
                advance(branch, stop, end, gate, scores, forecasts)
                assert prefix.fingerprint() == receipt["full_state_sha256"]
                trajectory = daily_rows(branch.book, days)
                if gate == carry:
                    assert trajectory == diagonals[carry]
                book = branch.book.result()
                oos = sealed.summary(sealed.book_window(book, days, sealed.PERIODS["OOS"]), days)
                assert trajectory[stop-branch.book.first][1] == receipt["nav_cents"]
                decisions = [d for d in branch.decisions if d["execution_session"] >= days[stop]]
                oos.update(proposed_swaps=sum(len(d["proposals"]) for d in decisions),
                           allowed_swaps=sum(r["allowed"] for d in decisions for r in d["proposals"]))
                rows.append(dict(carry=carry, gate=gate, checkpoint_sha256=receipt["full_state_sha256"], OOS=oos))
                daily.extend((carry, gate, *row) for row in trajectory[stop-branch.book.first:])
                for decision in decisions:
                    for p in decision["proposals"]:
                        proposals.append((carry, gate, decision["signal"], decision["execution_session"],
                                          market.stock.codes[p["old"]], market.stock.codes[p["new"]], int(p["allowed"]),
                                          sealed.bp(p["advantage"]), sealed.bp(p["cost"]), sealed.bp(p["tick_cost"]),
                                          sealed.bp(p.get("original_cost", p["cost"]) if gate != "UNIFORM_35BP" else None)))
        assert audit["market_http_requests"] == 0 and before == {path: digest(path) for path in protected_paths}
        assert sealed.protected_hashes() == lock["binding"]["protected_sha256"]
        result = dict(capital_rmb=CAPITAL, model=sealed.RIDGE, market_http_requests=0, source_is_lock_sha256=lock_sha,
                      preserved_files=len(before), matched_forecast_months=matched, verified_is_prefixes=2,
                      verified_full_diagonals=2, prior_result_sha256=digest(turnover.OUT / "verdict.json"),
                      coverage=market.coverage, implementation_sha256=digest(Path(__file__)),
                      checkpoints=snapshots, runs=rows, effects=effects(rows))
        dump(OUT / "checkpoints.json", snapshots)
        with gzip.open(OUT / "oos_daily_books.csv.gz", "wt", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("is_carry", "oos_gate", "session", "prior_nav_cents", "nav_cents", "gross_cents"))
            writer.writerows(daily)
        with (OUT / "oos_swap_decisions.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("is_carry", "oos_gate", "signal", "execution_session", "old", "new", "allowed",
                             "advantage_bp", "gate_bp", "original_tick_bp", "original_gate_bp"))
            writer.writerows(proposals)
        (OUT / "report.md").write_text(report(result), encoding="utf-8", newline="\n")
        evidence = ("report.md", "checkpoints.json", "oos_daily_books.csv.gz", "oos_swap_decisions.csv")
        result["evidence_sha256"] = {name: digest(OUT / name) for name in evidence}
        dump(OUT / "verdict.json", result)
        print(json.dumps(dict(market_http_requests=0, runs=len(rows), preserved_files=len(before), verified_full_diagonals=2)))


if __name__ == "__main__":
    with writer_lock(OUT):
        run()
