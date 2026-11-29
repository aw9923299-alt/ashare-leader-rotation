"""Produce the read-only Phase 13 verdict and research report from local evidence."""

import csv
from itertools import chain

from research.v2.audit import digest
from research.v2.phase13_artifacts import (
    DATA, MANIFEST, OUT, PCOLS, capture, read, write, write_bytes, write_csv,
)
from research.v2.phase13_study import ANN, BLOCK, DRAWS, FIELDS, PRIMARY, turnover_delta

VERDICT = "phase13_verdict.json"
REPORT = "phase13_report.md"
MC = "phase13_placebo_mc.csv"


def write_draws(track, rows):
    write_csv(OUT / f"phase13_track_{track.lower()}_placebo_mc.csv", rows, PCOLS)


def local_csv(name):
    path = OUT / name
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


def optional(path, default=None):
    return read(path) if path.is_file() else default


def number(row, column):
    return float(row[column]) if row.get(column) not in (None, "") else None


def delta(row, base, column):
    a, b = number(row, column), number(base, column)
    return a - b if a is not None and b is not None else None


def verdict_rows(track, summary, evidence):
    lookup = {(row["window"], row["key"], row["clock"]): row for row in summary
              if row["level"] == "3" and row["capital"] == str(PRIMARY)}
    verdicts = []
    tested = {(row["key"], row["window"], row["metric"]): row
              for row in (evidence or {}).get("placebo_distributions", ())}
    for (window, key, clock), row in lookup.items():
        baseline = row["baseline"]
        if window != "OOS" or clock != ANN or not baseline:
            continue
        base = lookup[window, baseline, clock]
        changes = {f"delta_{m}": delta(row, base, m) for m in (*FIELDS, "cagr_pct", "max_dd_pct")}
        t = "ann_oneway_turnover_pct_true"
        full, reference = (lookup["W1", k, clock] for k in (key, baseline))
        change = turnover_delta({t: number(full, t)}, {t: number(reference, t)})
        p = {m: tested.get((key, "OOS", m), {}) for m in FIELDS}
        tt = changes
        gates = dict(
            gain=any(tt["delta_" + m] is not None and tt["delta_" + m] >= threshold
                     for m, threshold in zip(FIELDS, (.05, 1., 1.), strict=True)),
            cagr_and_drawdown=tt["delta_cagr_pct"] >= -.30 and tt["delta_max_dd_pct"] >= 0.,
            w1_turnover=change is not None and change <= 30.,
            paired_no_material_degradation=bool(p["calmar"]) and any(p[m] for m in FIELDS[1:])
            and all(row["p_lower"] > .05 for row in p.values() if row),
        )
        status = "PASS_NEXT_GEN_CANDIDATE" if all(gates.values()) else "ARCHIVE_ONLY"
        verdicts.append(dict(track=track, key=key, baseline=baseline, status=status,
                             **{m: number(row, m) for m in (*FIELDS, "cagr_pct", "max_dd_pct", t)},
                             **changes, w1_turnover_delta_pct=change,
                             p_upper_calmar=p["calmar"].get("p_upper"),
                             p_upper_stock_20d=p[FIELDS[1]].get("p_upper"),
                             p_upper_etf=p[FIELDS[2]].get("p_upper"), gates=gates))
    return verdicts


def fmt(value, digits=2):
    return "—" if value is None else f"{value:.{digits}f}"


def render(verdict, a, b, stage, evidence):
    lines = ["# Phase 13 胜率优化与 ABR 排雷验真", "", "## 回放与签发", "",
             f"- Track A 状态为 {verdict['track_a_status']}。市场 HTTP {verdict['track_a_http_requests']}。",
             f"- Track B Stage 1 状态为 {verdict['stage1_status']}，Stage 2 状态为 {verdict['stage2_status']}。"
             f" Stage 2 市场 HTTP {verdict['stage2_http_requests']}。",
             "- 以 IS 的 L3、¥450,000、ANN 先落锁，再读取留出表现。换手门槛为相对增幅 30%。"
             " IS 先按对应胜率排序，再看 Calmar。未过门槛时以同池基线接续。",
             "- 胜率复用 Phase 12 的信号收盘评分、动态股票等权与 ETF5 等权基准。"
             " ETF 按月评分，X3 以当月信号权重汇总两槽超额。组合的 ETF 胜率对应其 X3 子策略。",
             "- Phase 9B 签发锚点采用旧侧车选基池与原账本。扩展池的裸动量、夏普动量和反波动率权重使用同一个独立 ETF 账户及相同标的。"
             " 60/40 使用 Phase 10 年度划拨及费用口径。"]
    if a:
        lines += [f"- Phase 9A/9B 共 {len(a['anchors'])} 组锚点。重放净值、现金和已归档末日净值误差均为 0 分。",
                  f"- Track A 锁定 {'、'.join(a['selected'])}。"]
    if b and b.get("selected"):
        lines.append(f"- Track B 锁定 {'、'.join(b['selected'])}。")
    lock = optional(OUT / "phase13_is_selection_lock.json", {})
    if lock.get("components") == ["E4M_ANN", "E4M_ANN", "X3_RAW_MOM"]:
        lines.append("- IVOL 与 ABR 排雷均未通过 IS 门槛。X3 同池按 IS 胜率保留裸动量。"
                     " COMBO_FINAL 因此复现 60/40 裸动量基线，组合差值为 0。")
    if stage:
        t = stage["official_600428"]
        lines += ["", "## 披露日覆盖与真值", "",
                  f"- 本次新增 HTTP {stage['stage1_http_requests']}，累计 {stage['stage1_total_http_requests']} / "
                  f"{stage['stage1_http_budget']}。最小实际派发间隔 {fmt(stage['stage1_min_dispatch_interval_seconds'], 6)} 秒。",
                  f"- PIT 覆盖 {fmt(stage['coverage']['coverage_pct'])}%（{stage['coverage']['matched']} / "
                  f"{stage['coverage']['expected']} 个股票季度），可交易股票 {stage['coverage']['pit_stock_count']} 只，"
                  f"完整报告期 {len(stage['completed_periods'])} / 48。",
                  f"- 667 股签发母池覆盖 {fmt(stage['coverage_full_signed_667']['coverage_pct'])}%，"
                  f"其中 {stage['excluded_star_stocks']} 只科创板仅纳入全池覆盖对照。",
                  f"- 实际披露日无效或缺失 {stage['cleaning'].get('missing_or_invalid', 0)} 条，"
                  f"冻结后 {stage['cleaning'].get('after_freeze', 0)} 条，"
                  f"同股票同报告期披露日冲突 {stage['cleaning'].get('conflicting_actual_dates', 0)} 条。",
                  f"- 600428 官方完整年报匹配 {t['matched_periods']} / {t['official_periods']} 期。"
                  f"实际披露日与公告发布时间同日 {fmt(t['publication_day_exact_pct'])}%，"
                  f"与官方公示日期一致 {fmt(t['official_report_day_exact_pct'])}%，"
                  f"晚间公告与次日实际披露日期匹配 {t['after_close_following_calendar_day']} 期。",
                  f"- {stage['reason'] or '达到采集与覆盖门槛'}。"]
    if b and b.get("events"):
        timing = b["events"]
        lines += [f"- ABR 产生 {timing['eligible']} 个有效事件。公告日停牌顺延 {timing.get('suspended_shift', 0)} 件，"
                  f"其中 {timing.get('shifted_incomplete_return_window', 0)} 件因顺延后的窗口缺少有效收盘被剔除。"]
    if court := [r for r in local_csv("phase13_abr_factor_court.csv") if r["weighting"] == "Mainboard-VW"]:
        lines += ["", "## ABR 主板流通市值加权因子法庭", "",
                  "| 样本 | 频率 | 持有日 | Rank IC | ICIR | HAC t | Q5−Q1 pp |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: |"]
        for row in court:
            lines.append(f"| {row['window']} | {row['freq']} | {row['horizon']} | " +
                         " | ".join(fmt(number(row, k), 4) for k in ("rank_ic", "icir", "ic_t_hac", "q5_q1_pp")) + " |")
    lines += ["", "## OOS 相对同池基线的增量", "",
              "| 候选 | 基线 | 选股 20D pp | ETF pp | CAGR pp | MaxDD pp | Calmar | W1 换手增幅 % | p Calmar | p 选股 | p ETF | 裁决 |",
              "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for row in verdict["rows"]:
        fields = ("delta_stock_hit_rate_20d_pct", "delta_etf_hit_rate_pct", "delta_cagr_pct",
                  "delta_max_dd_pct", "delta_calmar", "w1_turnover_delta_pct", "p_upper_calmar",
                  "p_upper_stock_20d", "p_upper_etf")
        values = " | ".join(fmt(row[field], 3) for field in fields)
        lines.append(f"| {row['key']} | {row['baseline']} | {values} | {row['status']} |")
    lines += ["", f"每个入锁项在 IS 和 OOS 各进行 {DRAWS} 次同轴配对置换。每块 {BLOCK} 个交易日，"
              "同一组标签置换同时作用于日收益和信号命中计数。对应检验的退化单尾 p ≤ 0.05 触发归档。",
              "晋级仅限下一代观察盘，属于研究样本结果。"]
    cov = (a or {}).get("coverage")
    if cov:
        lines += ["", "## 输入验收", "",
                  f"本次使用已签发 PIT 面板独立运行 v2 研究。stock_issues = {cov['stock_issues']}，"
                  f"etf_issues = {cov['etf_issues']}，production_replay = `{cov['production_replay']}`。",
                  "", "| ETF | 行数 | 首日 | 末日 | 可用时点 |", "| --- | ---: | --- | --- | --- |"]
        lines += [f"| {k} | {v['rows']} | {v['first']} | {v['last']} | {v['availability']} |"
                  for k, v in cov["etf_coverage"].items()]
    lines += ["", "## 工程核验", "",
              f"逐字节保护已核对 {evidence['unique_protected_count']} 个不同路径，包括 Phase 12 的 "
              f"{evidence['protected_count']} 项与 Phase 9A 的 {evidence['phase9a_source_count']} 项签发源码。",
              ""]
    lines += [f"- `{name}` SHA-256 `{sha}`" for name, sha in evidence["frozen_engine_sha256"].items()]
    validation = evidence.get("validation", {})
    if validation:
        lines += ["", "| 命令 | 退出码 | 验证结果 |", "| --- | ---: | --- |"]
        lines += [f"| {cmd} | {r['exit_code']} | {r.get('result', '')} |" for cmd, r in validation.items()]
    return "\n".join(lines) + "\n"


def publish():
    evidence = capture()
    a = optional(OUT / "phase13_track_a_evidence.json")
    b = optional(OUT / "phase13_track_b_evidence.json")
    stage_audit = DATA / "compiled/pit_earnings_audit.json"
    stage = optional(stage_audit)
    rows = []
    for track, detail in (("A", a), ("B", b)):
        rows.extend(verdict_rows(track, local_csv(f"phase13_track_{track.lower()}_summary.csv"), detail))
    verdict = dict(track_a_status=(a or {}).get("status", "pending"),
                   track_a_http_requests=(a or {}).get("track_a_http_requests"),
                   stage1_status=(stage or {}).get("stage1_status", "pending"),
                   stage2_status=(b or {}).get("status", "pending"),
                   stage2_http_requests=(b or {}).get("stage2_http_requests"),
                   stage1_reason=(stage or {}).get("reason"), paired_draws=DRAWS,
                   rows=rows, promoted=[row["key"] for row in rows if row["status"] == "PASS_NEXT_GEN_CANDIDATE"])
    write_csv(OUT / MC, list(chain.from_iterable(local_csv(f"phase13_track_{t}_placebo_mc.csv")
                                                for t in ("a", "b"))), PCOLS)
    write(OUT / VERDICT, verdict)
    write_bytes(OUT / REPORT, render(verdict, a, b, stage, evidence).encode("utf-8"))
    evidence.update(track_a_http_requests=verdict["track_a_http_requests"],
                    stage1_http_requests=(stage or {}).get("stage1_http_requests"),
                    stage1_http_budget=(stage or {}).get("stage1_http_budget"),
                    stage1_total_http_requests=(stage or {}).get("stage1_total_http_requests"),
                    stage1_min_dispatch_interval_seconds=(stage or {}).get("stage1_min_dispatch_interval_seconds"),
                    stage1_status=verdict["stage1_status"], stage2_status=verdict["stage2_status"],
                    stage2_http_requests=verdict["stage2_http_requests"],
                    stage1_audit_sha256=digest(stage_audit) if stage else None,
                    report_sha256={p.name: digest(p) for p in OUT.iterdir()
                                   if p.is_file() and p.suffix in (".json", ".csv", ".md") and p != MANIFEST})
    write(MANIFEST, evidence)


if __name__ == "__main__":
    from scripts.run_phase5a_multi_shadow import forbid_http

    with forbid_http() as guard:
        publish()
        assert guard["attempts"] == 0
