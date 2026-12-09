"""Run the locked Phase 25 monthly stock arena and native factor court offline."""

import argparse
import hashlib
from datetime import date
import json
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.build import CN300_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST
from research.lake.catalog import connect, literal
from research.lake.cn_native_factors import (CONSENSUS, END, HOLDERS, HOLDER_RECONCILIATIONS, NATIVE, REPORT_NORMALIZATION_VERSION, SOURCES, START,
                                            register_native, report_peak_current, signal_universe_current,
                                            verify_holder_reconciliation)
from research.lake.offline import digest, dump, load
from research.v2.phase14_books import BASE, defense_replay
from research.v2.phase20_extremes_resonance import windows
from research.v2.phase20_satellite import CAPITALS, baseline_context, baselines, book_window
from research.v2.phase25_arena import (ALPHAS, EXISTING, HORIZON, MODEL_VERSION, VALIDATION_YEARS,
                                        arena_replay, feature_frames, in_project_style_attribution,
                                        lock_ridge_alpha, prediction_records, score_forecasts, style_returns)
from research.v2.phase25_native_factors import (NATIVE_COLUMNS, NATIVE_MODELS, attach_native, factor_court,
                                                 native_books, tail_audit, training_samples)
from research.v2.phase25a_zero_http_audit import BLOCK, SIGNIFICANCE_ALPHA, SPANS, adjust_family, summarize_book
from research.v2.portfolio_blend import returns
from research.v2.signed_baselines import signed_inputs
from scripts.run_phase25a_audit_study import add_contrast, protected_paths

ROOT = Path(__file__).resolve().parents[1]
LAKE = ROOT/"data/lake"
NATIVE_OUT = ROOT/"reports/phase25_native_factors"
EXISTING_OUT = NATIVE_OUT/"price_only"
RIDGE, FIXED, MONTHLY, WEEKLY = ("RIDGE_EXISTING", "FIXED_EXISTING_EQ", "VALUEDIV_MONTHLY", "VALUEDIV_WEEKLY")
PAIRED_DRAWS = 49_999
PROTOCOL = dict(windows=SPANS, labels=(20,60), alpha_grid=ALPHAS, alpha_validation_years=VALIDATION_YEARS,
                stock_label_universe="PIT300_ex688, confirmed member at signal and execution",
                purge="entry+20 and actual availability both strictly before the signal",
                label_exit="unlocked shares sold at the first admissible open from the horizon; locked shares settle separately",
                fit_model="expanding Ridge with intercept, MSE on chronological IS-only split",
                native_alpha="fixed to existing-feature winner", slots=3, retain=5,
                cost_rule="expected advantage strictly above full two-sided fees and one tick each side",
                valuediv_cost_calibration="expanding positive slope on ValueDiv cross-sectional rank using purged 20D labels",
                native_candidates=NATIVE_MODELS, native_features=NATIVE_COLUMNS, existing_features=EXISTING,
                capital=CAPITALS, causal_date="report_date and ann_date strictly earlier than signal session",
                significance=dict(draws=PAIRED_DRAWS, block_sessions=BLOCK, alpha=SIGNIFICANCE_ALPHA,
                                  correction="Holm by family and metric"))


def native_coverage(lake=None):
    lake = LAKE if lake is None else lake
    cases = load(HOLDER_RECONCILIATIONS)
    results = {}
    for name in SOURCES:
        base = lake/NATIVE/name
        receipt = base/"coverage.json"
        if not receipt.is_file():
            raise ValueError(f"{name} requires a completed native coverage receipt: {receipt}")
        metadata = load(receipt)
        if (metadata["start"] != START.isoformat() or metadata["requested_through"] != END.isoformat()
                or not metadata["rows"] or metadata["saturated_terminal_slices"]):
            raise ValueError("A native dataset lacks full coverage receipts")
        expected = {row["key"] for row in metadata["partitions"]}
        actual = {part.stem for part in (base/"slices").glob("*.parquet")}
        if expected != actual or len(expected) != len(metadata["partitions"]):
            raise ValueError(f"Unreceipted or missing native partitions: {name}")
        for row in metadata["partitions"]:
            stamp = row["key"]
            fields = stamp.split("_")
            if len(fields) != 2 or any(len(k) != 8 or not k.isascii() or not k.isdecimal() for k in fields):
                raise ValueError("Invalid native partition identifier")
            if name == CONSENSUS:
                if row.get("peak_mode") and not report_peak_current(lake, row):
                    raise ValueError(f"Report peak coverage requires resync: {stamp}")
                if row.get("normalization_version") != REPORT_NORMALIZATION_VERSION:
                    raise ValueError(f"Report partition requires primary-key normalization: {stamp}")
            if name == HOLDERS:
                verify_holder_reconciliation(lake, row, cases)
            if digest(base/"slices"/f"{stamp}.parquet") != row["sha256"]:
                raise ValueError("A native partition fails its coverage digest")
        results[name] = {k:v for k,v in metadata.items() if k != "partitions"} | {"coverage_sha256": digest(receipt)}
    return results


def is_lock(paths, days, native):
    span = SPANS["IS"]
    context = baseline_context(ROOT, paths, days, end=span[1])
    market, _, _, _, industries, _ = context
    first, end = windows(days, span)
    frames, _ = feature_frames(market, industries, end)
    samples = training_samples(market.stock, frames, market.month_end, end)
    fitted = lock_ridge_alpha(samples, days, end)
    files = ("research/v2/phase25_arena.py", "research/v2/phase25_native_factors.py", "research/v2/eligibility.py",
             "research/lake/cn_native_factors.py", "scripts/run_phase25_native_study.py")
    return dict(protocol=json.loads(json.dumps(PROTOCOL)), ridge=fitted, first=days[first], last=days[end-1],
                sessions=end-first, native_coverage=native,
                source_sha256={key:digest(paths[key]/name) for key,name in
                               zip(("PIT300","ETF5","ETF9"),(CN300_MANIFEST,ETF5_MANIFEST,ETF9_MANIFEST),strict=True)},
                study_sha256={name:digest(ROOT/name) for name in files})


def allocation_trace(book, span):
    lo, hi = span
    decisions = [d for d in book.get("decisions", []) if lo <= d["day"] <= hi]
    fills = [f for f in book["fills"] if lo <= f["day"] <= hi] if book.get("fills") is not None else None
    switches = [pair for row in decisions for pair in row["swaps"]]
    margins = [s["advantage"] for s in switches if s["advantage"] is not None]
    costs = [s["cost"] for s in switches if s["cost"] is not None]
    changed_targets = sum(len(set(old["target"]) ^ set(new["target"])) for old,new in zip(decisions,decisions[1:]))
    return dict(scored_candidates=sum(d["forecast_count"] for d in decisions), signal_dates=len(decisions),
                target_slot_changes=changed_targets if "decisions" in book else None,
                order_intents=sum(len(d["order_intents"]) for d in decisions) if "decisions" in book else None,
                proposed_replacements=len(switches), replacements_allowed=sum(s["swap"] for s in switches),
                median_predicted_advantage=float(np.median(margins)) if margins else None,
                median_swap_cost=float(np.median(costs)) if costs else None,
                fills=len(fills) if fills is not None else None,
                traded_rmb=sum(f["gross_cents"] for f in fills)/100 if fills is not None else None,
                full_window_costs_cents=book.get("costs",{}))


def cost_effects(paths):
    effects = {}
    for name in SPANS:
        metrics = {}
        for measure in ("net_return_pct", "calmar"):
            a, b, c, d = (paths[key][name][measure] for key in
                          (FIXED, FIXED+"_COST", RIDGE, RIDGE+"_COST"))
            if None not in (a,b,c,d):
                metrics[measure] = dict(ridge_at_buffer=c-a, ridge_with_cost=d-b, cost_fixed=b-a, cost_ridge=d-c,
                                        interaction=(d-c)-(b-a))
        effects[name] = metrics
    return effects


def ridge_weight_stability(weights, days):
    result = {}
    for label in ("IS","OOS"):
        lo, hi = SPANS[label]
        series = np.asarray([v for i,v in sorted(weights.items()) if lo <= days[i] <= hi])
        if not len(series):
            continue
        p25, median, p75 = np.quantile(series, (.25,.50,.75), axis=0)
        delta = np.linalg.norm(np.diff(series,axis=0),axis=1)
        result[label] = dict(fits=len(series), monthly_l2_change_median=float(np.median(delta)) if len(delta) else None,
            factors={key:dict(median=float(mid), iqr=float(high-low),
                              positive_fraction=float(np.mean(series[:,j] > 0)))
                     for j,(key,low,mid,high) in enumerate(zip(EXISTING,p25,median,p75,strict=True))})
    return result


def contrast_pairs(native):
    pairs = {"SCORING": [(FIXED, MONTHLY), (RIDGE, MONTHLY), (RIDGE, FIXED)],
             "COST_2X2": [(FIXED+"_COST", FIXED), (RIDGE+"_COST", RIDGE), (RIDGE+"_COST", FIXED+"_COST"),
                          *((MONTHLY+"_COST", ref) for ref in (MONTHLY, WEEKLY, FIXED+"_COST", RIDGE, RIDGE+"_COST"))],
             "NATIVE": []}
    if native:
        matched = dict(zip(NATIVE_MODELS, ("E4M", MONTHLY, "THREE_PILLAR_60_40", MONTHLY, RIDGE+"_COST"), strict=True))
        pairs["NATIVE"].extend(matched.items())
        for label in NATIVE_MODELS[1:4]:
            pairs["NATIVE"].extend((label, ref) for ref in (MONTHLY, WEEKLY, RIDGE, "E4M", "THREE_PILLAR_60_40")
                                   if ref != matched[label])
    return pairs


def contrasts_for(books, days, pairs):
    tests = {family: [] for family in pairs}
    for family, comparisons in pairs.items():
        m = len(comparisons) * len(CAPITALS)
        for candidate, reference in comparisons:
            add_contrast(tests, family, books[candidate], books[reference], f"{candidate} vs {reference}", days,
                         n_perm=PAIRED_DRAWS, m=m, alpha=SIGNIFICANCE_ALPHA)
    return tests


def forecast_manifest(market, forecasts, config_hash, analysis_dir):
    analysis_dir.mkdir(parents=True, exist_ok=True)
    result = {}
    for model, model_scores in forecasts.items():
        version = f"{MODEL_VERSION}.{model}"
        path = analysis_dir/f"{model}.jsonl"
        count, tail = 0, None
        with path.open("x",encoding="utf-8",newline="\n") as stream:
            for row in prediction_records(market, model_scores, config_hash, version):
                stream.write(json.dumps(row,ensure_ascii=False,sort_keys=True,allow_nan=False)+"\n")
                tail = row["record_sha256"]
                count += 1
        result[model] = dict(records=count, file=path.name, sha256=digest(path), chain_tail_sha256=tail)
    return result


def evaluate(paths, days, lock, use_native, *, lake=LAKE, scratch=None, on_books=None, families=None):
    span = SPANS["W1"]
    ctx = baseline_context(ROOT, paths, days)
    market, settings, defense, _, industries, _ = ctx
    end = len(days)
    print("Building signed price labels, monthly features and style controls", flush=True)
    frames, feature_source = feature_frames(market, industries, end)
    labels, tails = tail_audit(market.stock, frames, market.month_end, end)
    samples = training_samples(market.stock, frames, market.month_end, end, labels=labels)
    value_samples = training_samples(market.stock, frames, market.month_end, end, keys=("ValueDiv_v2",), labels=labels)
    alpha = lock["ridge"]["alpha"]
    weights = {}
    scores, expected = score_forecasts(frames, samples, alpha, market.month_end, value_samples=value_samples, weights=weights)
    scored_months = scores[RIDGE]
    if not scored_months:
        raise ValueError("No eligible monthly Ridge forecasts")
    from_session = min(scored_months)
    scores[WEEKLY] = {}
    for i,(names,values) in frames.items():
        if i in market.weeks and i >= from_session:
            value = values["ValueDiv_v2"]
            scores[WEEKLY][i] = dict(zip(names[np.isfinite(value)], value[np.isfinite(value)], strict=True))

    factors = style_returns(market, feature_source, end)
    signed = baselines(ROOT, paths, days)
    results = dict(tail_labels=tails, arena={}, style_attribution={}, native_court=[], rank_correlation=[],
                   native_sample_counts={}, multiple_testing={}, paired_oos={}, verdict={}, cost_2x2={},
                   ridge_weight_stability=ridge_weight_stability(weights,days), first_common_monthly_signal=days[from_session])
    all_forecasts = {RIDGE: expected[RIDGE], MONTHLY+"_COST": expected[MONTHLY]}
    if use_native:
        print("Reading locked PIT native observations and applying N1–N5", flush=True)
        scratch = scratch if scratch is not None else lake/"phase25_native_queries"
        scratch.mkdir(parents=True,exist_ok=True)
        with connect() as db:
            db.execute("SET temp_directory="+literal(str(scratch)))
            db.execute("SET threads=2")
            db.execute("SET preserve_insertion_order=false")
            register_native(db, lake, signal_days=[date.fromisoformat(days[i]) for i in frames])
            results["native_sample_counts"] = attach_native(db, market, frames)
        results["native_court"], results["rank_correlation"] = factor_court(market, frames, end)
        if not any(row["labels"] for row in results["native_court"] if row["factor"] != "ValueDiv_v2"):
            raise ValueError("The native factor court has no labelled native observations")

    trained = None
    pairs = contrast_pairs(use_native)
    if families is not None:
        pairs = {family: pairs[family] for family in families}
    tests = {key: [] for key in pairs}
    for capital in CAPITALS:
        books = {name: arena_replay(market,span,capital,rank,industries=industries) for name,rank in scores.items()}
        for model in (MONTHLY, FIXED, RIDGE):
            books[model+"_COST"] = arena_replay(market,span,capital,scores[model],
                                               expected=expected[model],industries=industries)
        books.update({name: signed[name,capital] for name in ("E4M","THREE_PILLAR_60_40")})
        if use_native:
            native, trained = native_books(ctx, frames, alpha, labels, capital, trained=trained)
            books.update(native)
            all_forecasts[NATIVE_MODELS[-1]] = trained[1]
        if on_books is not None:
            on_books(capital, books, ctx, frames)
        attributed = {key: books[key] for key in (WEEKLY, MONTHLY, MONTHLY+"_COST", FIXED+"_COST", RIDGE, RIDGE+"_COST")}
        attributed.update({
                      "E4M_STOCK_DEFENSE": defense_replay(market,span,capital,settings,BASE,defense,{},industries)}
        )
        if use_native:
            attributed[NATIVE_MODELS[-1]] = books[NATIVE_MODELS[-1]]
        styles = {}
        for name, book in attributed.items():
            values = {}
            for label in ("IS","OOS"):
                cut = book_window(book,days,SPANS[label])
                values[label] = in_project_style_attribution(returns(cut), factors[cut["first"]:cut["end"]])
            styles[name] = values
        results["style_attribution"][str(capital)] = styles
        results["arena"][str(capital)] = {}
        for name, book in books.items():
            stats = summarize_book(book,days)
            stats["execution"] = allocation_trace(book, SPANS["OOS"])
            if name.endswith("_COST"):
                stats["swap_diagnostics"] = {label:allocation_trace(book,SPANS[label]) for label in ("IS","OOS")}
            results["arena"][str(capital)][name] = stats
        results["cost_2x2"][str(capital)] = cost_effects(results["arena"][str(capital)])
        for family, rows in contrasts_for(books,days,pairs).items():
            tests[family] += [dict(item, capital=capital) for item in rows]
    results["paired_oos"] = tests
    results["multiple_testing"] = {family:adjust_family(rows) for family,rows in tests.items()}
    for family, rows in tests.items():
        approved = [dict(model=row["key"],capital=row["capital"]) for row in rows
                    if any(row[m].get("holm_p", 1.) < SIGNIFICANCE_ALPHA and row[m]["delta"] > 0 for m in ("net", "calmar"))]
        results["verdict"][family] = dict(status="POSITIVE_WITH_HOLM" if approved else
                                         "NO_FAMILY_SIGNIFICANCE" if rows else "NOT_EVALUATED",
                                         positive_significant=approved)
    return results, market, all_forecasts


def report(result, lock):
    state = "双源入湖已核对" if lock["native_coverage"] else "现有特征擂台"
    text = ["# Phase 25 统一月频擂台与本土因子研究", "",
            f"{state}。研究市场请求为 0，IS 锁定 Ridge α = {lock['ridge']['alpha']}。",
            f"可训练模型与月频基准的共同首个信号为 {result['first_common_monthly_signal']}。",
            "月频 ValueDiv、固定秩与 Ridge 共用同一撮合账本和信号时钟。换仓成本含佣金、印花税、过户费及双边一跳。",
            "样本由事前成分与开盘买入资格决定。无法在目标日卖出时顺延，窗末受限时采用期末估值或签发退市终值。送转股按上市日解锁后单独卖出，标签以最后一批退出会话计可用时点。",
            "预测文件记录实际生成时间并标为历史回放，逐记录哈希可核对，签发摘要保存在裁决 JSON。", ""]

    def fmt(value, digits=3):
        return f"{value:.{digits}f}" if value is not None else "—"

    text += ["## 标签尾部完整性", "",
             "| 期限 | 完整样本 | 原条件可卖样本 | 受限 | 完整均值 | 原均值 | 受限均值 | 受限 P10 |",
             "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for horizon, row in result["tail_labels"].items():
        full, prior, tail = (row[k] for k in ("tail_preserving","conditional_exits","constrained"))
        percent = [fmt(v*100) if v is not None else "—" for v in
                   (full.get("mean"),prior.get("mean"),tail.get("mean"),tail.get("p10"))]
        text.append(f"| {horizon} | {full['count']} | {prior['count']} | {tail['count']} | {' | '.join(percent)} |")
    text += ["", "## IS / OOS 两档资金与换仓执行", "",
             "| 资金 | 路径 | 窗口 | 会话 | 净收益 % | 年化 % | 最大回撤 % | Calmar | 目标位变化 | 成交笔数 |",
             "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for capital, paths in result["arena"].items():
        for key, summary in paths.items():
            for label in ("IS","OOS"):
                row = summary[label]
                execution = summary["execution"] if label == "OOS" else summary.get("swap_diagnostics",{}).get(label,{})
                numbers = [fmt(row[k]) for k in ("net_return_pct","cagr_pct","max_dd_pct","calmar")]
                text.append(f"| {capital} | {key} | {label} | {row['sessions']} | {' | '.join(numbers)} | "
                            f"{fmt(execution.get('target_slot_changes'),0)} | {fmt(execution.get('fills'),0)} |")
    text += ["", "### 成本门槛诊断", "",
             "中位预测优势及成本以预估 20 日收益基点表示。建议换仓统计预算与缓冲带之后进入成本门槛的替换。",
             "", "| 资金 | 路径 | 窗口 | 建议换仓 | 放行换仓 | 中位预测优势 bp | 中位成本 bp |",
             "| ---: | --- | --- | ---: | ---: | ---: | ---: |"]
    for capital, paths in result["arena"].items():
        for model, summary in paths.items():
            for label, row in summary.get("swap_diagnostics",{}).items():
                advantage, cost = (row[key] for key in ("median_predicted_advantage","median_swap_cost"))
                text.append(f"| {capital} | {model} | {label} | {row['proposed_replacements']} | "
                            f"{row['replacements_allowed']} | {fmt(advantage*10000 if advantage is not None else None)} | "
                            f"{fmt(cost*10000 if cost is not None else None)} |")
    text += ["", "### Ridge 权重稳定性", "",
             "| 窗口 | 特征 | 月拟合次数 | 系数中位数 | 四分位距 | 正系数比例 | 月间 L2 变动中位数 |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
    for label, stability in result["ridge_weight_stability"].items():
        for factor, row in stability["factors"].items():
            text.append(f"| {label} | {factor} | {stability['fits']} | {row['median']:.6g} | {row['iqr']:.6g} | "
                        f"{row['positive_fraction']:.1%} | {stability['monthly_l2_change_median'] or 0:.6g} |")
    text += ["", "| 资金 | OOS 度量 | 缓冲下 Ridge | 成本下 Ridge | 固定分下成本规则 | Ridge 下成本规则 | 交互差 |",
             "| ---: | --- | ---: | ---: | ---: | ---: | ---: |"]
    for capital, table in result["cost_2x2"].items():
        for metric, deltas in table["OOS"].items():
            formatted = " | ".join(fmt(value) for value in deltas.values())
            text.append(f"| {capital} | {metric} | {formatted} |")
    text += ["", "## 项目内风格归因", "", "每日代理在签发 PIT300_ex688 内构建。截距为年化 Alpha，t 值采用 Bartlett HAC。",
             "", "| 资金 | 策略 | 窗口 | Alpha % | HAC t | 市场 | 规模 | EP | 低 IVOL | 低换手 |",
             "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for capital, paths in result["style_attribution"].items():
        for name, path in paths.items():
            for label,row in path.items():
                alpha = row.get("alpha_annualized")
                values = [fmt(alpha*100 if alpha is not None else None),fmt(row.get("alpha_hac_t"))]
                values.extend([fmt(v) for v in row.get("loadings",{}).values()] or ["—"]*5)
                text.append(f"| {capital} | {name} | {label} | {' | '.join(values)} |")
    text += ["", "## 本土因子法庭与多重检验", "",
             "| 窗口 | 期限 | 权重 | 因子 | 标签 | Rank IC | Q5–Q1 pp |",
             "| --- | ---: | --- | --- | ---: | ---: | ---: |"]
    for row in result["native_court"]:
        text.append(f"| {row['window']} | {row['horizon']} | {row['weighting']} | {row['factor']} | {row['labels']} | "
                    f"{fmt(row['rank_ic'])} | {fmt(row['q5_q1_pp'])} |")
    text += ["", "| 比较组 | 资金 | 对照 | 净收益 Δ | Calmar Δ | 净收益 Holm p | Calmar Holm p |",
             "| --- | ---: | --- | ---: | ---: | ---: | ---: |"]
    for family, rows in result["paired_oos"].items():
        for row in rows:
            values = [fmt(row[metric].get(key),4) for key in ("delta","holm_p") for metric in ("net","calmar")]
            text.append(f"| {family} | {row['capital']} | {row['key']} | {' | '.join(values)} |")
    text += ["", "完整风格载荷、秩相关矩阵、信号覆盖、未校正 p 值和裁决见 phase25_verdict.json。", ""]
    return "\n".join(text)


def run(out, *, use_native, is_only, audit):
    require_runtime_guard()
    before = protected_paths()
    paths, days = signed_inputs(ROOT)
    if use_native and not signal_universe_current(LAKE, paths["PIT300"]):
        raise ValueError("Native signal universe requires regeneration by the native collector")
    native = native_coverage() if use_native else {}
    out.mkdir(parents=True,exist_ok=True)
    receipt = out/"phase25_verdict.json"
    marker = out/".oos_started"
    if receipt.exists() or marker.exists():
        raise ValueError("OOS already opened under this output directory")
    lock = is_lock(paths,days,native)
    file = out/"phase25_is_lock.json"
    if file.exists() and load(file) != lock:
        raise ValueError("The IS lock differs from the verified code or data")
    if not file.is_file():
        dump(file, lock)
    if not is_only:
        identity = digest(file)
        with marker.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(identity+"\n")
        result, market, forecasts = evaluate(paths, days, lock, use_native)
        cfg = hashlib.sha256(json.dumps(lock,sort_keys=True).encode()).hexdigest()
        result["forecast_provenance"] = forecast_manifest(market, forecasts, cfg, LAKE/"phase25_forecasts"/identity)
        result.update(market_http_requests=audit["market_http_requests"], config_hash=cfg,
                      is_lock_sha256=identity, native_coverage=native)
    if audit["market_http_requests"] or protected_paths() != before:
        raise RuntimeError("Unexpected outbound access or protected asset change")
    if not is_only:
        report_path = out/"phase25_report.md"
        report_path.write_text(report(result,lock),encoding="utf-8",newline="\n")
        dump(receipt,result)
        dump(out/"phase25_publication_receipt.json", dict(status="published", market_http_requests=0,
             scope="native_dual_source" if use_native else "price_only",
             is_lock_sha256=identity, forecast_provenance=result["forecast_provenance"],
             files_sha256={path.name:digest(path) for path in (file,marker,report_path,receipt)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--existing-only", action="store_true")
    parser.add_argument("--is-only", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    default = EXISTING_OUT if args.existing_only else NATIVE_OUT
    out = (args.out or default).resolve()
    if "reports" in {part.casefold() for part in out.parts} and not out.is_relative_to(default):
        parser.error("Choose the matching Phase 25 output directory or a path outside historical reports")
    with forbid_http() as audit:
        run(out,use_native=not args.existing_only,is_only=args.is_only,audit=audit)
    print(json.dumps(dict(status="ok", **audit)))


if __name__ == "__main__":
    main()
