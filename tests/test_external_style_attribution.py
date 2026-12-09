import csv
from datetime import date, timedelta
from hashlib import sha256
from io import StringIO
import json

import numpy as np
import pytest

from research.v2.ch3_controlled_brinson import COMPONENTS, control_brinson, holm_adjust
from research.v2.external_style_attribution import (
    PENDING, Factors, active_link, ch3_attribution, compound, load_ch3,
)
from research.v2.phase26_attribution_ledger import CAPITALS, CASES
from research.v2.sector_attribution import BENCHMARKS, decompose, selection_by_security, summarize
from scripts.run_phase26_original_cost_carry_check import exclude_ch3
from scripts.run_phase26_style_and_sector_attribution import DAILY, build_results, forward_inputs


def test_ch3_known_loadings_and_independent_hac(tmp_path):
    rng = np.random.default_rng(25)
    n, lag = 300, 20
    x = rng.normal(0, .01, (n, 3))
    design = np.column_stack((np.ones(n), x))
    truth = np.array([.0002, .85, -.2, .7])
    noise = np.convolve(rng.normal(0, .002, n + 2), [1., .5, .25], mode='valid')
    noise -= design @ np.linalg.lstsq(design, noise, rcond=None)[0]
    rf = np.full(n, .00007)
    y = design @ truth + noise
    days = [(date(2024, 1, 1) + timedelta(days=i)).isoformat() for i in range(n)]
    path = tmp_path / 'ch3.csv'
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(('Date', 'MKT', 'SMB', 'VMG', 'RF'))
        writer.writerows((day, *(row * 100), rate * 100) for day, row, rate in zip(days, x, rf, strict=True))
    factors = load_ch3(path)
    assert factors.receipt['source_unit'] == 'percent'
    assert factors.receipt['sha256'] == sha256(path.read_bytes()).hexdigest()
    result = ch3_attribution(dict(zip(days, y + rf, strict=True)), factors, days)
    estimates = [result['alpha'], *result['betas'].values()]
    multipliers = np.array([242, 1, 1, 1])
    np.testing.assert_allclose([v['estimate'] for v in estimates], truth * multipliers, atol=1e-12)
    distance = np.abs(np.arange(n)[:, None] - np.arange(n))
    kernel = np.maximum(0, 1 - distance / (lag + 1))
    z = design * noise[:, None]
    inv = np.linalg.inv(design.T @ design)
    independent = np.sqrt(np.diag(inv @ z.T @ kernel @ z @ inv) * n / (n - 4))
    np.testing.assert_allclose([v['se'] for v in estimates], independent * multipliers, atol=1e-12)
    np.testing.assert_allclose([v['t'] for v in estimates], truth / independent, atol=1e-10)
    assert result['n'] == n and result['hac_lag'] == lag
    assert result['alpha']['ci95'][0] < truth[0] * 242 < result['alpha']['ci95'][1]
    assert 0 < result['alpha']['p'] < 1
    assert result['annual_mean_excess'] == pytest.approx(
        result['alpha']['estimate'] + sum(result['annual_factor_contribution'].values()), abs=1e-12)


def test_ch3_missing_and_complete_month_alignment(tmp_path):
    missing = tmp_path / 'ch3_factors.csv'
    result = ch3_attribution({'2024-01-02': .01}, load_ch3(missing), ['2024-01-02'])
    assert result['status'] == PENDING
    assert result['path'] == str(missing)
    assert result['expected_columns'] == ['date', 'mkt_rf', 'smb', 'vmg', 'rf']

    # Monthly observations use natural-month exchange sessions, not the clipped strategy span.
    monthly = tmp_path / 'monthly.csv'
    monthly.write_text('month,mkt_rf,smb,vmg,rf\n202401,.02,.01,-.01,.002\n202402,.03,-.01,.02,.002\n', encoding='utf-8')
    factors = load_ch3(monthly)
    assert factors.receipt['source_unit'] == 'decimal'
    assert factors.receipt['frequency'] == 'monthly'
    calendar = ['2024-01-02', '2024-01-31', '2024-02-01', '2024-02-29', '2024-03-01']
    out = ch3_attribution({'2024-01-02': .02, '2024-01-31': -.01, '2024-02-01': .05}, factors, calendar)
    assert out['strategy_periods'] == out['n'] == 1
    assert out['overlap_first'] == out['overlap_last'] == '2024-01'
    assert out['partial_months_excluded'] == ['2024-02']
    assert compound([.02, -.01]) == pytest.approx(.0098)


def ledger_example(day='2026-12-01'):
    return dict(day=day, prior_nav_cents=100_000, nav_cents=102_425, gross_cents=42_000,
                overnight_marks={'A': 60_000, 'B': 20_000}, intraday_marks={'A': 30_000, 'B': 30_000, 'C': 40_000},
                overnight_pnl={'A': 2000, 'B': -500}, intraday_pnl={'A': 300, 'B': 400, 'C': 300},
                close_marks={'A': 30_300, 'B': 30_400, 'C': 40_300}, held_shares={'A': 30, 'B': 30, 'C': 40},
                net_stock_pnl={'A': 2280, 'B': -132, 'C': 273}, fees_cents=50, slippage_cents=20,
                dividend_tax_cents=10, cash_interest_cents=5, non_security_net_cents=4)


def benchmark_example():
    return dict(overnight={'银行': (.35, .005), '其他': (.65, .003)},
                intraday={'银行': (.35, .001), '其他': (.65, .003)})


def test_brinson_net_identity_and_linking():
    ledger = ledger_example()
    industries = {'A': '银行', 'B': '其他', 'C': '基准外'}
    day = decompose(ledger, benchmark_example(), industries)
    effect = day['allocation'] + day['selection'] + day['interaction'] - day['friction']
    assert abs(effect - day['active_return']) < 1e-8
    assert day['active_return'] == pytest.approx(.02425 - (1.008 * 1.004 - 1))
    assert day['friction'] == pytest.approx(.00075)
    assert day['bank_weight'] == pytest.approx(30_300 / 102_425)
    by_security = selection_by_security(ledger, benchmark_example(), industries)
    assert set(by_security) == {'A', 'B'}
    assert sum(by_security.values()) == pytest.approx(day['selection'], abs=1e-12)
    result = summarize([ledger], [day], industries)
    assert result['top3'][0]['code'] == 'A'
    assert result['bottom3'][0]['code'] == 'B'
    assert result['net_active_without_top3'] == pytest.approx(day['active_return'] - (2280 + 273) / 100_000)
    p, q = [.01, -.02, .05], [-.02, .03, .01]
    assert np.dot(active_link(p, q), np.subtract(p, q)) == pytest.approx(compound(p) - compound(q))
    with pytest.raises(ValueError, match='cent reconciliation'):
        decompose(dict(ledger, nav_cents=ledger['nav_cents'] + 1), benchmark_example(), industries)


def test_ch3_control_partitions_compounded_brinson_without_double_counting():
    rng = np.random.default_rng(20261030)
    n = 90
    factors = rng.normal(.0003, .01, (n, 3))
    design = np.column_stack((np.ones(n), factors))
    intercept = np.array([.0004, .0001, -.0002, .00008, -.00007])
    betas = np.array([[.33, -.10, .01, .04, -.02], [-.15, .07, .02, .01, .02], [.20, .02, -.02, .05, .01]])
    noise = rng.normal(0, .001, (n, len(COMPONENTS)))
    noise -= design @ np.linalg.lstsq(design, noise, rcond=None)[0]
    components = intercept + factors @ betas + noise
    benchmark = rng.normal(0, .008, n)
    portfolio = benchmark + components.sum(axis=1)
    result, (weight, raw, ch3, remaining) = control_brinson(portfolio, benchmark, components, factors)
    expected_overlap = weight @ factors @ betas
    expected_remaining = weight @ (intercept + noise)
    total = result['effects']['net_active']
    assert total['raw'] == pytest.approx(compound(portfolio) - compound(benchmark), abs=1e-12)
    assert total['ch3'] == pytest.approx(expected_overlap.sum(), abs=1e-12)
    assert total['remainder'] == pytest.approx(expected_remaining.sum(), abs=1e-12)
    for i, component in enumerate(COMPONENTS):
        actual = result['effects'][component]
        assert actual['ch3'] == pytest.approx(expected_overlap[i], abs=1e-12)
        assert actual['remainder'] == pytest.approx(expected_remaining[i], abs=1e-12)
        assert actual['hac']['alpha']['estimate'] == pytest.approx(intercept[i] * 242, abs=1e-12)
    np.testing.assert_allclose(raw, ch3 + remaining, atol=1e-12, rtol=0)
    np.testing.assert_allclose(ch3[:, :-1].sum(axis=1), ch3[:, -1], atol=1e-12, rtol=0)
    adjusted_names = exclude_ch3(components, factors)
    survivors = [1, 3]
    np.testing.assert_allclose(adjusted_names[:, survivors].sum(axis=1),
                               exclude_ch3(components[:, survivors].sum(axis=1), factors), atol=1e-12, rtol=0)
    with pytest.raises(ValueError, match='daily axis'):
        control_brinson(portfolio, benchmark, components, factors[:-1])
    with pytest.raises(ValueError, match='signed active return'):
        control_brinson(portfolio + .001, benchmark, components, factors)


def test_ch3_control_holm_uses_only_tested_comparisons():
    tests = [{'effects': {'selection': {'hac': {'alpha': {'p': p}}}}} for p in (.04, .01, None, .03)]
    holm_adjust(tests, 'selection')
    assert [r['effects']['selection']['hac']['alpha'].get('holm_p') for r in tests] == [.06, .03, None, .06]


def test_forward_window_uses_same_cent_and_sector_gates(tmp_path):
    day = '2026-12-01'
    example = ledger_example(day)
    data = dict(calendar=[day], pool_style_returns={}, days={day: dict(
        benchmarks={name: benchmark_example() for name in BENCHMARKS}, classification='PIT_VERSIONED', industry_evidence='test-version',
        industries={'A': '银行', 'B': '其他', 'C': '基准外'}, eligible=20, priced=20, cap_weighted=20)}, books=[dict(
        capital=capital, model=model, gate=gate, carry=gate, ledger=[example], signed_daily=[[day, 100000, 102425, 42000]])
        for capital in CAPITALS for model, gate in CASES])
    file = tmp_path / 'forward.json'
    file.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    writer = csv.DictWriter(StringIO(), DAILY)
    missing = Factors({'status': PENDING}, {})
    rows = build_results(forward_inputs(file, sha256(file.read_bytes()).hexdigest()), (('Forward OOS', day, day),), missing, writer)
    assert len(rows) == 12
    assert rows[0]['classification_sessions'] == {'STATIC_SNAPSHOT': 0, 'PIT_VERSIONED': 1}
    assert rows[0]['first'] == rows[0]['last'] == day
    assert rows[0]['ch3']['status'] == PENDING
    with pytest.raises(ValueError, match='SHA-256'):
        forward_inputs(file, '0' * 64)
