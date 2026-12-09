"""Reconcile and control signed Brinson contributions on the common CH-3 dates."""

import argparse
from collections import defaultdict
import csv
import gzip
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard, verify_frozen_locks
from research.lake.offline import digest, load
from research.v2.ch3_controlled_brinson import COMPONENTS, FACTORS, control_brinson, holm_adjust
from research.v2.external_style_attribution import active_link, load_ch3
from research.v2.phase26_attribution_ledger import CAPITALS, CASES, sealed, signed_archives, signed_books
from research.v2.sector_attribution import BENCHMARKS
from scripts.run_phase26_style_and_sector_attribution import HISTORY, OUT, verified_ch3_provenance


ROOT = sealed.ROOT
WINDOW, FIRST, LAST = HISTORY[-1]
OUT_DIR = OUT / 'ch3_controlled'
KEYS = ('capital', 'model', 'gate', 'benchmark')
PIECES = ('raw', 'ch3', 'remainder')
EFFECTS = (*COMPONENTS, 'net_active')
EFFECT_COLUMNS = tuple(f'{effect}_{piece}' for effect in EFFECTS for piece in PIECES)
LEDGER = ('prior_nav_cents', 'nav_cents', 'gross_cents')


def key_for(row):
    return (int(row['capital']), row['model'], row['gate'], row['benchmark'])


def read_primary_daily(path):
    result = defaultdict(list)
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as stream:
        for row in csv.DictReader(stream):
            if row['window'] == WINDOW and row['gate'] == row['carry']:
                result[key_for(row)].append(row)
    return result


def check_signed(rows, ledger, archived):
    if [row['day'] for row in rows] != list(ledger):
        raise ValueError('Archived Brinson dates differ from the signed OOS dates')
    for row in rows:
        day = row['day']
        prior, nav, gross = (int(row[name]) for name in LEDGER)
        if (prior, nav, gross) != ledger[day] or abs((nav - prior) / prior - float(row['portfolio_return'])) > 1e-12:
            raise ValueError(f'Archived Brinson differs from signed NAV or turnover on {day}')
    for a, b in zip(rows, rows[1:]):
        if a['nav_cents'] != b['prior_nav_cents']:
            raise ValueError(f'Signed NAV is discontinuous on {b["day"]}')

    weights = active_link([float(row['portfolio_return']) for row in rows], [float(row['benchmark_return']) for row in rows])
    anchors = {'bank_allocation': archived['bank']['allocation'],
               **{name: archived[name] for name in ('allocation', 'selection', 'interaction', 'friction')},
               'active_return': archived['net_active_return']}
    for name, value in anchors.items():
        linked = sum(weight * float(row[name]) for row, weight in zip(rows, weights, strict=True))
        if abs(value - linked) > 1e-10:
            raise ValueError(f'Daily {name} does not reproduce the previous full-window attribution')


def aligned_path(rows, factor_data):
    p, b = ([float(row[name]) for row in rows] for name in ('portfolio_return', 'benchmark_return'))
    components = []
    for row in rows:
        bank, total, selection, interaction, friction = (float(row[name]) for name in
                                                         ('bank_allocation', 'allocation', 'selection', 'interaction', 'friction'))
        components.append((bank, total - bank, selection, interaction, -friction))
    return control_brinson(p, b, components, [factor_data[day['day']][:3] for day in rows])


def write_tables(folder, summaries, daily_rows):
    window_extra = [f'{effect}_hac_alpha_annualized' for effect in ('bank_allocation', 'selection')]
    window_extra += [f'{effect}_hac_{field}' for effect in ('bank_allocation', 'selection')
                     for field in ('t', 'p', 'holm_p', 'ci95_low', 'ci95_high')]
    fields = [*KEYS, 'sessions', 'first', 'last', 'portfolio_net_return', 'benchmark_return', *EFFECT_COLUMNS, *window_extra]
    with (folder / 'windows.csv').open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        for row in summaries:
            flat = row | {f'{name}_{piece}': row['effects'][name][piece] for name in EFFECTS for piece in PIECES}
            for name in ('bank_allocation', 'selection'):
                stats = row['effects'][name]['hac']['alpha']
                low, high = stats['ci95']
                flat.update({f'{name}_hac_{k}': stats.get(k) for k in ('t', 'p', 'holm_p')})
                flat.update({f'{name}_hac_alpha_annualized': stats['estimate'], f'{name}_hac_ci95_low': low,
                             f'{name}_hac_ci95_high': high})
            writer.writerow({field: flat[field] for field in fields})

    fields = [*KEYS, 'day', *LEDGER, 'portfolio_return', 'benchmark_return', 'link_weight', *FACTORS, *EFFECT_COLUMNS]
    with gzip.open(folder / 'daily.csv.gz', 'wt', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(daily_rows)


def report(result):
    def pp(value):
        return f'{100 * value:+.2f}'

    def prob(p):
        return f'{p:.3f}' if p is not None else '—'

    def strategy(row):
        return 'ValueDiv' if row['model'] == sealed.MONTHLY else f'Ridge `{row["gate"]}`'

    bench = dict(zip(BENCHMARKS, ('等权', '流通市值'), strict=True))
    coverage, rows = result['coverage'], result['results']
    lines = ['# Phase 26 · CH‑3 控制后的银行配置与行业内选股', '',
             f'六条签发路径截到共同区间 **{coverage["first"]} 至 {coverage["last"]}，{coverage["sessions"]} 个交易日**。'
             f'原历史留出窗口末尾 {coverage["excluded_sessions"]} 个会话没有 CH‑3，未计入。'
             '沿用签发日账本及其每日 Brinson 明细，逐分核对净值和成交额，无模型重训或撮合回放。', '',
             '把银行配置、其他行业及现金配置、纯行业内选股、交互和负摩擦分别对同日 MKT、SMB、VMG 做带截距 OLS。'
             '每项原贡献拆成 `β × CH‑3` 和 `原贡献 − β × CH‑3`，后者保留截距和回归残差。'
             '主动收益是组合减基准，两端的无风险利率在相减时抵消。', '',
             '五项使用同一组因子和日期，因子拟合值逐日加总到净主动收益的 CH‑3 拟合值。'
             '所有项沿用共同窗口原组合财富前缀和原基准财富后缀的链接权重，原净主动收益等于 CH‑3 贡献加净余贡献。'
             '表中为累计百分点。HAC 检验针对未链接的日贡献截距，Bartlett 滞后 20 会话，按 242 期线性年化。'
             '两个目标效应分别在 12 组对比上做 Holm 校正。', '',
             '## 共同区间 Brinson 与风格残余', '',
             '| 资金 | 路径 | 基准 | 净主动 | 银行配置 原值 / CH‑3 / 净余 | 纯选股 原值 / CH‑3 / 净余 | 净主动 CH‑3 / 净余 |',
             '| ---: | --- | --- | ---: | ---: | ---: | ---: |']
    for row in rows:
        effect = row['effects']
        bank, selection, total = (effect[name] for name in ('bank_allocation', 'selection', 'net_active'))
        lines.append(f'| {row["capital"]:,} | {strategy(row)} | {bench[row["benchmark"]]} | {pp(total["raw"])} | '
                     + ' | '.join(' / '.join(pp(e[piece]) for piece in PIECES) for e in (bank, selection))
                     + f' | {pp(total["ch3"])} / {pp(total["remainder"])} |')
    lines += ['', '### 共同窗口完整 Brinson 归因', '',
              '| 资金 | 路径 | 基准 | 账户净收益 | 基准收益 | 总配置 | 纯选股 | 交互 | 摩擦净项 | 净主动 |',
              '| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for row in rows:
        effects = row['effects']
        values = (row['portfolio_net_return'], row['benchmark_return'],
                  effects['bank_allocation']['raw'] + effects['other_allocation']['raw'],
                  *(effects[name]['raw'] for name in ('selection', 'interaction', 'friction_effect', 'net_active')))
        lines.append(f'| {row["capital"]:,} | {strategy(row)} | {bench[row["benchmark"]]} | '
                     + ' | '.join(map(pp, values)) + ' |')
    lines += ['', '摩擦净项已带符号，与其余效应直接相加。', '',
              '## 控制后的截距检验', '',
              '| 资金 | 路径 | 基准 | 银行配置年化 α [95% CI]（pp） | p / Holm p | 纯选股年化 α [95% CI]（pp） | p / Holm p |',
              '| ---: | --- | --- | ---: | ---: | ---: | ---: |']
    for row in rows:
        parts = []
        for name in ('bank_allocation', 'selection'):
            alpha = row['effects'][name]['hac']['alpha']
            lo, hi = map(pp, alpha['ci95'])
            parts.extend((f'{pp(alpha["estimate"])} [{lo}, {hi}]', f'{prob(alpha["p"])} / {prob(alpha.get("holm_p"))}'))
        lines.append(f'| {row["capital"]:,} | {strategy(row)} | {bench[row["benchmark"]]} | ' + ' | '.join(parts) + ' |')

    def significant_positive(name):
        return [row for row in rows if row['effects'][name]['hac']['alpha']['estimate'] > 0
                and row['effects'][name]['hac']['alpha'].get('holm_p', 1.) < .05]

    bank, selection = (significant_positive(name) for name in ('bank_allocation', 'selection'))
    positive_selection = sum(row['effects']['selection']['remainder'] > 0 for row in rows)
    stable = [row for row in selection if row['benchmark'] == BENCHMARKS[0] and
              any(key_for(row)[:3] == key_for(other)[:3] and other['benchmark'] == BENCHMARKS[1] for other in selection)]
    lines += ['', '[窗口 CSV](windows.csv) · [逐日归因 CSV](daily.csv.gz) · [结构化结果](attribution.json)', '',
              f'逐日对账最大绝对误差为 `{max(row["max_abs_daily_reconciliation_error"] for row in rows):.3g}`，'
              f'市场 HTTP 请求 {result["market_http_requests"]}。', '', '## 行业中性化研发判断', '',
              f'控制 CH‑3 后，银行配置有 {len(bank)}/{len(rows)} 组正截距通过 Holm 5% 门槛。'
              f'纯行业内选股的累计净余在 {positive_selection}/{len(rows)} 组为正，正截距通过校正的为 {len(selection)}/{len(rows)} 组。'
              + ('维持暂缓通用行业中性化版本研发的判断。' if len(selection) < len(rows) else '共同窗口有一致的正向纯选股证据。')
              + '该结果限于历史留出期和签发静态行业分类。CH‑3 与行业配置的重叠按线性拟合扣除，净余仍可能含其他系统性暴露。', '']
    for row in stable:
        lines += [f'{row["capital"]:,} 元档 {strategy(row)} 的纯选股正截距在两套基准下均通过校正，可单独进入前瞻验证。', '']
    return '\n'.join(lines)


def main():
    require_runtime_guard()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ch3-path', type=Path, default=ROOT / 'data/external/ch3_factors.csv')
    parser.add_argument('--ch3-provenance', type=Path, default=ROOT / 'data/external/ch3_factors.source.json')
    args = parser.parse_args()
    with forbid_http() as network:
        frozen = verify_frozen_locks(ROOT)
        source = OUT / 'daily_attribution.csv.gz'
        previous_path = OUT / 'attribution.json'
        previous = load(previous_path)
        factors = load_ch3(args.ch3_path, 'decimal', 'daily')
        if factors.receipt.get('sha256') != previous['external_ch3'].get('sha256') or previous['external_ch3']['status'] != 'AVAILABLE':
            raise ValueError('Common-date analysis needs the verified daily CH-3 file used by the preceding attribution')
        provenance = verified_ch3_provenance(args.ch3_provenance, factors.receipt)
        signed_receipts, _ = signed_archives()
        signed, *_ = signed_books()
        daily = read_primary_daily(source)
        originals = {key_for(row): row for row in previous['results'] if row['window'] == WINDOW and row['carry'] == row['gate']}
        expected = {(capital, model, gate, benchmark) for capital in CAPITALS for model, gate in CASES for benchmark in BENCHMARKS}
        if daily.keys() != expected or originals.keys() != expected or previous['frozen_sha256'] != frozen:
            raise ValueError('Primary case coverage or frozen identity differs from the signed attribution')
        checked = provenance['checks'][WINDOW]
        summaries, daily_output = [], []
        for key in daily:
            ledger = {day: values for day, values in signed[key[:3]].items() if FIRST <= day <= LAST}
            check_signed(daily[key], ledger, originals[key])
            days = [day for day in ledger if day in factors.values]
            excluded = sorted(ledger.keys() - factors.values.keys())
            if (not days or days != list(ledger)[:len(days)] or len(days) != checked['common_sessions']
                    or (days[0], days[-1], excluded) != (checked['common_first'], checked['common_last'], checked['unmatched_sessions'])):
                raise ValueError('The signed calendar does not match the verified contiguous CH-3 interval')
            rows = daily[key][:len(days)]
            summary, (weights, *pieces) = aligned_path(rows, factors.values)
            identity = dict(zip(KEYS, key, strict=True))
            summaries.append(identity | summary | dict(sessions=len(days), first=days[0], last=days[-1]))
            for i, row in enumerate(rows):
                record = identity | {k: row[k] for k in ('day', *LEDGER, 'portfolio_return', 'benchmark_return')}
                record.update(zip(FACTORS, factors.values[row['day']][:3], strict=True))
                record['link_weight'] = weights[i]
                record.update({f'{name}_{piece}': values[i, j] for j, name in enumerate(EFFECTS)
                               for piece, values in zip(PIECES, pieces, strict=True)})
                daily_output.append(record)
        for effect in ('bank_allocation', 'selection'):
            holm_adjust(summaries, effect)
        if verify_frozen_locks(ROOT) != frozen or network['market_http_requests']:
            raise ValueError('Frozen identities changed or a market network request was attempted')
        result = dict(coverage=dict(sessions=checked['common_sessions'], first=checked['common_first'],
                                    last=checked['common_last'], excluded_sessions=len(checked['unmatched_sessions'])),
                      ch3=factors.receipt, source_sha256={source.name: digest(source), previous_path.name: digest(previous_path),
                                                        **signed_receipts}, market_coverage_preceding_run=previous['market_coverage'],
                      frozen_sha256=frozen, results=summaries, retraining=False, **network)
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        write_tables(OUT_DIR, summaries, daily_output)
        (OUT_DIR / 'attribution.json').write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        (OUT_DIR / 'report.md').write_text(report(result), encoding='utf-8')
        print(f'{len(summaries)} 组对比，{len(daily_output)} 行。市场 HTTP 请求 {network["market_http_requests"]}。')


if __name__ == '__main__':
    main()
