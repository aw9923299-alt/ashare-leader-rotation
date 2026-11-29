"""Bounded read-only Tushare gateway probe. Persist only validation results."""
import argparse
from calendar import monthrange
from collections import defaultdict
import csv
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import re
import sys
from urllib.request import build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.services.market_service import panels
from core.integrity import IntegrityError, require_runtime_guard
from research.pit.forward_session import FREEZE
from research.v2.audit import write_json
from research.v2.phase15_three_pillar_observer import nasdaq_vendor_factor
from scripts.fetch_pit_etf import FIELDS
from tushare_client import DAILY_FIELDS, NoRedirect, TushareClient, TushareError, source_id

REPORT = ROOT / "reports/phase18a_automation_and_vwap/gateway_capability_probe.json"
DATE = FREEZE.replace("-", "")
STOCKS = ("002714.SZ", "601398.SH")
ETFS = ("518880.SH", "513100.SH", "511010.SH", "510880.SH")
INDICATORS = ("ts_code", "trade_date", "pe_ttm", "dv_ttm", "turnover_rate_f")
STOCK_FIELDS = {"daily": DAILY_FIELDS, "daily_basic": INDICATORS,
                "adj_factor": ("ts_code", "trade_date", "adj_factor")}
PRICE_FIELDS = ("open", "high", "low", "close")
MINUTES = ("ts_code", "trade_time", *PRICE_FIELDS, "vol", "amount")
MINUTE_SYMBOLS = ("000001.SZ", "601398.SH")
HISTORY_DAYS = ("2019-01-02", "2021-01-04", "2024-01-02", "2026-11-27")
LIMIT_WINDOW = ("2025-01-02", HISTORY_DAYS[-1])
LIMIT_CONFIRMATION_WINDOW = ("2024-01-02", "2026-10-30")
DOCUMENTED_MINUTE_CAP = 8000
UNIT_TOLERANCE = Decimal(".05")
CSI500 = "000905.SH"
CSI500_MONTHS = ("2016-01", "2021-01", "2026-10")
INDEX_FIELDS = ("index_code", "con_code", "trade_date", "weight")
FINANCIAL_SYMBOLS = (*STOCKS, "000807.SZ")
FINANCIAL_START = "20230101"
VIP_PERIOD = "20260630"
ROE_FIELDS = ("ts_code", "ann_date", "end_date", "update_flag", "roe", "roe_dt", "q_roe", "q_netprofit_yoy")
INCOME_FIELDS = ("ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag",
                 "revenue", "n_income_attr_p", "basic_eps")
FUTURE = "IF.CFX"
FUTURE_EXCHANGE = "CFFEX"
FUTURE_BASIC = ("ts_code", "exchange", "fut_code")
FUTURE_DAILY = ("ts_code", "trade_date", *PRICE_FIELDS, "settle", "vol", "oi")
INTERVAL_SECONDS = 1.15
MAX_REQUESTS = 40
SECURITY = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
AUCTION_TIMES = {time(9, 25), time(9, 30)}


class Budget:
    def __init__(self, transport):
        self.transport = transport
        self.calls = 0

    def __call__(self, request, **kwargs):
        if self.calls >= MAX_REQUESTS:
            raise TushareError("request budget exhausted")
        self.calls += 1
        return self.transport(request, **kwargs)


def number(value):
    try:
        value = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    # Bound upstream values before arithmetic or serialization.
    return value if value.is_finite() and (not value or Decimal("1e-15") <= abs(value) <= Decimal("1e25")) else None


def signed_samples():
    dates, stock, _, funds, etf, *_ = panels(("phase18a-signed-probe",))
    index = dates.index(FREEZE)
    result = {}
    for code in (*STOCKS, *ETFS):
        panel, codes = (stock, list(stock["codes"])) if code in STOCKS else (etf, list(funds))
        col = codes.index(code)
        fields = (*PRICE_FIELDS, "pre_close", "vol", "amount", "adj_factor",
                  *(INDICATORS[2:] if code in STOCKS else ()))
        result[code] = {field: number(float(panel[field][index, col])) for field in fields}
    result["513100.SH"]["adj_factor"] = number(nasdaq_vendor_factor())
    return result


def error_code(exc):
    # Never retain upstream exceptions, messages, URLs or payloads.
    if isinstance(exc, TushareError):
        message = str(exc)
        if "凭据" in message:
            return "credential_in_response"
        if "响应列" in message:
            return "schema_mismatch"
        if message == "request budget exhausted":
            return "budget_exhausted"
        if re.search(r"\b(?:HTTP|代码) 403\b", message):
            return "permission_denied_403"
        if re.search(r"\b429\b", message):
            return "rate_limited"
        if "服务拒绝请求" in message:
            return "upstream_rejected"
    return "request_failed"


def query(client, api, params, fields):
    try:
        rows = client._frame(api, params, fields, source_id(api, params), retry=False)["rows"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [], error_code(exc)
    return rows, None if rows else "empty_response"


def verdict(reason=None, **summary):
    return dict(status="blocked" if reason else "pass", reason=reason, **summary)


def day_row(rows, code, error):
    if error:
        return None, error
    matches = [row for row in rows if row["ts_code"] == code]
    if len(matches) != 1 or matches[0]["trade_date"] != DATE:
        return None, "symbol_or_session_mismatch"
    return matches[0], None


def parity(rows, error, code, fields, expected):
    row, reason = day_row(rows, code, error)
    if reason:
        return verdict(reason, mismatches=[])
    mismatches = []
    for field in fields[2:]:
        actual = number(row[field])
        target = number(expected[field])
        if row[field] is None and expected[field] is None and field in INDICATORS[2:]:
            continue
        tolerance = Decimal(".000001") if field == "adj_factor" else Decimal(0)
        if actual is None or target is None or abs(actual - target) > tolerance:
            mismatches.append(field)
    return verdict("field_mismatch" if mismatches else None, mismatches=mismatches)


def parity_samples(client, signed):
    # These three A-share interfaces support a one-day market-wide query. Only sample rows are used.
    stock_frames = {api: query(client, api, {"trade_date": DATE}, fields) for api, fields in STOCK_FIELDS.items()}
    results = {code: {api: parity(*stock_frames[api], code, fields, signed[code])
                      for api, fields in STOCK_FIELDS.items()} for code in STOCKS}
    for code in ETFS:
        results[code] = {}
        for api in ("fund_daily", "fund_adj"):
            fields = FIELDS[api]
            rows, error = query(client, api, {"ts_code": code, "trade_date": DATE}, fields)
            results[code][api] = parity(rows, error, code, fields, signed[code])
    return results, stock_frames["daily"]


def price_bar(values):
    opening, high, low, close = (values[field] for field in PRICE_FIELDS)
    return None not in (opening, high, low, close) and 0 < low <= min(opening, close) <= max(opening, close) <= high


def bar_end_times(freq):
    step = int(freq.removesuffix("min"))
    return {time(minute // 60, minute % 60)
            for start in (9 * 60 + 30, 13 * 60) for minute in range(start + step, start + 121, step)}


def minute_rows(client, code, freq, start, end):
    return query(client, "stk_mins", {"ts_code": code, "freq": freq, "start_date": start + " 09:15:00",
                                    "end_date": end + " 15:01:00"}, MINUTES)


def read_minute_rows(rows, code, freq, start, end):
    bars = {}
    allowed_times = bar_end_times(freq) | AUCTION_TIMES
    for row in rows:
        try:
            stamp = datetime.strptime(row["trade_time"], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            return {}, "invalid_minute_timestamp"
        day = stamp.date().isoformat()
        if row["ts_code"] != code or not start <= day <= end:
            return {}, "symbol_or_session_mismatch"
        if stamp in bars or stamp.time() not in allowed_times:
            return {}, "duplicate_minute_bar" if stamp in bars else "unexpected_session_time"
        values = {field: number(row[field]) for field in MINUTES[2:]}
        if (not price_bar(values) or values["vol"] is None or values["amount"] is None
                or min(values["vol"], values["amount"]) < 0 or bool(values["vol"]) != bool(values["amount"])):
            return {}, "invalid_minute_ohlcv"
        bars[stamp] = values
    return bars, None


def minute_day(client, code, freq, day):
    rows, error = minute_rows(client, code, freq, day, day)
    bars, invalid = read_minute_rows(rows, code, freq, day, day)
    regular = {stamp.time(): value for stamp, value in bars.items() if stamp.time() not in AUCTION_TIMES}
    auction = {stamp.time(): value for stamp, value in bars.items() if stamp.time() in AUCTION_TIMES}
    missing = bar_end_times(freq) - set(regular)
    summary = verdict(error or invalid or ("incomplete_session" if missing else None), rows=len(rows),
                      regular_bars=len(regular), expected_bars=len(bar_end_times(freq)),
                      missing_bar_ends=[stamp.isoformat(timespec="minutes") for stamp in sorted(missing)],
                      separate_opening_bar_ends=[stamp.isoformat(timespec="minutes") for stamp in sorted(auction)])
    return summary, regular, auction


def ratio_summary(total, daily, separate, units):
    if daily is None or daily <= 0:
        return None
    # Retain the exact operands as well as the decimal ratio and signed residual.
    factor, unit = min(units.items(), key=lambda option: abs(total / (daily * option[0]) - 1))
    expected = daily * factor
    residual = (total - expected) / expected
    combined_residual = (total + separate - expected) / expected
    close = abs(residual) <= UNIT_TOLERANCE or (separate and abs(combined_residual) <= UNIT_TOLERANCE)
    return dict(minute_sum=str(total), daily_value=str(daily), ratio=str(total / daily),
                detected_unit=unit if close else None, conversion_factor=factor if close else None,
                signed_residual_ratio=str(residual), percent_tolerance=str(100 * UNIT_TOLERANCE),
                separate_opening_sum=str(separate), including_separate_opening_ratio=str((total + separate) / daily),
                including_separate_opening_residual_ratio=str(combined_residual))


def reconcile_minutes(summary, regular, auction, daily, daily_error):
    reason = summary["reason"] or daily_error
    if reason:
        return verdict(reason, ohlc_match=False, volume=None, amount=None)
    daily_prices = {field: number(daily[field]) for field in PRICE_FIELDS}
    if not price_bar(daily_prices):
        return verdict("invalid_daily_reference", ohlc_match=False, volume=None, amount=None)
    ordered = [regular[stamp] for stamp in sorted(regular)]
    ohlc = dict(open=ordered[0]["open"], high=max(row["high"] for row in ordered),
                low=min(row["low"] for row in ordered), close=ordered[-1]["close"])
    checks = {field: dict(minute=str(value), daily=str(daily_prices[field]),
                          delta=str(value - daily_prices[field]), match=value == daily_prices[field])
              for field, value in ohlc.items()}
    matched = all(check["match"] for check in checks.values())
    units = {}
    for field, factors in (("vol", {1: "lots", 100: "shares"}), ("amount", {1: "thousand_yuan", 1000: "yuan"})):
        units[field] = ratio_summary(sum(row[field] for row in ordered), number(daily[field]),
                                     sum(row[field] for row in auction.values()), factors)
    volume, amount = units["vol"], units["amount"]
    if not matched:
        reason = "ohlc_mismatch"
    elif not all(value and value["detected_unit"] for value in (volume, amount)):
        reason = "volume_or_amount_unreconciled"
    auction_evidence = "unresolved"
    if volume and amount:
        if auction and all(Decimal(item["including_separate_opening_residual_ratio"]) == 0
                           for item in (volume, amount)) and any(
                               Decimal(item["signed_residual_ratio"]) != 0 for item in (volume, amount)):
            auction_evidence = "separate_opening_bars_reconcile"
        elif all(Decimal(item["signed_residual_ratio"]) == 0 for item in (volume, amount)):
            auction_evidence = "regular_bars_reconcile"
    return verdict(reason, ohlc_match=matched, ohlc=checks, opening_auction_evidence=auction_evidence,
                   price_basis="matches_unadjusted_daily_sample" if matched else "unconfirmed",
                   volume=volume, amount=amount)


def wide_minute_sample(client, window):
    code, freq = MINUTE_SYMBOLS[-1], "5min"
    rows, error = minute_rows(client, code, freq, *window)
    bars, invalid = read_minute_rows(rows, code, freq, *window)
    dates = [min(bars).date().isoformat(), max(bars).date().isoformat()] if bars else [None, None]
    return verdict(error or invalid, symbol=code, frequency=freq, start_day=window[0], end_day=window[1],
                   rows_observed=len(rows), earliest_returned_day=dates[0], latest_returned_day=dates[1])


def minute_limit(client, confirm_below_documented):
    sample = wide_minute_sample(client, LIMIT_WINDOW)
    observed = sample["rows_observed"]
    valid = sample["status"] == "pass"
    cap = DOCUMENTED_MINUTE_CAP if valid and observed == DOCUMENTED_MINUTE_CAP else None
    confirmation = None
    evidence = "at_documented_cap" if cap else "observation_only" if valid else "unavailable"
    if valid and confirm_below_documented and 48 < observed < DOCUMENTED_MINUTE_CAP:
        confirmation = wide_minute_sample(client, LIMIT_CONFIRMATION_WINDOW)
        if (confirmation["status"] == "pass" and confirmation["rows_observed"] == observed
                and confirmation["latest_returned_day"] != sample["latest_returned_day"]):
            evidence = "consistent_lower_ceiling"
    return dict(sample, documented_row_cap=DOCUMENTED_MINUTE_CAP, gateway_row_cap=cap,
                documented_cap_reached=cap is not None, row_cap_evidence=evidence, confirmation=confirmation,
                apparent_lower_cap=observed if evidence == "consistent_lower_ceiling" else None)


def minute_capability(client, daily_frame, signed_parity, *, confirm_below_documented):
    sessions, reconciliations = {}, {}
    daily_rows, daily_error = daily_frame
    for code in MINUTE_SYMBOLS:
        daily, error = day_row(daily_rows, code, daily_error)
        sessions[code], reconciliations[code] = {}, {}
        for freq in ("5min", "15min", "60min"):
            summary, regular, auction = minute_day(client, code, freq, FREEZE)
            sessions[code][freq] = summary
            if freq != "60min":
                reconciliations[code][freq] = reconcile_minutes(summary, regular, auction, daily, error)
    history = {freq: {day: minute_day(client, MINUTE_SYMBOLS[-1], freq, day)[0] for day in HISTORY_DAYS}
               for freq in ("5min", "15min")}
    earliest = {freq: min((day for day, info in samples.items() if info["status"] == "pass"), default=None)
                for freq, samples in history.items()}
    comparisons = [entry for group in reconciliations.values() for entry in group.values()]
    availability = all(entry["status"] == "pass" for group in sessions.values() for entry in group.values())
    anchored = all(check == "pass" for check in signed_parity.values())
    verified = availability and anchored and all(entry["status"] == "pass" for entry in comparisons)
    ratios = {field: {code: {freq: entry[field]["ratio"] if entry[field] else None for freq, entry in group.items()}
                      for code, group in reconciliations.items()} for field in ("volume", "amount")}
    summary = verdict(None if verified else "minute_sample_unverified", availability_ok=availability,
                      reference_sessions=sessions, reconciliation=reconciliations,
                      daily_signed_parity={code: signed_parity.get(code, "not_sampled") for code in MINUTE_SYMBOLS},
                      history_symbol=MINUTE_SYMBOLS[-1], history=history, earliest_verified_by_frequency=earliest,
                      row_limit_probe=minute_limit(client, confirm_below_documented))
    first = min((day for day in earliest.values() if day), default=None)
    return dict(stk_mins=summary, stk_mins_ok=verified, stk_mins_history_earliest=first,
                stk_mins_history_earliest_year=int(first[:4]) if first else None,
                stk_mins_vol_unit_ratio=ratios["volume"], stk_mins_amount_unit_ratio=ratios["amount"],
                stk_mins_ohlc_match=all(entry["ohlc_match"] for entry in comparisons))


def compact_date(value):
    if not isinstance(value, (str, int)) or not re.fullmatch(r"[0-9]{8}", str(value)):
        return None
    value = str(value)
    try:
        date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError:
        return None
    return value


def signed_sessions():
    with (ROOT / "data/calendar.csv").open(encoding="utf-8-sig", newline="") as source:
        return {row["date"].replace("-", "") for row in csv.DictReader(source)}


def index_month(client, month, sessions):
    start = date.fromisoformat(month + "-01")
    end = start.replace(day=monthrange(start.year, start.month)[1])
    rows, error = query(client, "index_weight",
                        {"index_code": CSI500, "start_date": start.strftime("%Y%m%d"),
                         "end_date": end.strftime("%Y%m%d")}, INDEX_FIELDS)
    if error:
        return verdict(error, rows=len(rows), snapshots={})
    snapshots = defaultdict(dict)
    for row in rows:
        day = compact_date(row["trade_date"])
        code = row["con_code"]
        weight = number(row["weight"])
        if (row["index_code"] != CSI500 or day not in sessions or day[:6] != start.strftime("%Y%m")
                or not isinstance(code, str) or not SECURITY.fullmatch(code) or weight is None or not 0 < weight <= 100):
            return verdict("invalid_index_constituent", rows=len(rows), snapshots={})
        if code in snapshots[day]:
            return verdict("duplicate_index_constituent", rows=len(rows), snapshots={})
        snapshots[day][code] = weight
    results = {}
    for day, weights in sorted(snapshots.items()):
        total = sum(weights.values())
        reason = ("unexpected_constituent_count" if len(weights) != 500 else
                  "weight_sum_mismatch" if abs(total - 100) > Decimal(".5") else None)
        results[day] = verdict(reason, constituent_count=len(weights), weight_sum_pct=str(total))
    latest = max(results)
    return verdict(results[latest]["reason"], rows=len(rows), latest_snapshot=latest, snapshots=results)


def financial_sample(client, api, *, code=None, report_type=None, period=None):
    income = api.startswith("income")
    fields = INCOME_FIELDS if income else ROE_FIELDS
    params = ({"ts_code": code, "start_date": FINANCIAL_START, "end_date": DATE}
              if code else {"period": period})
    if report_type:
        params["report_type"] = report_type
    rows, error = query(client, api, params, fields)
    counts = dict.fromkeys(fields, 0)
    issues = defaultdict(int)
    eligible = defaultdict(list)
    for row in rows:
        symbol = row["ts_code"]
        end, ann = compact_date(row["end_date"]), compact_date(row["ann_date"])
        actual = compact_date(row["f_ann_date"]) if income else ann
        flags = {"ts_code": isinstance(symbol, str) and bool(SECURITY.fullmatch(symbol)),
                 "end_date": bool(end) and end[4:] in ("0331", "0630", "0930", "1231"),
                 "ann_date": bool(ann), "update_flag": str(row["update_flag"]) in ("0", "1")}
        if income:
            flags.update(f_ann_date=bool(actual), report_type=str(row["report_type"]) == report_type)
        nums = {field: number(row[field]) for field in fields[6 if income else 4:]}
        flags.update({field: value is not None for field, value in nums.items()})
        for field, valid in flags.items():
            counts[field] += int(valid)
        if not all(flags.values()) or (code and symbol != code) or (period and end != period):
            issues["invalid_or_missing_fields"] += 1
        elif end > min(ann, actual):
            issues["disclosed_before_period_end"] += 1
        elif max(ann, actual) > DATE:
            issues["after_reference_cutoff"] += 1
        elif str(row["update_flag"]) == "0":
            eligible[symbol, end].append((max(ann, actual), tuple(nums.values())))
        else:
            issues["updated_versions_excluded"] += 1
    quarters = set()
    eligible_symbols = set()
    for (symbol, end), versions in eligible.items():
        first_day = min(day for day, _ in versions)
        first_values = {values for day, values in versions if day == first_day}
        if len(first_values) != 1:
            issues["conflicting_earliest_version"] += 1
            continue
        quarters.add(end)
        eligible_symbols.add(symbol)
    reason = error or ("no_eligible_disclosure" if not eligible_symbols else None)
    return verdict(reason, rows=len(rows), valid_field_rows=counts, exclusions=dict(issues),
                   eligible_symbols=len(eligible_symbols), eligible_periods=sorted(quarters),
                   report_type=report_type, has_actual_disclosure_date=income and counts["f_ann_date"] > 0)


def longest_quarter_run(periods):
    numbers = [int(period[:4]) * 4 + (int(period[4:6]) - 1) // 3 for period in periods]
    run = best = 0
    previous = None
    for number in numbers:
        run = run + 1 if previous is not None and number == previous + 1 else 1
        best = max(best, run)
        previous = number
    return best


def financial_capability(client, with_vip):
    stocks = {}
    for code in FINANCIAL_SYMBOLS:
        indicator = financial_sample(client, "fina_indicator", code=code)
        quarterly = financial_sample(client, "income", code=code, report_type="2")
        aligned = sorted(set(indicator["eligible_periods"]) & set(quarterly["eligible_periods"]))
        stocks[code] = dict(fina_indicator=indicator, income_single_quarter=quarterly, aligned_periods=aligned,
                            sue_input_sample_available=longest_quarter_run(quarterly["eligible_periods"]) >= 8)
    cumulative = financial_sample(client, "income", code=STOCKS[0], report_type="1")
    batch = ({api: financial_sample(client, api, period=VIP_PERIOD,
                                    report_type="2" if api.startswith("income") else None)
              for api in ("fina_indicator_vip", "income_vip")} if with_vip else {})
    vip_ok = bool(batch) and all(entry["status"] == "pass" and entry["eligible_symbols"] > 1 for entry in batch.values())
    for entry in batch.values():
        if entry["status"] == "pass" and entry["eligible_symbols"] <= 1:
            entry.update(verdict("insufficient_batch_symbols"))
    pit_ok = cumulative["status"] == "pass" and all(stock["aligned_periods"] for stock in stocks.values())
    return dict(pit_financials_ok=pit_ok, vip_financials_ok=vip_ok,
                pit_financials=verdict(None if pit_ok else "insufficient_pit_disclosures",
                                       securities=stocks, cumulative_income_sample=cumulative,
                                       cumulative_income_symbol=STOCKS[0], reference_cutoff=FREEZE,
                                       roe_ttm_ready=False, roe_ttm_reason="pit_equity_and_vintage_unverified"),
                vip_financials=verdict(None if vip_ok else "vip_sample_unverified" if with_vip else "not_requested",
                                       report_period=VIP_PERIOD, interfaces=batch))


def futures_capability(client):
    basic, basic_error = query(client, "fut_basic", {"exchange": FUTURE_EXCHANGE, "fut_type": "2", "fut_code": "IF"},
                               FUTURE_BASIC)
    daily, daily_error = query(client, "fut_daily", {"ts_code": FUTURE, "trade_date": DATE}, FUTURE_DAILY)
    aliases = {FUTURE, "IF.CFFEX"}
    identity = any(row["ts_code"] in aliases and row["exchange"] in {FUTURE_EXCHANGE, "CFX"}
                   and row["fut_code"] == "IF" for row in basic)
    quote = None
    if len(daily) == 1 and daily[0]["ts_code"] in aliases and daily[0]["trade_date"] == DATE:
        quote = {field: number(daily[0][field]) for field in FUTURE_DAILY[2:]}
    valid = bool(quote and price_bar(quote) and all(quote[field] and quote[field] > 0 for field in ("settle", "vol", "oi")))
    basic_result = verdict(basic_error or (None if identity else "main_contract_not_found"), rows=len(basic))
    daily_result = verdict(daily_error or (None if valid else "invalid_main_contract_daily"), rows=len(daily))
    ok = identity and valid
    return dict(futures_daily_ok=ok, futures_exchanges=[FUTURE_EXCHANGE] if ok else [],
                futures={FUTURE_EXCHANGE: dict(symbol=FUTURE, fut_basic=basic_result, fut_daily=daily_result)})


def blocked_report(reason):
    return dict(reference_day=FREEZE, status="blocked", reason=reason, market_http_requests=0,
                requests_budget=MAX_REQUESTS, dispatches=0, daily_parity_ok=False, sidecar_etf_ok=False,
                stk_mins_ok=False, stk_mins_history_earliest=None, stk_mins_history_earliest_year=None,
                stk_mins_vol_unit_ratio=None,
                stk_mins_amount_unit_ratio=None, stk_mins_ohlc_match=False, csi500_pit_ok=False,
                pit_financials_ok=False, vip_financials_ok=False, futures_daily_ok=False, futures_exchanges=[],
                stk_mins=verdict(reason), csi500=verdict(reason), pit_financials=verdict(reason),
                vip_financials=verdict(reason), futures={FUTURE_EXCHANGE: verdict(reason, symbol=FUTURE)})


def probe(samples, *, transport=None, pause=None, with_vip=False):
    real_transport = transport is None
    budget = Budget(build_opener(NoRedirect()).open if real_transport else transport)
    options = {"pause": pause} if pause is not None else {}
    try:
        client = TushareClient(ROOT, transport=budget, request_interval=INTERVAL_SECONDS, **options)
    except (OSError, ValueError):
        return blocked_report("credential_configuration_invalid")
    if not client.configured:
        return blocked_report("credential_unconfigured")
    parity_data, daily = parity_samples(client, samples)
    daily_ok, etf_ok = (all(item["status"] == "pass" for code in codes for item in parity_data[code].values())
                        for codes in (STOCKS, ETFS))
    signed_parity = {code: parity_data[code]["daily"]["status"] for code in MINUTE_SYMBOLS if code in STOCKS}
    minutes = minute_capability(client, daily, signed_parity, confirm_below_documented=not with_vip)
    sessions = signed_sessions()
    snapshots = {month: index_month(client, month, sessions) for month in CSI500_MONTHS}
    csi_ok = all(sample["status"] == "pass" for sample in snapshots.values())
    financials = financial_capability(client, with_vip)
    futures = futures_capability(client)
    complete = daily_ok and etf_ok and minutes["stk_mins_ok"] and csi_ok and financials["pit_financials_ok"]
    return dict(reference_day=FREEZE, status="complete" if complete else "partial", parity=parity_data,
                daily_parity_ok=daily_ok, sidecar_etf_ok=etf_ok, **minutes, csi500_pit_ok=csi_ok,
                csi500=verdict(None if csi_ok else "monthly_samples_unverified", index_code=CSI500, months=snapshots),
                **financials, **futures, requests_budget=MAX_REQUESTS, dispatches=budget.calls,
                market_http_requests=budget.calls if real_transport else 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Run the bounded gateway probe")
    parser.add_argument("--with-vip", action="store_true", help="Include two optional VIP financial checks")
    args = parser.parse_args()
    require_runtime_guard()
    if args.fetch:
        try:
            samples = signed_samples()
        except (OSError, ValueError, KeyError, IntegrityError):
            result = blocked_report("signed_baseline_unavailable")
        else:
            result = probe(samples, with_vip=args.with_vip)
    else:
        # An offline invocation cannot replace previously collected evidence.
        try:
            previous = json.loads(REPORT.read_bytes())
        except (OSError, ValueError):
            previous = {}
        requests = previous.get("market_http_requests") if isinstance(previous, dict) else None
        if type(requests) is int and requests > 0:
            print("gateway_probe=preserved market_http_requests=0")
            return 0
        result = blocked_report("awaiting_rotated_credential")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    write_json(REPORT, result)
    print(f"gateway_probe={result['status']} market_http_requests={result['market_http_requests']}")
    return int(args.fetch and not (result["daily_parity_ok"] and result["sidecar_etf_ok"]))


if __name__ == "__main__":
    raise SystemExit(main())
