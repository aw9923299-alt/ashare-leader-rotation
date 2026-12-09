"""Compare the two signed 2m Ridge cost-gate carries on the CH-3 overlap."""

from collections import defaultdict
import csv
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard, verify_frozen_locks
from research.lake.offline import digest, load
from research.v2.ch3_controlled_brinson import COMPONENTS, FACTORS
from research.v2.external_style_attribution import load_ch3, newey_west
from research.v2.phase20_satellite import baseline_context
from research.v2.phase26_attribution_ledger import P0, check_holdings, csv_rows, locked_predictions, replay, sealed, signed_archives, signed_books
from research.v2.sector_attribution import BENCHMARKS, benchmark_days, decompose, selection_by_security
from scripts.run_phase26_ch3_controlled_brinson import aligned_path, check_signed
from scripts.run_phase26_style_and_sector_attribution import HISTORY, OUT, verify_phase26, verified_ch3_provenance


ROOT = sealed.ROOT
CAPITAL, MODEL, GATE = 2_000_000, sealed.RIDGE, 'ORIGINAL_COST'
CARRIES = (GATE, 'NO_GATE')
WINDOW, FIRST, LAST = HISTORY[-1]
OUT_DIR = OUT / 'ch3_controlled/original_cost_carry_200w'
NAMES = {GATE: '原带仓', 'NO_GATE': 'NO_GATE 带仓'}
BENCH_LABEL = dict(zip(BENCHMARKS, ('等权', '流通市值'), strict=True))


def exclude_ch3(raw, factors):
    """Keep per-security intercepts and residuals on the fixed common sample."""
    design = np.column_stack((np.ones(len(factors)), factors))
    betas = np.linalg.lstsq(design, raw, rcond=None)[0][1:]
    return raw - factors @ betas


def read_signed_paths(market, industries, signed, p0, details, histograms, scores, forecasts):
    original = signed[CAPITAL, MODEL, GATE]
    no_gate = {day: row for day, row in signed[CAPITAL, MODEL, 'NO_GATE'].items() if day < FIRST}
    rows = {carry: replay(market, industries, CAPITAL, GATE, scores, forecasts, ledger, carry_gate=carry)
            for carry, ledger in ((GATE, original), ('NO_GATE', no_gate | p0[CAPITAL, GATE]))}
    check_holdings(rows[GATE], market, histograms[CAPITAL, MODEL, GATE])
    verify_phase26(rows['NO_GATE'], p0[CAPITAL, GATE], details, CAPITAL, GATE, industries, {})
    opening = {carry: next(row for row in track if row['day'] == HISTORY[0][2]) for carry, track in rows.items()}
    checkpoint = load(P0 / 'checkpoints.json')[str(CAPITAL)]
    positions = {market.stock.codes[c]: n for c, n in opening['NO_GATE']['held_shares'].items()}
    if (positions != {row['code']: row['shares'] for row in checkpoint['positions']}
            or opening['NO_GATE']['nav_cents'] != checkpoint['nav_cents']
            or opening['NO_GATE']['cash_cents'] != checkpoint['cash_cents']
            or opening['NO_GATE']['receivable_cents'] != checkpoint['receivable_cents'][0]):
        raise ValueError('200w NO_GATE carry differs from the signed phase 26 checkpoint')
    states = {carry: dict(nav_cents=row['nav_cents'], cash_cents=row['cash_cents'],
                          holdings={market.stock.codes[c]: n for c, n in sorted(row['held_shares'].items())})
              for carry, row in opening.items()}
    return rows, states, {GATE: original, 'NO_GATE': p0[CAPITAL, GATE]}


def selection_sensitivity(rows, prior_rows, benchmark_days_by_date, benchmark, industries, codes, factors):
    summary, (weights, original, _, remaining) = aligned_path(prior_rows, factors)
    selection_index = COMPONENTS.index('selection')
    selection, net_pnl = [], []
    for row, before in zip(rows, prior_rows, strict=True):
        if row['day'] != before['day']:
            raise ValueError('Reconstructed positions differ from the verified CH-3 dates')
        market = benchmark_days_by_date[row['day']]
        if market['classification'] != before['classification']:
            raise ValueError(f'Industry classification differs on {row["day"]}')
        bench = market['benchmarks'][benchmark]
        recalculated = decompose(row, bench, industries)
        for field in ('allocation', 'selection', 'benchmark_return', 'interaction', 'friction', 'bank_weight'):
            if not np.isclose(recalculated[field], float(before[field]), atol=1e-12, rtol=0):
                raise ValueError(f'Reconstructed {field} differs from archived daily Brinson on {row["day"]}')
        holdings = ' '.join(f'{codes[c]}:{n}' for c, n in sorted(row['held_shares'].items()))
        if holdings != before['held_shares']:
            raise ValueError(f'Reconstructed holdings differ from archived daily Brinson on {row["day"]}')
        selection.append(selection_by_security(row, bench, industries))
        net_pnl.append(row['net_stock_pnl'])

    names = sorted(set().union(*(sector.keys() | net.keys() for sector, net in zip(selection, net_pnl, strict=True))))
    raw = np.array([[row.get(code, 0.) for code in names] for row in selection])
    net = np.array([[pnl.get(code, 0) / row['prior_nav_cents'] for code in names]
                    for pnl, row in zip(net_pnl, rows, strict=True)])
    x = np.array([factors[row['day']][:3] for row in rows])
    clean = exclude_ch3(raw, x)
    if (not np.allclose(raw.sum(axis=1), original[:, selection_index], atol=1e-12, rtol=0)
            or not np.allclose(clean.sum(axis=1), remaining[:, selection_index], atol=1e-12, rtol=0)):
        raise ValueError('Security-level selection fails to add to whole-path pure selection')
    linked = weights @ clean
    net_cents = [sum(row.get(code, 0) for row in net_pnl) for code in names]
    pure_top = sorted(range(len(names)), key=lambda i: (-linked[i], codes[names[i]]))[:3]
    net_top = sorted(range(len(names)), key=lambda i: (-net_cents[i], codes[names[i]]))[:3]
    net_active = summary['effects']['net_active']['raw']

    def sensitivity(excluded):
        keep = [i for i in range(len(names)) if i not in excluded]
        alpha = newey_west(raw[:, keep].sum(axis=1), x, 20, FACTORS, 242)['alpha']
        net_removed = float(weights @ net[:, excluded].sum(axis=1))
        return dict(codes=[codes[names[i]] for i in excluded], removed_selection=float(linked[excluded].sum()),
                    selection_remaining=float(linked[keep].sum()), selection_hac=alpha,
                    linked_net_active_remaining=net_active - net_removed)

    years = []
    for year in sorted({r['day'][:4] for r in rows}):
        indices = [i for i, row in enumerate(rows) if row['day'].startswith(year)]
        raw_year = float(weights[indices] @ raw[indices].sum(axis=1))
        clean_year = float(weights[indices] @ clean[indices].sum(axis=1))
        removed_year = float(weights[indices] @ clean[np.ix_(indices, pure_top)].sum(axis=1))
        years.append(dict(year=year, first=rows[indices[0]]['day'], last=rows[indices[-1]]['day'], sessions=len(indices),
                          raw=raw_year, ch3=raw_year - clean_year, controlled=clean_year, without_pure_top3=clean_year - removed_year))
    stocks = [dict(code=codes[code], industry=industries[code], controlled=float(linked[i]),
                   raw=float(weights @ raw[:, i]), net_own_window=net_cents[i] / rows[0]['prior_nav_cents'],
                   pure_top3=i in pure_top, net_top3=i in net_top) for i, code in enumerate(names)]
    if abs(sum(y['controlled'] for y in years) - summary['effects']['selection']['remainder']) > 1e-10:
        raise ValueError('Year effects fail to reaggregate to common-window selection')
    return summary | dict(years=years, stocks=stocks, without_pure_top3=sensitivity(pure_top),
                          without_net_top3=sensitivity(net_top)), raw.sum(axis=1)


def pp(value):
    return f'{100 * value:+.2f}'


def scopes(row):
    return f'{NAMES[row["carry"]]} | {BENCH_LABEL[row["benchmark"]]}'


def report(result):
    d, cases = result['coverage'], result['cases']
    lines = ['# Phase 26 · 200 万档 Ridge ORIGINAL_COST 带仓复核', '',
             f'共同窗口 **{d["first"]} 至 {d["last"]}，{d["sessions"]} 个会话**。两条签发路径在历史留出期均用 `ORIGINAL_COST`。'
             '原带仓延续原成本门槛账本，另一条从签发的 `NO_GATE` 持仓和现金检查点起步。用封存参数还原逐日持股与证券损益，纳入归因前按分核对净值和成交额。', '',
             '| 带仓 | 2023-01-20 收盘权益（元） | 现金（元） | 持股（代码 × 股数） |',
             '| --- | ---: | ---: | --- |']
    for carry, row in result['carry_states'].items():
        holdings = '、'.join(f'{code} × {n:,}' for code, n in row['holdings'].items())
        lines.append(f'| {NAMES[carry]} | {row["nav_cents"] / 100:,.2f} | {row["cash_cents"] / 100:,.2f} | {holdings} |')
    lines += ['', '## 带仓对照与剔除前三', '',
              '个股纯选股贡献按隔夜与日内实际持仓权重，将个股在本行业基准之上的贡献加总至签发 Brinson 纯选股项。'
              '每只股票使用同一 911 日的 CH‑3 因子做带截距线性投影，扣除 `β × CH‑3` 后沿用该路径原财富链接权重。'
              '以各路径、基准的去风格纯选股贡献排名剔除前三，固定其余持仓与权重。剔除后的 HAC 检验作为事后敏感性。', '',
              '| 带仓 | 基准 | 净主动 | 银行净余 | 纯选股原值 | 纯选股净余 | HAC p | 纯选股前三（代码） | 剔除后纯选股 | 剔除后 HAC p |',
              '| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |']
    for r in cases:
        e, t = r['effects'], r['without_pure_top3']
        lines.append(f'| {scopes(r)} | {pp(e["net_active"]["raw"])} | {pp(e["bank_allocation"]["remainder"])} | '
                     f'{pp(e["selection"]["raw"])} | {pp(e["selection"]["remainder"])} | {e["selection"]["hac"]["alpha"]["p"]:.4f} | '
                     f'{"、".join(t["codes"])} | {pp(t["selection_remaining"])} | {t["selection_hac"]["p"]:.4f} |')
    lines += ['', '收益列为共同窗口累计百分点。下表改按同期实际个股净收益贡献排名，延续上一份报告的净收益前三定义。', '',
              '| 带仓 | 基准 | 实际净收益前三 | 剔除后纯选股净余 | 剔除后净主动 |',
              '| --- | --- | --- | ---: | ---: |']
    for r in cases:
        t = r['without_net_top3']
        lines.append(f'| {scopes(r)} | {"、".join(t["codes"])} | {pp(t["selection_remaining"])} | {pp(t["linked_net_active_remaining"])} |')
    lines += ['', '## 按年拆分', '',
              '以同一个 911 日 CH‑3 拟合和财富链接权重切片，各年可加回全窗。2023 和 2026 均为部分自然年。', '',
              '| 带仓 | 基准 | 年 | 会话数 | 纯选股原值 | CH‑3 拟合贡献 | 净余 | 剔除全窗纯选股前三后净余 |',
              '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |']
    for r in cases:
        for y in r['years']:
            values = ' | '.join(pp(y[k]) for k in ('raw', 'ch3', 'controlled', 'without_pure_top3'))
            lines.append(f'| {scopes(r)} | {y["year"]} | {y["sessions"]} | {values} |')
    lines += ['', '## 带仓差的配对检验', '',
              '每日纯选股原带仓减 `NO_GATE` 带仓，再控制 CH‑3。HAC 检验使用 20 会话 Bartlett 滞后，截距按 242 会话线性年化。', '',
              '固定剔除原带仓的纯选股前三股时，在两条路径上使用同一组证券。', '',
              '| 基准 | 两条路径累计纯选股净余差（pp） | CH‑3 控制后年化截距差（pp） | HAC p | 同组剔除后原带仓 / NO_GATE 带仓（pp） | 差（pp） |',
              '| --- | ---: | ---: | ---: | ---: | ---: |']
    for r in result['paired']:
        common_exclusion = r['without_same_top3']
        lines.append(f'| {BENCH_LABEL[r["benchmark"]]} | {pp(r["linked_difference"])} | {pp(r["alpha"]["estimate"])} | '
                     f'{r["alpha"]["p"]:.4f} | {pp(common_exclusion[GATE])} / {pp(common_exclusion["NO_GATE"])} | '
                     f'{pp(common_exclusion[GATE] - common_exclusion["NO_GATE"])} |')
    lines += ['', '## 前瞻验证判断', '', result['decision']['text'], '',
              '市场 HTTP 请求为 0。行业采用签发静态分类，两个基准共享同一策略历史数据。', '',
              '[结构化结果](attribution.json) · [年度 CSV](yearly.csv) · [个股 CSV](securities.csv)', '']
    return '\n'.join(lines)


def write_outputs(result):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for entry, file in (('years', 'yearly.csv'), ('stocks', 'securities.csv')):
        items = [dict(carry=case['carry'], benchmark=case['benchmark'], **row)
                 for case in result['cases'] for row in case[entry]]
        with (OUT_DIR / file).open('w', newline='', encoding='utf-8') as stream:
            writer = csv.DictWriter(stream, list(items[0]))
            writer.writeheader()
            writer.writerows(items)
    (OUT_DIR / 'attribution.json').write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    (OUT_DIR / 'report.md').write_text(report(result), encoding='utf-8')


def main():
    require_runtime_guard()
    with forbid_http() as network:
        frozen = verify_frozen_locks(ROOT)
        receipts, lock = signed_archives()
        prior = load(OUT / 'attribution.json')
        factors = load_ch3(ROOT / 'data/external/ch3_factors.csv', 'decimal', 'daily')
        if factors.receipt.get('sha256') != prior['external_ch3']['sha256'] or frozen != prior['frozen_sha256']:
            raise ValueError('CH-3 or frozen inputs differ from the verified preceding analysis')
        source = verified_ch3_provenance(ROOT / 'data/external/ch3_factors.source.json', factors.receipt)
        coverage = source['checks'][WINDOW]
        paths, calendar = sealed.signed_inputs(ROOT)
        manifests = dict(PIT300=sealed.CN300_MANIFEST, ETF5=sealed.ETF5_MANIFEST, ETF9=sealed.ETF9_MANIFEST)
        if {key: digest(paths[key] / file) for key, file in manifests.items()} != lock['binding']['source_sha256']:
            raise ValueError('Market manifests differ from the Phase 25 lock')
        market, _, _, _, industries, _ = baseline_context(ROOT, paths, calendar)
        scores, forecasts, _, _ = locked_predictions(market, industries, models=(MODEL,))
        signed, p0, details, hist = signed_books()
        ledgers, opening, signed_paths = read_signed_paths(market, industries, signed, p0, details, hist, scores[MODEL], forecasts[MODEL])
        benchmark = benchmark_days(market, industries)

        def target(row):
            return row['window'] == WINDOW and int(row['capital']) == CAPITAL and row['model'] == MODEL and row['gate'] == GATE

        daily = defaultdict(list)
        daily_path = OUT / 'daily_attribution.csv.gz'
        for row in csv_rows(daily_path):
            if target(row):
                daily[row['carry'], row['benchmark']].append(row)
        aggregate = {(r['carry'], r['benchmark']): r for r in prior['results'] if target(r)}
        cases, selection = [], {}
        days = [day for day in calendar if FIRST <= day <= LAST and day in factors.values]
        if not days or (len(days), days[0], days[-1]) != (coverage['common_sessions'], coverage['common_first'], coverage['common_last']):
            raise ValueError('Common window does not match the verified author receipt')
        for carry in CARRIES:
            signed_oos = {day: row for day, row in signed_paths[carry].items() if FIRST <= day <= LAST}
            if days != list(signed_oos)[:len(days)]:
                raise ValueError('The matched dates must be an intact prefix of each signed OOS ledger')
            by_day = {row['day']: row for row in ledgers[carry]}
            restored = [by_day[day] for day in days]
            for bench in BENCHMARKS:
                prior_rows = daily[carry, bench]
                check_signed(prior_rows, signed_oos, aggregate[carry, bench])
                result, selection[carry, bench] = selection_sensitivity(restored, prior_rows[:len(days)], benchmark, bench,
                                                                        industries, market.stock.codes, factors.values)
                cases.append(dict(carry=carry, benchmark=bench, **result))
            print(f'{carry}: 200 万档签发账本和两套基准逐日核对通过', flush=True)

        x = np.array([factors.values[day][:3] for day in days])
        paired = []
        for bench in BENCHMARKS:
            diff = selection[GATE, bench] - selection['NO_GATE', bench]
            result = newey_west(diff, x, 20, FACTORS, 242)
            original, no_gate = (case for case in cases if case['benchmark'] == bench)
            linked_diff = original['effects']['selection']['remainder'] - no_gate['effects']['selection']['remainder']
            exclusions = set(original['without_pure_top3']['codes'])
            shared = {case['carry']: sum(stock['controlled'] for stock in case['stocks'] if stock['code'] not in exclusions)
                      for case in (original, no_gate)}
            paired.append(dict(benchmark=bench, linked_difference=linked_diff, excluded_codes=sorted(exclusions),
                               without_same_top3=shared, **result))
        if verify_frozen_locks(ROOT) != frozen or network['market_http_requests']:
            raise ValueError('Frozen identities changed or a market network request was attempted')
        originals = [case for case in cases if case['carry'] == GATE]
        year_shares = [next(y['controlled'] for y in case['years'] if y['year'] == '2023')
                       / case['effects']['selection']['remainder'] for case in originals]
        post_removal = [case['without_pure_top3'] for case in originals]
        robust = all(row['selection_remaining'] > 0 and row['selection_hac']['p'] < .05 for row in post_removal)
        decision = dict(standalone_forward=robust, text=(
            ('当前证据支持单列前瞻验证。' if robust else '当前证据不足以把 200 万档 `ORIGINAL_COST` 单列为新的前瞻验证路径。')
            + f'原带仓 2023 年贡献占全窗净余 {min(year_shares):.1%} 至 {max(year_shares):.1%}，'
            f'剔除纯选股前三后仅余 {pp(post_removal[0]["selection_remaining"])} / {pp(post_removal[1]["selection_remaining"])} pp。'
            '带仓对照、年份切片和个股剔除都使用既有历史留出样本。'))
        result = dict(coverage=dict(first=days[0], last=days[-1], sessions=len(days)), cases=cases, paired=paired,
                      carry_states=opening, ch3_sha256=factors.receipt['sha256'], market_coverage=market.coverage,
                      frozen_sha256=frozen, source_sha256=receipts | {daily_path.name: digest(daily_path)},
                      retraining=False, decision=decision, **network)
        write_outputs(result)
        print(f'{len(cases)} 组带仓与基准，{len(days)} 个共同会话。市场 HTTP 请求 {network["market_http_requests"]}。', flush=True)


if __name__ == '__main__':
    main()
