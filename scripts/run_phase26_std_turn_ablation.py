"""Lock and run the Phase 26 historical turnover dispersion ablation offline."""

import argparse
from collections import defaultdict
import csv
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.factor_court import mean
from core.integrity import require_runtime_guard, verify_frozen_locks
from research.lake.offline import digest, dump, load
from research.v2.phase10_factors import StockBook
from research.v2.phase20_extremes_resonance import windows
from research.v2.phase20_satellite import CAPITALS, baseline_context, book_window, summary
from research.v2.phase25_arena import EXISTING, HORIZON, feature_frames, feature_matrix, tail_preserving_horizon_returns
from research.v2.phase25_cost_calibration import causal_forecasts
from research.v2.phase26_std_turn import (CONTROL_FIELDS, FEATURE, MIN_OBSERVATIONS, STRATA, WINDOW, annual_log_difference,
                                          factor_section, mc_summary, paired_blocks, shuffle_groups, shuffled_designs,
                                          turnover_std)
from research.v2.signed_baselines import signed_inputs
from research.v2.unified_book import STOCK
from scripts import run_phase25_cost_calibration as sealed
from scripts import run_phase25_turnover_attribution as turnover
from scripts.run_phase25_ridge_carry_gate import ReplayState, advance, checkpoint_receipt, daily_rows

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports/phase26_std_turn_ablation"
W1 = ("2016-01-04", "2026-11-20")
IS = ("2016-01-04", "2023-01-20")
OOS = ("2023-01-30", "2026-11-20")
PRIMARY = 450_000
ALPHA = .05
BLOCK, BLOCK_DRAWS, BLOCK_SEED = 20, 49_999, 260120
MECH_DRAWS, MECH_SEED = 199, 260121
ARMS = ("A", "B")
GATES = ("NO_GATE", "ORIGINAL_COST")
METRICS = ("net_return_pct", "max_dd_pct", "calmar", "period_oneway_turnover_pct", "ann_oneway_turnover_pct_true")
PROTOCOL = dict(
    scope="P0, historical holdout already seen, PIT300_ex688 signed session clock",
    windows=dict(warmup_and_replay=W1, IS=IS, OOS=OOS), capitals=CAPITALS, primary_capital=PRIMARY,
    features=dict(A=EXISTING, B=(*EXISTING, FEATURE), window=WINDOW, ddof=1, minimum=MIN_OBSERVATIONS,
                  source="turnover_rate_f, [t-20,t-1], open and finite nonnegative. Count explicit and inferred suspensions apart from open gaps",
                  eligibility="sealed monthly ValueDiv-eligible PIT names with neutral rank for missing new values"),
    labels=dict(horizon=HORIZON, entry="next open", training="strictly elapsed horizon and available_session < signal. Exclude window_end_mark",
                court="window-local tail-preserving labels, ranks and quintile assignments fixed before labels"),
    court=dict(controls=CONTROL_FIELDS, weights="equal stocks within month, equal month weights", residual="OLS of raw rank on control ranks and intercept",
               direction="sign of mean IS residual Rank IC, used only to orient the subsequent court diagnostic"),
    model="sealed calibrated 20D Ridge with identical causal expanding samples and the signed A alpha schedule for both arms",
    replay=dict(slots=3, retain=5, primary=GATES[0], diagnostic=GATES[1],
                start="fork the full A NO_GATE IS close ledger for both arms and both gates using the sealed shared order calendar"),
    inference=dict(primary="242/T * summed daily B minus A log returns after execution costs", alpha=ALPHA,
                   paired=dict(block=BLOCK, draws=BLOCK_DRAWS, seed=BLOCK_SEED, alternative="positive"),
                   mechanism=dict(draws=MECH_DRAWS, seed=MECH_SEED, alternative="positive", strata=STRATA,
                                  shuffle="per signal month, within size quintile × within-size mean turnover quintile. Shuffle observed new ranks, refit B and replay from the A checkpoint"),
                   verdict="A hard veto gives FAIL. With no veto, both primary one-sided p values < 0.05 give PASS. Other results give INSUFFICIENT"),
)


def binding(paths):
    source = {key: digest(paths[key] / name) for key, name in
              zip(("PIT300", "ETF5", "ETF9"), (sealed.CN300_MANIFEST, sealed.ETF5_MANIFEST, sealed.ETF9_MANIFEST), strict=True)}
    old = load(sealed.OUT / "is_lock.json")
    cost = load(sealed.OUT / "verdict.json")
    rotation = load(turnover.OUT / "verdict.json")
    if source != old["binding"]["source_sha256"] or (old["first"], old["last"]) != IS:
        raise ValueError("The sealed Ridge data or IS window differs")
    if digest(sealed.OUT / "is_lock.json") != cost["is_lock_sha256"] or cost["is_lock_sha256"] != rotation["source_is_lock_sha256"]:
        raise ValueError("The sealed Ridge publication identity differs")
    for directory, receipt in ((sealed.OUT, cost), (turnover.OUT, rotation)):
        for name, sha in receipt["evidence_sha256"].items():
            if digest(directory / name) != sha:
                raise ValueError(f"Historical evidence differs: {directory / name}")
    files = (
        "core/calendar.py", "core/factor_court.py", "core/integrity.py", "core/research_ledger.py", "engine_integrity.json",
        "research/lake/build.py", "research/pit/pit_dataset.py", "research/v2/inputs.py", "research/v2/frictions.py", "research/v2/factors.py",
        "research/v2/phase10_factors.py", "research/v2/phase13_study.py", "research/v2/phase14_books.py",
        "research/v2/phase20_extremes_resonance.py", "research/v2/phase20_satellite.py",
        "research/v2/phase25_arena.py", "research/v2/phase25_cost_calibration.py", "research/v2/phase25_turnover_attribution.py",
        "research/v2/phase25a_zero_http_audit.py", "research/v2/phase26_std_turn.py", "research/v2/signed_baselines.py",
        "research/v2/unified_book.py", "research/v2/eligibility.py", "scripts/run_phase25_cost_calibration.py", "scripts/run_phase25_turnover_attribution.py",
        "scripts/run_phase25_ridge_carry_gate.py", "scripts/run_phase26_std_turn_ablation.py", "tests/test_phase26_std_turn.py",
    )
    published = ("is_lock.json", "verdict.json", "forecast_audit.json", "daily_books.csv.gz")
    return dict(protocol=json.loads(json.dumps(PROTOCOL)), compiled_manifests=source, index_sha256=digest(ROOT / "data/index.csv"),
                code_sha256={name: digest(ROOT / name) for name in files}, frozen_sha256=verify_frozen_locks(ROOT, exact_lock_bytes=True),
                baseline_sha256={**{f"cost/{name}": digest(sealed.OUT / name) for name in published},
                                 **{f"turnover/{name}": digest(turnover.OUT / name) for name in ("verdict.json", "daily_books.csv.gz")}},
                ridge_alpha=old["ridge"]["20D"]["alpha"], is_alpha_schedule=old["ridge"]["20D"]["is_alpha_by_signal"],
                python=sys.version.split()[0], numpy=np.__version__)


def truncate_market(market, end):
    """Restrict every array consumed by feature_frames to the actual IS prefix."""
    tape = market.stock
    panel = {k: v[:end] if isinstance(v, np.ndarray) and v.ndim and len(v) == len(tape.days) else v
             for k, v in tape.panel.items()}
    stock = SimpleNamespace(**(vars(tape) | dict(panel=panel, days=tape.days[:end], opened=tape.opened[:end],
                                                  index_close=tape.index_close[:end])))
    return SimpleNamespace(stock=stock, days=market.days[:end], member=market.member[:end], weeks=market.weeks,
                           month_end=market.month_end)


def frame_inputs(market, industries):
    end = len(market.days)
    all_frames, _ = feature_frames(market, industries, end)
    frames = {i: all_frames[i] for i in sorted(market.month_end & all_frames.keys())}
    panel = market.stock.panel
    suspended = panel["is_full_suspended"] | panel["is_inferred_suspended"]
    coverage = {}
    for i, (names, fields) in frames.items():
        if i < WINDOW:
            fields[FEATURE] = np.full(len(names), np.nan)
            continue
        fields[FEATURE], counts = turnover_std(panel["turnover_rate_f"], market.stock.opened, suspended, i, names)
        eligible = np.isfinite(fields["ValueDiv_v2"])
        coverage[i] = {k: int(v[eligible].sum()) for k, v in counts.items()} | {
            "eligible": int(eligible.sum()), "neutral_feature": int((eligible & ~np.isfinite(fields[FEATURE])).sum())}
    return frames, coverage


def labels_for(frames, tape, end):
    return {(i, HORIZON): tail_preserving_horizon_returns(tape, i + 1, HORIZON, end=end)
            for i in frames if i + 1 + HORIZON < end}


def model_inputs(frames, labels):
    a, b = {}, {}
    for i, (_, fields) in frames.items():
        x = feature_matrix(fields, EXISTING)
        x[~np.isfinite(fields["ValueDiv_v2"])] = np.nan
        a[i] = x
        b[i] = np.column_stack((x, feature_matrix(fields, (FEATURE,))))
    samples_a = sealed.model_samples(frames, a, labels, HORIZON)
    samples_b = {i: (b[i], y, available) for i, (_, y, available) in samples_a.items()}
    return dict(A=a, B=b), dict(A=samples_a, B=samples_b)


def fitted_arms(designs, samples, lock, days):
    schedule = {i: lock["is_alpha_schedule"][days[i]] for i in designs["A"] if days[i] <= IS[1]}
    alpha = lock["ridge_alpha"]
    arms = {arm: causal_forecasts(designs[arm], samples[arm], alpha, horizon=HORIZON, alpha_by_signal=schedule)
            for arm in ARMS}
    if arms["A"].keys() != arms["B"].keys():
        raise ValueError("Engineering veto: the arms have different forecast calendars")
    for i, a in arms["A"].items():
        b = arms["B"][i]
        audit = ("train_rows", "train_months", "train_last_available", "calibration_rows", "calibration_months",
                 "calibration_last_available", "alpha")
        if (not np.array_equal(np.isfinite(a.raw), np.isfinite(b.raw)) or
                any(getattr(a, k) != getattr(b, k) for k in audit) or
                any(k is not None and k >= i for k in (a.train_last_available, a.calibration_last_available))):
            raise ValueError(f"Engineering veto: sample, universe or availability differs at {days[i]}")
    return arms, schedule


def check_prefix(old_frames, frames, old_arms, arms):
    for i, (names, fields) in old_frames.items():
        if names.tobytes() != frames[i][0].tobytes() or fields[FEATURE].tobytes() != frames[i][1][FEATURE].tobytes():
            raise ValueError(f"Engineering veto: future rows changed an IS feature or pool at session {i}")
    for arm in ARMS:
        for i, a in old_arms[arm].items():
            b = arms[arm][i]
            if a.raw.tobytes() != b.raw.tobytes() or a.score.tobytes() != b.score.tobytes() or a.gamma != b.gamma:
                raise ValueError(f"Engineering veto: future rows changed {arm} IS forecast at session {i}")


def court(frames, labels, days, span):
    rows = []
    for i, (names, fields) in frames.items():
        label = labels.get((i, HORIZON))
        if span[0] <= days[i] <= span[1] and label is not None:
            rows.append(dict(signal=days[i], **factor_section(fields, label.returns[names])))
    return rows


def court_summary(rows):
    keys = ("ic", "residual_ic", "q1_pct", "q2_pct", "q3_pct", "q4_pct", "q5_pct", "pool_pct", "q5_vs_pool_pp")
    return {k: mean([r[k] for r in rows]) for k in keys} | {
        "months": len(rows), "labelled": sum(r["labelled"] for r in rows), "residual_labelled": sum(r["residual_labelled"] for r in rows)}


def trade_signature(fills, days, start):
    mapped = defaultdict(list)
    for f in fills:
        if f["day"] >= days[start]:
            mapped[f["day"]].append((f["code"], f["sell"], f["shares"], f["price"], f["settlement"]))
    return {k: tuple(v) for k, v in mapped.items()}


def replay_detail(carry, first, end, gate, rank, expected):
    state = carry.fork()
    if state.fingerprint() != carry.fingerprint():
        raise ValueError("Engineering veto: the initial ledger clone differs")
    market, industries = state.book.market, state.book.industries
    targets, orders, banks = {}, {}, []

    def observe(ledger, session):
        if session - 1 in rank:
            targets[session] = tuple(sorted(ledger.chosen))
        positions = ledger.book.positions
        orders[session] = tuple((c, ledger.plan.get(c, (0, 0))[1],
                                 positions[c].shares if c in positions else 0, positions[c].locked if c in positions else 0)
                                for c in sorted(ledger.pending))

    for session in range(first, end):
        advance(state, session, session + 1, gate, rank, expected, observe=observe)
        marks = market.close_ticks[STOCK][session]
        banks.append(100 * sum(int(marks[c]) * p.shares for c, p in state.book.positions.items() if industries[c] == "银行")
                     / state.book.nav[-1])
    book = state.book.result()
    metrics = summary(book_window(book, market.days, OOS), market.days)
    proposals = [r for d in state.decisions if OOS[0] <= d["execution_session"] <= OOS[1] for r in d["proposals"]]
    return state, dict(metrics={k: metrics[k] for k in METRICS} | {"bank_nav_weight_pct": float(np.mean(banks)),
                       "bank_peak_nav_weight_pct": max(banks), "swaps_proposed": len(proposals),
                       "swaps_allowed": sum(r["allowed"] for r in proposals)}, targets=targets, orders=orders,
                       fills=trade_signature(book["fills"], market.days, first), banks=banks)


def funnel(rank, details, days, first, end):
    a, b = (details[arm] for arm in ARMS)
    starts = [i + 1 for i in rank["A"] if first <= i + 1 < end]
    rows = []
    for start, stop in zip(starts, [*starts[1:], end], strict=True):
        ranks = [tuple(sorted(rank[arm][start - 1], key=lambda c: (-rank[arm][start - 1][c], int(c)))) for arm in ARMS]
        orders = sum(a["orders"][i] != b["orders"][i] for i in range(start, stop))
        fills = sum(a["fills"].get(days[i], ()) != b["fills"].get(days[i], ()) for i in range(start, stop))
        rows.append(dict(signal=days[start-1], opening=days[start], rank=ranks[0] != ranks[1], top5=ranks[0][:5] != ranks[1][:5],
                         target=a["targets"][start] != b["targets"][start], order_days=orders, fill_days=fills))
    totals = dict(months=len(rows), rank=sum(r["rank"] for r in rows), top5=sum(r["top5"] for r in rows),
                  target=sum(r["target"] for r in rows), order_months=sum(r["order_days"] > 0 for r in rows),
                  fill_months=sum(r["fill_days"] > 0 for r in rows),
                  order_days=sum(a["orders"][i] != b["orders"][i] for i in range(first, end)),
                  fill_days=sum(a["fills"].get(days[i], ()) != b["fills"].get(days[i], ()) for i in range(first, end)))
    chain = rows
    for key in ("rank", "target", "order_days", "fill_days"):
        chain = [r for r in chain if r[key]]
        totals[f"nested_{key}"] = len(chain)
    return totals, rows


def equity_path(state, first):
    return np.asarray(state.book.nav[first - state.book.first - 1:])


def mechanism_placebo(frames, designs, samples, schedule, matched, carry, reference, first, end, alpha):
    rng = np.random.default_rng(MECH_SEED)
    groups = {i: shuffle_groups(fields) for i, (_, fields) in frames.items()}
    outcomes = []
    for draw in range(MECH_DRAWS):
        synthetic = shuffled_designs(designs, groups, rng)
        placebo = {i: (synthetic[i], y, available) for i, (_, y, available) in samples.items()}
        fitted = causal_forecasts(synthetic, placebo, alpha, horizon=HORIZON, alpha_by_signal=schedule)
        rank = {}
        for i in sorted(matched):
            names = frames[i][0]
            score = fitted[i].raw
            keep = np.isfinite(score)
            rank[i] = dict(zip(names[keep], score[keep], strict=True))
        result = {"draw": draw + 1}
        for capital, initial in carry.items():
            state = initial.fork()
            advance(state, first, end, "NO_GATE", rank, {})
            result[str(capital)] = annual_log_difference(reference[capital], equity_path(state, first))
        outcomes.append(result)
        if (draw + 1) % 25 == 0 or draw + 1 == MECH_DRAWS:
            print(f"机制安慰剂已完成 {draw + 1}/{MECH_DRAWS} 次双资金档回放", flush=True)
    return outcomes, sum(len(g) for g in groups.values()), sum(len(ix) for g in groups.values() for ix in g)


def evaluate(out, paths, days, lock):
    first, end = windows(days, OOS)
    is_first, cut = windows(days, IS)
    if (days[first], days[end - 1], end - first, days[is_first], days[cut - 1], cut) != (
            *OOS, 926, *IS, first):
        raise ValueError("Engineering veto: historical sessions differ from the locked boundaries")
    market, _, _, _, industries, _ = baseline_context(ROOT, paths, days)
    prefix = truncate_market(market, cut)
    is_frames, is_coverage = frame_inputs(prefix, industries)
    is_labels = labels_for(is_frames, market.stock, cut)
    is_rows = court(is_frames, is_labels, days, IS)
    is_court = court_summary(is_rows)
    ic = is_court["residual_ic"]
    direction = int(np.sign(ic)) if ic is not None else 0
    is_designs, is_samples = model_inputs(is_frames, is_labels)
    is_forecasts, _ = fitted_arms(is_designs, is_samples, lock, days)
    dump(out / "is_court.json", dict(summary=is_court, residual_direction=direction, rows=is_rows,
                                     coverage=window_coverage(is_coverage, days, IS)))
    with (out / ".oos_started").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(digest(out / "is_lock.json") + "\n")
    print("IS 方向已记录，开始签发窗口前缀对账和双臂回放", flush=True)

    frames, coverage = frame_inputs(market, industries)
    labels = labels_for(frames, market.stock, end)
    designs, samples = model_inputs(frames, labels)
    forecasts, schedule = fitted_arms(designs, samples, lock, days)
    check_prefix(is_frames, frames, is_forecasts, forecasts)
    archive = load(sealed.OUT / "forecast_audit.json")["20D"][sealed.RIDGE]
    matched_days = {r["signal"] for r in archive if r["matched"]}
    matched = {i for i in frames if days[i] in matched_days}
    if len(matched) != len(matched_days) or any(not matched <= rows.keys() for rows in forecasts.values()):
        raise ValueError("Engineering veto: the sealed decision months could not be recovered")
    rank, expected = sealed.replay_maps(frames, forecasts, matched)
    signed_books, _ = turnover.read_signed_books()
    accounts, paired, receipts, carries, reference, daily, funnel_rows = {}, {}, {}, {}, {}, [], []
    for capital in CAPITALS:
        carry = ReplayState(StockBook(market, W1, capital, 3, detail=True, industries=industries))
        advance(carry, carry.book.first, first, "NO_GATE", rank["A"], expected["A"])
        receipts[str(capital)] = checkpoint_receipt(carry, first)
        carries[capital] = carry
        accounts[str(capital)] = {}
        for gate in GATES:
            states, details = {}, {}
            for arm in ARMS:
                states[arm], details[arm] = replay_detail(carry, first, end, gate, rank[arm], expected[arm])
                path = equity_path(states[arm], first)
                start = first - states[arm].book.first
                for j, day in enumerate(days[first:end]):
                    daily.append((capital, gate, arm, day, int(path[j]), int(path[j+1]), states[arm].book.daily_gross[start+j],
                                  details[arm]["banks"][j], len(details[arm]["fills"].get(day, ()))))
            funnel_stats, months = funnel(rank, details, days, first, end)
            funnel_rows.extend(dict(row, capital=capital, gate=gate) for row in months)
            a, b = (equity_path(states[arm], first) for arm in ARMS)
            delta = annual_log_difference(a, b)
            accounts[str(capital)][gate] = dict(delta_g=delta, arms={arm: details[arm]["metrics"] for arm in ARMS}, funnel=funnel_stats)
            if gate == "NO_GATE":
                if daily_rows(states["A"].book, days) != signed_books[capital, sealed.RIDGE]:
                    raise ValueError(f"Engineering veto: {capital} baseline NAV or gross differs from signed 20D NO_GATE")
                reference[capital] = a
                paired[str(capital)] = paired_blocks(a, b, block=BLOCK, draws=BLOCK_DRAWS, seed=BLOCK_SEED, alpha=ALPHA)

    print("两档 A 已逐日核对，开始 199 次同月分层随机化重训和回放", flush=True)
    draws, n_groups, shuffled_rows = mechanism_placebo(frames, designs["B"], samples["B"], schedule, matched, carries, reference,
                                                     first, end, lock["ridge_alpha"])
    mechanism = {str(c): mc_summary(accounts[str(c)]["NO_GATE"]["delta_g"], np.array([d[str(c)] for d in draws])) for c in CAPITALS}
    primary = accounts[str(PRIMARY)]["NO_GATE"]
    p1, p2 = paired[str(PRIMARY)]["p_upper"], mechanism[str(PRIMARY)]["p_upper"]
    if not primary["funnel"]["fill_days"] or primary["delta_g"] <= 0:
        verdict = "FAIL"
        reason = "主比较未产生不同成交。" if not primary["funnel"]["fill_days"] else "45 万档 NO_GATE 的费后 Δg 小于或等于零。"
    elif max(p1, p2) >= ALPHA:
        verdict, reason = "INSUFFICIENT", "主比较有正增量，但两项安慰剂未同时通过 0.05。"
    else:
        verdict, reason = "PASS", "主比较有不同成交和正增量，且两项安慰剂均通过 0.05。"
    oos_rows = court(frames, labels, days, OOS)
    oos_court = court_summary(oos_rows)
    if oos_court["residual_ic"] is not None:
        oos_court["is_oriented_residual_ic"] = direction * oos_court["residual_ic"] if direction else None
    dump(out / "oos_court.json", dict(summary=oos_court, rows=oos_rows))
    dump(out / "checkpoints.json", receipts)
    write_table(out / "mechanism_draws.csv", draws)
    write_table(out / "funnel.csv", funnel_rows)
    with (out / "oos_daily_books.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("capital", "gate", "arm", "session", "prior_nav_cents", "nav_cents", "gross_cents", "bank_pct", "fills"))
        writer.writerows(daily)
    return dict(verdict=verdict, reason=reason, is_court=is_court, oos_court=oos_court, residual_direction=direction,
                is_coverage=window_coverage(is_coverage, days, IS), oos_coverage=window_coverage(coverage, days, OOS),
                arms=accounts, paired=paired, mechanism=mechanism, mechanism_groups=n_groups, shuffled_rows=shuffled_rows,
                market_coverage=market.coverage, is_sessions=first-is_first, oos_sessions=end-first, matched_signals=len(matched),
                prefix_feature_months=len(is_frames), prefix_forecast_months=len(is_forecasts["A"]))


def window_coverage(coverage, days, span):
    rows = [row for i, row in coverage.items() if span[0] <= days[i] <= span[1]]
    return {key: sum(row[key] for row in rows) for key in rows[0]}


def write_table(path, rows):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def decision_report(result, lock):
    if "error" in result:
        return f"# P0 换手率波动增量\n\n**FAIL**。{result['error']}\n\n[事前锁定配置](is_lock.json)\n"
    lines = ["# P0 换手率波动增量", "", f"**{result['verdict']}**。{result['reason']}", "",
             "历史留出在立项前已看过。此处裁决适用于同一历史回放。",
             f"IS {IS[0]} 至 {IS[1]}（{result['is_sessions']} 会话），历史留出 {OOS[0]} 至 {OOS[1]}（{result['oos_sessions']} 会话）。",
             f"使用签发的 PIT300_ex688 月频资格和 {result['matched_signals']} 个已登记成交信号。A 为现有 11 列，B 增加一列；"
             f"两臂使用相同的扩展训练、成熟标签和 α 日程，留出期 α={lock['ridge_alpha']:g}。",
             "主比较使用三槽 `NO_GATE`、前五留仓缓冲和原费后 L3 次日开盘撮合。两臂由同一 A 账本的 2023-01-20 收盘状态分叉。",
             "`ORIGINAL_COST` 也从同一快照启动，用于观察成本门槛的传导。", "",
             "## PIT 与因子法庭", "",
             "`TURNOVER_STD_20D` 是 t−20 到 t−1 的 20 个交易会话代理，论文的自然月口径按月划界，两者的窗口长度和边界可不同。"
             "开放且有效的自由流通换手至少 15 条，标准差分母为 n−1。已记录停牌和开市缺失分别计数，缺失特征进入 Ridge 中性秩。",
             "使用 20 日含受限退出尾部的标签，五分位按原始波动由低至高。池基准为同月所有可用标签的原资格股等权。"
             "残差使用当期波动秩对平均换手秩、异常换手秩、ILLIQ 秩和流通市值秩作截面回归，截面拟合时仅依赖特征。",
             f"IS 残差 Rank IC 方向为 {result['residual_direction']:+d}，仅用于解释留出期残差 IC。",
             "", "| 窗口 | 月数 | 原始 Rank IC | 残差 Rank IC | Q1 % | Q2 % | Q3 % | Q4 % | Q5 % | 池 % | Q5−池 pp |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name in ("is", "oos"):
        row = result[f"{name}_court"]
        vals = [f"{row[k]:.4f}" if row[k] is not None else "—" for k in
                ("ic", "residual_ic", "q1_pct", "q2_pct", "q3_pct", "q4_pct", "q5_pct", "pool_pct", "q5_vs_pool_pp")]
        lines.append(f"| {name.upper()} | {row['months']} | " + " | ".join(vals) + " |")
    for name in ("is", "oos"):
        c = result[f"{name}_coverage"]
        lines += ["", f"{name.upper()} 资格股次 {c['eligible']:,}，中性秩 {c['neutral_feature']:,}。20 日窗内累计停牌 "
                  f"{c['suspended']:,}、开市缺失或无效值 {c['missing_on_open']:,}、上市有效期外 {c['outside_lifetime']:,}。"]
    lines += ["", f"保留 {result['prefix_feature_months']} 个月的真实 IS 前缀，追加留出数据后特征逐字节一致。"
              f"两臂各 {result['prefix_forecast_months']} 个 IS 预测截面保持一致。", "", "## 费后账户与传导", "",
              "银行权重按每日银行持仓市值除以账户净值（含现金与应收）后取均值。单边换手为年化值。", "",
              "| 资金 | 路径 | 臂 | 净收益 % | 最大回撤 % | Calmar | 单边换手 % | 银行权重 % | Δg pp/年 |",
              "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for capital, gates in result["arms"].items():
        for gate, values in gates.items():
            for arm, a in values["arms"].items():
                vals = [a[k] for k in ("net_return_pct", "max_dd_pct", "calmar", "ann_oneway_turnover_pct_true", "bank_nav_weight_pct")]
                delta = f"{100*values['delta_g']:+.4f}" if arm == "B" else "—"
                lines.append(f"| {capital} | {gate} | {arm} | " + " | ".join(f"{v:.3f}" for v in vals) + f" | {delta} |")
    lines += ["", "| 资金 | 路径 | 比较月数 | 排序变化月 | 前五变化月 | 三槽名单变化月 | 订单变化日 | 成交变化日 | 门槛放行 A/B |",
              "| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for capital, gates in result["arms"].items():
        for gate, values in gates.items():
            f = values["funnel"]
            vals = [f[k] for k in ("months", "rank", "top5", "target", "order_days", "fill_days")]
            pass_rates = [f"{a['swaps_allowed']}/{a['swaps_proposed']}" for a in values["arms"].values()]
            lines.append(f"| {capital} | {gate} | " + " | ".join(map(str, vals)) + f" | {' · '.join(pass_rates)} |")
    f = result["arms"][str(PRIMARY)]["NO_GATE"]["funnel"]
    lines += ["", f"45 万档按同一持有月逐层相交，排序 → 三槽 → 订单 → 成交依次有 "
              f"{f['nested_rank']} → {f['nested_target']} → {f['nested_order_days']} → {f['nested_fill_days']} 个月。"
              "订单按待单代码、目标股数、实际持股和锁定股数比较，成交按逐笔代码、方向、股数、价格和清算标志比较。", "",
              "## 两项安慰剂", "",
              f"配对块置换使用 {BLOCK_DRAWS:,} 次、每块 {BLOCK} 会话和固定种子 {BLOCK_SEED}。"
              f"机制安慰剂共 {MECH_DRAWS} 次，种子 {MECH_SEED}，在同月流通市值五组内再按均换手五分组。"
              "只打乱有观测的新列秩，旧列、已签发标签和中性位保持固定。每次重新训练和回放。",
              "", "| 资金 | 块置换 p（MCSE） | 机制安慰剂 p（MCSE） | 机制空分布 5/50/95 分位 pp/年 |",
              "| ---: | ---: | ---: | --- |"]
    for capital, pair in result["paired"].items():
        mech = result["mechanism"][capital]
        q = " / ".join(f"{100*mech[k]:+.3f}" for k in ("null_p05", "null_median", "null_p95"))
        lines.append(f"| {capital} | {pair['p_upper']:.5f} ({pair['mc_se']:.5f}) | {mech['p_upper']:.5f} ({mech['mc_se']:.5f}) | {q} |")
    market = result["market_coverage"]
    lines += ["", f"签发面板检查为 stock_issues={market['stock_issues']}、etf_issues={market['etf_issues']}。"
              f"本实验生产回放状态为 `{market['production_replay']}`，市场 HTTP 请求为 0。", "",
              "[IS 锁定配置](is_lock.json) · [IS 因子法庭](is_court.json) · [留出因子法庭](oos_court.json) · "
              "[共同起始账本](checkpoints.json) · [逐日账本](oos_daily_books.csv) · [月度漏斗](funnel.csv) · [机制安慰剂原始结果](mechanism_draws.csv)", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("lock", "run"))
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    require_runtime_guard()
    out = args.out.resolve()
    with forbid_http() as audit:
        paths, days = signed_inputs(ROOT)
        controls = binding(paths)
        file = out / "is_lock.json"
        if args.mode == "lock":
            out.mkdir(parents=True, exist_ok=False)
            dump(file, dict(locked_at_utc=datetime.now(timezone.utc).isoformat(), binding=controls))
            print(f"IS lock: {file} ({digest(file)})", flush=True)
            return
        locked = load(file)
        if controls != locked["binding"] or any((out / name).exists() for name in (".oos_started", "report.md", "verdict.json")):
            raise ValueError("The experiment differs from its IS lock or the holdout was already opened")
        try:
            result = evaluate(out, paths, days, controls)
            if audit["market_http_requests"] or controls != binding(paths) or load(file) != locked:
                raise ValueError("Engineering veto: network access or a locked dependency changed")
        except ValueError as exc:
            result = dict(verdict="FAIL", error=str(exc))
            dump(out / "verdict.json", result)
            (out / "report.md").write_text(decision_report(result, controls), encoding="utf-8", newline="\n")
            raise
        dump(out / "verdict.json", result | dict(is_lock_sha256=digest(file), market_http_requests=0))
        (out / "report.md").write_text(decision_report(result, controls), encoding="utf-8", newline="\n")
        print(f"{result['verdict']}: {out / 'report.md'}", flush=True)


if __name__ == "__main__":
    main()
