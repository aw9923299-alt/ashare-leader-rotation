"""Attribute signed ValueDiv and 11-factor Ridge stock sleeves without refitting.

Forward bundle fields are calendar, books, days, and pool_style_returns. Each book
identifies capital/model/gate/carry, and contains ledger rows and signed_daily
tuples (day, prior NAV, closing NAV, turnover), all in cents. Ledger rows use the
same fields as phase26_attribution_ledger.replay, with security codes as keys.
Each day gives industries, classification, industry_evidence, eligible/priced/
cap_weighted counts, and both benchmarks. Each benchmark has overnight and
intraday maps from industry to [weight, return contribution]. Supply the bundle's
published SHA-256 separately. The calendar should extend beyond month ends that
are to be included in monthly regressions.
"""

import argparse
import csv
from datetime import date
import gzip
import json
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard, verify_frozen_locks
from research.lake.offline import digest, load
from research.v2.external_style_attribution import EFFECTS, PENDING, ch3_attribution, load_ch3
from research.v2.phase20_satellite import baseline_context
from research.v2.phase25_arena import STYLE_NAMES, in_project_style_attribution, style_returns
from research.v2.phase26_attribution_ledger import (
    CAPITALS, CASES, OOS_FIRST, P0, check_holdings, csv_rows, locked_predictions, replay, sealed, signed_archives, signed_books,
)
from research.v2.sector_attribution import BANK, BENCHMARKS, benchmark_days, decompose, summarize


ROOT = sealed.ROOT
OUT = ROOT / 'reports/phase26_style_and_sector_attribution'
HISTORY = (('IS', '2016-01-04', '2023-01-20'), ('Historical OOS', OOS_FIRST, '2026-11-20'))
PK = ('capital', 'model', 'gate', 'carry', 'window', 'benchmark')
DAILY = (*PK, 'day', 'prior_nav_cents', 'nav_cents', 'gross_cents', 'portfolio_return', 'benchmark_return',
         'active_return', *EFFECTS, 'friction', 'bank_allocation', 'bank_weight', 'bank_benchmark_weight',
         'fees_cents', 'slippage_cents', 'dividend_tax_cents', 'cash_interest_cents', 'residual', 'held_shares',
         'eligible', 'priced', 'cap_weighted', 'classification')
WINDOW = (*PK, 'first', 'last', 'sessions', 'portfolio_net_return', 'benchmark_return', 'net_active_return',
          *EFFECTS, 'friction', 'bank_allocation', 'bank_share_of_net_active', 'selection_share_of_net_active',
          'bank_mean', 'bank_peak', 'bank_above50', 'bank_above80', 'bank_net_security_contribution',
          'net_active_without_top3', 'selection_hac_t', 'selection_hac_p', 'ch3_status', 'ch3_n',
          'ch3_overlap_first', 'ch3_overlap_last', 'ch3_unmatched_strategy_periods', 'ch3_annual_mean_excess',
          'ch3_annual_alpha', 'ch3_annual_mkt_rf', 'ch3_annual_smb', 'ch3_annual_vmg', 'max_abs_identity_error')


def verify_phase26(rows, p0, details, capital, gate, industries, trace):
    part = [row for row in rows if row['day'] >= OOS_FIRST]
    if [row['day'] for row in part] != sorted(p0):
        raise ValueError('Phase 26 date axis differs')
    for row in part:
        equity = tuple(row[key] for key in ('prior_nav_cents', 'nav_cents', 'gross_cents'))
        bank = sum(v for code, v in row['close_marks'].items() if industries[code] == BANK)
        prev_bank, fills = details[capital, gate, row['day']]
        if equity != p0[row['day']] or row['fills'] != fills or not np.isclose(bank / row['nav_cents'] * 100, prev_bank, rtol=0, atol=1e-12):
            raise ValueError(f'Phase 26 NAV, turnover, fill counts or bank weight differ on {row["day"]}')
        if trace and trace[row['day']] != row['held_shares']:
            raise ValueError(f'Phase 26 signed detailed holding shares differ on {row["day"]}')


def historical_inputs():
    receipts, lock = signed_archives()
    paths, calendar = sealed.signed_inputs(ROOT)
    manifests = dict(PIT300=sealed.CN300_MANIFEST, ETF5=sealed.ETF5_MANIFEST, ETF9=sealed.ETF9_MANIFEST)
    if {key: digest(paths[key] / name) for key, name in manifests.items()} != lock['binding']['source_sha256']:
        raise ValueError('Market manifests differ from the Phase 25 lock')
    market, _, _, _, industry, _ = baseline_context(ROOT, paths, calendar)
    scores, expected, features, value_hashes = locked_predictions(market, industry)
    proxy = dict(zip(calendar, style_returns(market, features, len(calendar)), strict=True))
    benchmark = benchmark_days(market, industry)
    books, p0, details, histograms = signed_books()
    idx = {code: i for i, code in enumerate(market.stock.codes)}
    trace_path = P0 / 'median_placebo_attribution/daily.csv'
    trace = {row['day']: {idx[code]: int(n) for code, n in (term.split(':') for term in row['held'].split())}
             for row in csv_rows(trace_path) if row['run'] == 'A'}
    receipts[trace_path.relative_to(ROOT).as_posix()] = digest(trace_path)
    cases = {}
    for capital in CAPITALS:
        for model, gate in CASES:
            key = capital, model, gate
            rows = replay(market, industry, capital, gate, scores[model], expected[model], books[key])
            check_holdings(rows, market, histograms[key])
            if model == sealed.RIDGE and gate == 'NO_GATE':
                verify_phase26(rows, p0[capital, gate], details, capital, gate, industry, trace if capital == CAPITALS[0] else {})
            cases[*key, gate] = rows
        gate, model = 'ORIGINAL_COST', sealed.RIDGE
        published = {day: row for day, row in books[capital, model, 'NO_GATE'].items() if day < OOS_FIRST}
        rows = replay(market, industry, capital, gate, scores[model], expected[model], published | p0[capital, gate], carry_gate='NO_GATE')
        verify_phase26(rows, p0[capital, gate], details, capital, gate, industry, {})
        carry = next(row for row in rows if row['day'] == HISTORY[0][2])
        checkpoint = load(P0 / 'checkpoints.json')[str(capital)]
        checkpoint_shares = {idx[p['code']]: p['shares'] for p in checkpoint['positions']}
        if (carry['held_shares'] != checkpoint_shares or carry['nav_cents'] != checkpoint['nav_cents']
                or carry['cash_cents'] != checkpoint['cash_cents'] or carry['receivable_cents'] != checkpoint['receivable_cents'][0]):
            raise ValueError(f'Phase 26 carry checkpoint differs for {capital}')
        cases[capital, model, gate, 'NO_GATE'] = [row for row in rows if row['day'] >= OOS_FIRST]
        print(f'{capital}: 三条主路径和 Phase 26 带仓补充路径逐日按分通过', flush=True)
    return cases, benchmark, industry, market.stock.codes, proxy, calendar, dict(
        evidence_sha256=receipts, market_coverage=market.coverage, decision_months=value_hashes,
        reconstructed_main_books=6, conditional_carry_books=2, retraining=False,
        matched_holding_detail_sessions=len(trace), industry_basis=market.stock.panel['manifest']['industry_basis'],
        verified_versioned_industry_sessions=0)


def forward_inputs(path, sha):
    if digest(path) != sha:
        raise ValueError('Forward evidence SHA-256 differs from the operator-provided signed digest')
    data = load(path)
    calendar = data['calendar']
    if calendar != sorted(set(calendar)) or any(date.fromisoformat(day).isoformat() != day for day in calendar):
        raise ValueError('Forward evidence needs a unique ascending exchange calendar')
    cases = {}
    for book in data['books']:
        key = tuple(book[name] for name in PK[:4])
        ledger = book['ledger']
        receipt = [[r['day'], r['prior_nav_cents'], r['nav_cents'], r['gross_cents']] for r in ledger]
        if key in cases or receipt != book['signed_daily']:
            raise ValueError(f'Forward evidence duplicate or signed daily mismatch: {key}')
        cases[key] = ledger
    if len(cases) != 6 or cases.keys() != {(c, m, g, g) for c in CAPITALS for m, g in CASES}:
        raise ValueError('Forward evidence must contain the six registered strategy and capital paths')
    for day, market in data['days'].items():
        if market['classification'] == 'PIT_VERSIONED' and not market.get('industry_evidence'):
            raise ValueError(f'Forward PIT industry classification needs version evidence on {day}')
    return cases, data['days'], None, None, data['pool_style_returns'], calendar


def build_results(inputs, periods, factors, detail_writer):
    cases, market_days, static_industry, codes, proxies, calendar = inputs
    output = []
    for (capital, model, gate, carry), ledger in cases.items():
        axis = [r['day'] for r in ledger]
        if axis != sorted(set(axis)) or any(a['nav_cents'] != b['prior_nav_cents'] for a, b in zip(ledger, ledger[1:])):
            raise ValueError(f'Invalid signed ledger chronology for {model}/{gate}/{capital}')
        for window, first, last in periods:
            if window == 'IS' and carry != gate:
                continue
            if calendar[0] > first or calendar[-1] < last:
                raise ValueError(f'Exchange calendar does not cover the requested {window} window')
            rows = [row for row in ledger if first <= row['day'] <= last]
            dates = [row['day'] for row in rows]
            if not dates or dates != [day for day in calendar if first <= day <= last]:
                raise ValueError(f'Incomplete signed daily reconciliation for {model}/{gate}/{capital}/{window}')
            book_returns = {r['day']: (r['nav_cents'] - r['prior_nav_cents']) / r['prior_nav_cents'] for r in rows}
            ch3 = ch3_attribution(book_returns, factors, calendar)
            x = np.asarray([proxies.get(day, [np.nan] * len(STYLE_NAMES)) for day in dates])
            proxy = in_project_style_attribution(np.array(list(book_returns.values())), x)
            for name in BENCHMARKS:
                identifier = dict(zip(PK, (capital, model, gate, carry, window, name), strict=True))
                attribution = []
                classification = {'STATIC_SNAPSHOT': 0, 'PIT_VERSIONED': 0}
                sector_labels = {}
                for row in rows:
                    day = row['day']
                    data = market_days[day]
                    industries = static_industry if static_industry is not None else data['industries']
                    # Label ranked securities with their classification at the last qualifying observation.
                    sector_labels.update({c: industries[c] for c in row['net_stock_pnl']})
                    result = decompose(row, data['benchmarks'][name], industries)
                    attribution.append(result)
                    classification[data['classification']] += 1
                    holdings = ' '.join(f'{codes[c] if codes is not None else c}:{n}' for c, n in sorted(row['held_shares'].items()))
                    daily = identifier | row | data | result | dict(
                        bank_allocation=result['effects'].get(BANK, (0.,) * 3)[0], held_shares=holdings)
                    detail_writer.writerow({key: daily[key] for key in DAILY})
                result = summarize(rows, attribution, sector_labels)
                for key in ('top3', 'bottom3', 'securities'):
                    for security in result[key]:
                        if codes is not None:
                            security['code'] = codes[security['code']]
                output.append(identifier | result | dict(first=dates[0], last=dates[-1], sessions=len(rows), ch3=ch3,
                                                         pool_style=proxy, classification_sessions=classification))
    return output


def write_window_csv(path, rows):
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, WINDOW)
        writer.writeheader()
        for row in rows:
            inference = row['selection_hac'].get('alpha', {})
            ch3 = row['ch3']
            annual = ch3.get('annual_factor_contribution', {})
            flat = row | {f'bank_{name}': value for name, value in row['bank'].items()} | dict(
                selection_hac_t=inference.get('t'), selection_hac_p=inference.get('p'), ch3_status=ch3['status'],
                ch3_n=ch3.get('n'), ch3_overlap_first=ch3.get('overlap_first'), ch3_overlap_last=ch3.get('overlap_last'),
                ch3_unmatched_strategy_periods=ch3.get('unmatched_strategy_periods'),
                ch3_annual_mean_excess=ch3.get('annual_mean_excess'), ch3_annual_alpha=ch3.get('alpha', {}).get('estimate'),
                ch3_annual_mkt_rf=annual.get('mkt_rf'), ch3_annual_smb=annual.get('smb'), ch3_annual_vmg=annual.get('vmg'))
            writer.writerow({key: flat[key] for key in WINDOW})


def verified_ch3_provenance(path, receipt):
    evidence = load(path)
    workbook, normalized = evidence['workbook'], evidence['normalized_csv']
    if (any(normalized[field] != receipt[key] for field, key in (('sha256', 'sha256'), ('unit', 'source_unit'), ('frequency', 'frequency')))
            or any(workbook[field] != receipt[key] for field, key in (('first', 'first'), ('last', 'last'), ('rows', 'rows')))
            or digest(path.parent / workbook['file']) != workbook['sha256']):
        raise ValueError('CH-3 source evidence does not bind the provided CSV and original workbook')
    return evidence


def pct(value):
    return f'{100 * value:+.2f}'


def report(result):
    ch3 = result['external_ch3']
    rows = result['results']
    coverage = result['market_coverage']
    lines = ['# Phase 26 · ValueDiv / 11 因子 Ridge 风格与行业归因', '',
             f'**外部 CH‑3 状态 `{ch3["status"]}`。** 路径 `{ch3["path"]}`。'
             f'预期列 `{", ".join(ch3["expected_columns"])}`，接受官方 MKT、SMB、VMG、RF 等列名映射。', '']
    if ch3['status'] != PENDING:
        lines += [f'文件覆盖 {ch3["first"]} 至 {ch3["last"]}，有效 {ch3["valid_rows"]} 行，{ch3["frequency"]}，'
                  f'原单位 `{ch3["source_unit"]}`（{ch3["unit_basis"]}），回归使用小数。SHA‑256 `{ch3["sha256"]}`。', '']
    if source := ch3.get('provenance'):
        book = source['workbook']
        lines += [f'采用合著者机构公开发布的 `{source["release_id"]}` 日频工作簿，'
                  f'原始列为 `{", ".join(book["columns"])}`，工作簿 SHA‑256 `{book["sha256"]}`。'
                  f'用同批月频工作簿和论文 2000–2016 年统计核对收益单位。 '
                  f'[Stambaugh 数据页]({source["author_page"]}) · [发布页]({source["release_page"]}) · '
                  f'[日频工作簿]({book["url"]}) · [原论文]({source["paper_url"]})', '']
    lines += ['**行业内选股结论受静态分类边界约束。** 签发 `stock_basic` 分类没有历史生效日。'
              'IS（2016-01-04 至 2023-01-20）与 Historical OOS（2023-01-30 至 2026-11-20）的可验证历史行业版本覆盖均为 0 会话，'
              '静态分类分别覆盖 1,717 和 926 会话。'
              'Phase 20 已披露月内成员变动和原始公告时点缺口，PR #28 明确未接纳历史行业记录。', '',
              '六条主路径使用 Phase 25 连续账本。Ridge 的 `ORIGINAL_COST` 另列 Phase 26 从 `NO_GATE` 的 IS 末仓分叉路径。'
              '用已封存的系数和校准值恢复持仓，没有重新拟合。每日起讫净值、成交额和证券损益按分核对。'
              '另核对六条主路径的留出持仓次数与收盘价分布，以及 Phase 26 冻结对照中的成交笔数、银行权重及 45 万 `NO_GATE` 的逐日股数。', '',
              f'本次独立读取签发 PIT 面板，`stock_issues={coverage["stock_issues"]}`、`etf_issues={coverage["etf_issues"]}`、'
              f'`production_replay={coverage["production_replay"]}`。覆盖 {coverage["stock_coverage"]["stocks"]} 只股票、'
              f'{coverage["stock_coverage"]["sessions"]:,} 个市场会话。ETF 行数、最早最晚观察日和可用时点见 JSON。'
              f'市场 HTTP 请求 {result["market_http_requests"]}。每日 Brinson 最大绝对误差 '
              f'{max(row["max_abs_identity_error"] for row in rows):.3g}。', '',
              '## Brinson 主动收益', '',
              '等权和流通市值加权基准每天以此前收盘的 `PIT300_ex688` 动态成员重置，停牌股用签发估值，'
              '流通市值使用此前最近已观测值。没有可用前收、开盘或收盘估值的成员剔除。'
              '基准计常规税前分红、送转和退市末价。分红现金日内持有，未在除息开盘再投入。'
              '账户专属权益、受限成交及实际费用由签发账本计入。', '',
              '前收至开盘和开盘至收盘分别按实际持仓分解。开盘成交后的权重按未扣费开盘权益计，现金及应收作为零毛收益项。'
              '无基准权重的证券行业用基准总收益作参照，相关差额进入交互。'
              '隔夜项乘基准日内增长因子，日内项乘组合隔夜毛增长因子，再扣实际佣金、印花、过户、滑点及股息税并加现金利息。'
              '跨日用组合前缀和基准后缀财富因子链接，合计回到组合和基准的期末净收益差。表内单位为百分点。', '',
              '| 窗口 | 资金 | 路径 | 基准 | 策略净收益 | 基准收益 | 净主动 | 配置 | 银行配置 | 选股 | 交互 | 摩擦扣减 | 剔除 Top‑3 后主动 |',
              '| --- | ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    bench_label = dict(zip(BENCHMARKS, ('等权', '流通市值'), strict=True))

    def label(row):
        if row['model'] == sealed.MONTHLY:
            return 'ValueDiv'
        return f'Ridge {row["gate"]}' + ('（NO_GATE 带仓）' if row['carry'] != row['gate'] else '')

    for row in rows:
        numbers = [row[k] for k in ('portfolio_net_return', 'benchmark_return', 'net_active_return', 'allocation')]
        numbers += [row['sectors'].get(BANK, {}).get('allocation', 0)]
        numbers += [row[k] for k in ('selection', 'interaction', 'friction', 'net_active_without_top3')]
        lines.append(f'| {row["window"]} | {row["capital"]:,} | {label(row)} | {bench_label[row["benchmark"]]} | '
                     + ' | '.join(map(pct, numbers)) + ' |')
    lines += ['', '## 45 万档历史留出期的来源份额', '',
              '份额以期末净主动收益为分母。HAC 区间检验未链接的日均纯选股效应，按 242 会话线性年化。', '',
              '| 路径 | 基准 | 银行配置占净主动 | 纯选股占净主动 | 纯选股年化 95% CI (pp) |',
              '| --- | --- | ---: | ---: | ---: |']
    for row in rows:
        if row['window'] == 'Historical OOS' and row['capital'] == CAPITALS[0]:
            bank, selection = row['bank']['share_of_net_active'], row['selection_share_of_net_active']
            low, high = row['selection_hac']['alpha']['ci95']
            shares = ' | '.join(f'{value:.1%}' if value is not None else '—' for value in (bank, selection))
            lines.append(f'| {label(row)} | {bench_label[row["benchmark"]]} | {shares} | [{pct(low)}, {pct(high)}] |')
    lines += ['', '## 银行仓位与个股集中度', '',
              '银行权重用实际收盘银行市值除以账本净权益。证券贡献使用实际盯市和权益，扣除该证券撮合费用、滑点和逐笔可归属股息税。'
              '其余税息单列。个股括号为占组合总净收益的比例，亏损期保留分母符号。'
              '剔除 Top‑3 只从链接后的主动收益扣除这三只的账本贡献，不替换持仓，也不重跑撮合。', '',
              '| 窗口 | 资金 | 路径 | 银行均值 / 峰值 | >50% / >80% | Top‑3 | Bottom‑3 |',
              '| --- | ---: | --- | --- | --- | --- | --- |']

    def stocks(group):
        return '、'.join(f'{s["code"]} ({s["pct_of_net_return"]:+.1f}%)' if s['pct_of_net_return'] is not None
                        else s['code'] for s in group) or '—'

    for row in rows:
        if row['benchmark'] != BENCHMARKS[0]:
            continue
        bank = row['bank']
        lines.append(f'| {row["window"]} | {row["capital"]:,} | {label(row)} | {bank["mean"]:.1%} / {bank["peak"]:.1%} | '
                     f'{bank["above50"]:.1%} / {bank["above80"]:.1%} | {stocks(row["top3"])} | {stocks(row["bottom3"])} |')
    lines += ['', '## 外部 CH‑3 与池内五代理', '',
              'CH‑3 以股票袖子费后收益减 RF 回归。月频使用完整自然月的日收益复利，截窗不完整月份排除。'
              '年化 α 采用日频 242 或月频 12 期线性年化，Newey–West Bartlett 滞后分别为 20 或 3。'
              '池内五代理沿用原日频口径和 20 日 HAC。两套暴露可能重叠，不能与行业配置份额直接相加。', '',
              '| 窗口 | 资金 | 路径 | CH‑3 α % / HAC t / n | 池内 α % / HAC t / n |',
              '| --- | ---: | --- | --- | --- |']
    for row in rows:
        if row['benchmark'] != BENCHMARKS[0]:
            continue
        ext, own = row['ch3'], row['pool_style']
        chi = (f'{pct(ext["alpha"]["estimate"])} / {ext["alpha"]["t"]} / {ext["n"]}'
               if ext['status'] == 'EVALUATED' else ext['status'])
        legacy = (f'{pct(own["alpha_annualized"])} / {own["alpha_hac_t"]} / {own["sessions"]}'
                  if own['status'] == 'evaluated' else own['status'])
        lines.append(f'| {row["window"]} | {row["capital"]:,} | {label(row)} | {chi} | {legacy} |')
    evaluated = [row for row in rows if row['benchmark'] == BENCHMARKS[0] and row['ch3']['status'] == 'EVALUATED']
    if evaluated:
        lines += ['', '| 窗口 | 资金 | 路径 | 共同期 | α p / 95% CI % | 市场 β (t) | 规模 β (t) | 价值 β (t) | 调整 R² |',
                  '| --- | ---: | --- | --- | --- | ---: | ---: | ---: | ---: |']
        for row in evaluated:
            ext = row['ch3']
            alpha = ext['alpha']
            low, high = map(pct, alpha['ci95'])
            betas = ' | '.join(f'{b["estimate"]:.3f} ({b["t"]:.2f})' if b['t'] is not None else f'{b["estimate"]:.3f} (—)'
                               for b in ext['betas'].values())
            quality = f'{ext["adjusted_r2"]:.3f}' if ext['adjusted_r2'] is not None else '—'
            lines.append(f'| {row["window"]} | {row["capital"]:,} | {label(row)} | {ext["overlap_first"]} 至 {ext["overlap_last"]} | '
                         f'{alpha["p"]} / [{low}, {high}] | {betas} | {quality} |')
        lines += ['', '### CH‑3 年化收益贡献', '',
                  '共同样本上的平均费后超无风险收益等于 α 与三个 β × 平均因子收益之和，按日频 242 期或月频 12 期线性年化。'
                  '表中单位为百分点，统计区间与 Brinson 净主动收益的基准及累计口径不同。', '',
                  '| 窗口 | 资金 | 路径 | 未匹配期数 | 市场 MKT | 规模 SMB | 价值 VMG | α | 超无风险收益 |',
                  '| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |']
        for row in evaluated:
            ext = row['ch3']
            contributions = [ext['annual_factor_contribution'][name] for name in ('mkt_rf', 'smb', 'vmg')]
            contributions.extend((ext['alpha']['estimate'], ext['annual_mean_excess']))
            lines.append(f'| {row["window"]} | {row["capital"]:,} | {label(row)} | {ext["unmatched_strategy_periods"]} | '
                         + ' | '.join(map(pct, contributions)) + ' |')
    lines += ['', '[结构化结果](attribution.json) · [窗口汇总 CSV](window_attribution.csv) · [逐日持仓及归因 CSV](daily_attribution.csv.gz)', '',
              '外部文件到位后，用 `--ch3-path` 指定本地路径。Forward OOS 用 `--forward-start`、`--forward-end`、'
              '`--forward-bundle` 和 `--forward-sha256` 传入新签发的日账本和基准证据。输入格式见脚本模块说明。', '']
    if any(row['window'] == 'Forward OOS' for row in rows):
        counts = sorted({(row['first'], row['last'], row['classification_sessions']['PIT_VERSIONED'],
                          row['classification_sessions']['STATIC_SNAPSHOT']) for row in rows if row['window'] == 'Forward OOS'})
        lines += [f'Forward OOS {first} 至 {last} 可验证历史行业版本 {pit} 会话，静态分类 {static} 会话。'
                  for first, last, pit, static in counts] + ['']
    lines += ['## 研发裁决', '']
    main = [row for row in rows if row['capital'] == CAPITALS[0] and row['carry'] == row['gate']]
    oos = [row for row in main if row['window'] == 'Historical OOS']
    supported = sum(row['selection_hac'].get('alpha', {}).get('ci95', [0])[0] > 0 for row in main)
    bank_major = sum(row['net_active_return'] > 0 and row['sectors'].get(BANK, {}).get('allocation', 0) > row['net_active_return'] / 2 for row in oos)
    positive_after = sum(row['net_active_without_top3'] > 0 for row in oos)
    shares = [row['bank']['share_of_net_active'] for row in oos if row['bank']['share_of_net_active'] is not None]
    bank_range = f'银行配置份额为 {min(shares):.1%} 至 {max(shares):.1%}。' if shares else ''
    style_identified = sum(row['ch3']['status'] == 'EVALUATED' for row in oos)
    lines += [f'**A．价值与银行驱动。** 45 万档历史留出期的 {len(oos)} 组主路径 × 基准中，'
              f'{bank_major} 组的银行配置贡献超过正净主动收益的一半。{bank_range}'
              + ('外部 CH‑3 无可用回归，价值和规模风格的独立份额尚不可识别。' if not style_identified else
                 '价值和规模的平均风格贡献见 CH‑3 回归明细。'), '',
              f'**B．行业中性化研发证据。** 45 万档 {supported}/{len(main)} 组 IS 或历史留出对比的纯选股效应 HAC 95% 区间下界为正。'
              f'历史留出剔除 Top‑3 后，{positive_after}/{len(oos)} 组仍有正净主动收益。'
              + ('目前缺乏足够独立证据支持投入行业中性化版本研发。' if supported != len(main) or positive_after != len(oos)
                 else '样本内和历史留出的一致性值得前瞻检验。')
              + '历史行业采用静态映射，当前结论还需用未来已验证行业版本和独立前瞻样本复核。', '']
    return '\n'.join(lines)


def main():
    require_runtime_guard()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ch3-path', type=Path, default=ROOT / 'data/external/ch3_factors.csv')
    parser.add_argument('--ch3-provenance', type=Path, help='Source receipt binding the normalized CSV to its original workbook')
    parser.add_argument('--ch3-unit', choices=('auto', 'decimal', 'percent'), default='auto')
    parser.add_argument('--ch3-frequency', choices=('auto', 'daily', 'monthly'), default='auto')
    parser.add_argument('--forward-start', type=date.fromisoformat)
    parser.add_argument('--forward-end', type=date.fromisoformat)
    parser.add_argument('--forward-bundle', type=Path)
    parser.add_argument('--forward-sha256')
    parser.add_argument('--out', type=Path, default=OUT)
    args = parser.parse_args()
    forward = (args.forward_start, args.forward_end, args.forward_bundle, args.forward_sha256)
    if any(forward) and (not all(forward) or not date.fromisoformat(HISTORY[-1][-1]) < args.forward_start <= args.forward_end):
        parser.error('Forward OOS requires a future start/end and a signed --forward-bundle/--forward-sha256')
    out = args.out.resolve()
    if out.is_relative_to(ROOT / 'reports') and not out.is_relative_to(OUT):
        parser.error('Choose the dedicated attribution report directory or a directory outside the signed reports tree')
    with forbid_http() as network:
        frozen = verify_frozen_locks(ROOT)
        factors = load_ch3(args.ch3_path, args.ch3_unit, args.ch3_frequency)
        if args.ch3_provenance and factors.receipt['status'] != PENDING:
            factors.receipt['provenance'] = verified_ch3_provenance(args.ch3_provenance, factors.receipt)
        print(json.dumps(factors.receipt, ensure_ascii=False), flush=True)
        *historical, receipt = historical_inputs()
        out.mkdir(parents=True, exist_ok=True)
        with gzip.open(out / 'daily_attribution.csv.gz', 'wt', encoding='utf-8', newline='') as stream:
            writer = csv.DictWriter(stream, DAILY)
            writer.writeheader()
            rows = build_results(historical, HISTORY, factors, writer)
            if all(forward):
                future = forward_inputs(args.forward_bundle, args.forward_sha256)
                span = ('Forward OOS', args.forward_start.isoformat(), args.forward_end.isoformat())
                rows += build_results(future, (span,), factors, writer)
                receipt['forward_evidence_sha256'] = args.forward_sha256
        if verify_frozen_locks(ROOT) != frozen or network['market_http_requests']:
            raise ValueError('Frozen identities changed or a market network request was attempted')
        result = dict(receipt, external_ch3=factors.receipt, results=rows, frozen_sha256=frozen, **network)
        (out / 'attribution.json').write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        write_window_csv(out / 'window_attribution.csv', rows)
        (out / 'report.md').write_text(report(result), encoding='utf-8')
        print(f'{len(rows)} 个路径×窗口×基准结果。最大逐日恒等式误差 '
              f'{max(row["max_abs_identity_error"] for row in rows):.3g}。市场 HTTP {network["market_http_requests"]}。', flush=True)


if __name__ == '__main__':
    main()
