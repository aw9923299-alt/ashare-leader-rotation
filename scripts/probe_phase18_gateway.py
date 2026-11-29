"""Read-only gateway capability probe. The output contains no response bodies or credentials."""
import argparse
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import sys
from urllib.request import build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.services.market_service import panels
from core.integrity import require_runtime_guard
from research.pit.forward_session import FREEZE
from research.v2.audit import write_json
from research.v2.phase15_three_pillar_observer import nasdaq_vendor_factor
from scripts.fetch_pit_etf import FIELDS
from tushare_client import DAILY_FIELDS, NoRedirect, TushareClient, TushareError, source_id

REPORT = ROOT / "reports/phase18a_automation_and_vwap/gateway_capability_probe.json"
DATE = FREEZE.replace("-", "")
HISTORIC_DATE = "20231120"
STOCKS = ("002714.SZ", "601398.SH")
ETFS = ("518880.SH", "513100.SH", "511010.SH", "510880.SH")
EXCHANGES = {"SHF": "SHFE", "DCE": "DCE", "ZCE": "CZCE", "CFFEX": "CFFEX", "INE": "INE", "GFE": "GFEX"}
FUTURES_FIELDS = {
    "fut_daily": ("ts_code", "trade_date", "open", "high", "low", "close", "settle", "vol", "oi"),
    "fut_mapping": ("ts_code", "trade_date", "mapping_ts_code"),
    "fut_settle": ("ts_code", "trade_date", "settle"),
}
BASIC = ("ts_code", "exchange", "list_date", "delist_date")
INDICATORS = ("ts_code", "trade_date", "pe_ttm", "dv_ttm", "turnover_rate_f")
MINUTES = ("ts_code", "trade_time", "open", "high", "low", "close", "vol", "amount")
MAX_REQUESTS = 25


class Budget:
    def __init__(self, transport):
        self.transport = transport
        self.calls = 0

    def __call__(self, request, **kwargs):
        if self.calls == MAX_REQUESTS:
            raise TushareError("request budget exhausted")
        self.calls += 1
        return self.transport(request, **kwargs)


def amount(value):
    parsed = Decimal(str(value))
    if not parsed.is_finite():
        raise InvalidOperation
    return parsed


def signed_samples():
    dates, stock, _, funds, etf, *_ = panels(("phase18a-signed-probe",))
    index = dates.index(FREEZE)
    stock_codes = list(stock["codes"])
    result = {}
    for code in STOCKS + ETFS:
        panel, codes = (stock, stock_codes) if code in STOCKS else (etf, list(funds))
        j = codes.index(code)
        result[code] = {field: Decimal(str(value)) if (value := float(panel[field][index, j])) == value else None
                        for field in ("open", "high", "low", "close", "pre_close", "vol", "amount", "adj_factor",
                                      *(INDICATORS[2:] if code in STOCKS else ()))}
    result["513100.SH"]["adj_factor"] = amount(nasdaq_vendor_factor())
    return result


def error_code(exc):
    # Never preserve upstream messages, URLs, headers, payloads or exception repr.
    if isinstance(exc, TushareError):
        message = str(exc)
        if re.search(r"\b403\b", message):
            return "permission_denied_403"
        if "凭据" in message:
            return "credential_in_response"
        if "响应列" in message:
            return "schema_mismatch"
        if message == "request budget exhausted":
            return "budget_exhausted"
        if re.search(r"\b429\b", message):
            return "rate_limited"
    return "request_failed"


def query(client, api, params, fields):
    try:
        frame = client._frame(api, params, fields, source_id(api, params))
        if not frame["rows"]:
            return [], "empty_response"
        return frame["rows"], None
    except (OSError, ValueError, KeyError, TypeError, TushareError) as exc:
        return [], error_code(exc)


def parity(client, code, api, fields, expected):
    rows, error = query(client, api, {"ts_code": code, "trade_date": DATE}, fields)
    if error:
        return {"status": "blocked", "reason": error, "mismatches": []}
    if len(rows) != 1 or rows[0]["ts_code"] != code or rows[0]["trade_date"] != DATE:
        return {"status": "blocked", "reason": "symbol_or_session_mismatch", "mismatches": []}
    row = rows[0]
    mismatches = []
    for field in fields[2:]:
        try:
            actual = amount(row[field]) if row[field] is not None else None
            target = expected[field]
            if actual is None or target is None:
                matches = actual is None and target is None
            else:
                tolerance = Decimal("0.000001") if field == "adj_factor" else Decimal(0)
                matches = abs(actual - target) <= tolerance
        except (InvalidOperation, KeyError):
            matches = False
        if not matches:
            mismatches.append(field)
    return {"status": "blocked" if mismatches else "pass", "reason": "field_mismatch" if mismatches else None,
            "mismatches": mismatches}


def suffix(code):
    sym = str(code)
    tag = sym.rsplit(".", 1)[-1]
    return "CFFEX" if tag in ("CFX", "CFFEX") else tag


def checked_dates(rows, field):
    return [str(row[field]) for row in rows if re.fullmatch(r"\d{8}", str(row.get(field, "")))]


def future_matrix(client):
    # The listed exchange uses Tushare's long parameter, while returned contracts can use short suffixes.
    basic = {key: query(client, "fut_basic", {"exchange": exchange, "fut_type": "1"}, BASIC)
             for key, exchange in EXCHANGES.items()}
    recent = {name: query(client, name, {"trade_date": DATE}, fields) for name, fields in FUTURES_FIELDS.items()}
    old, old_error = query(client, "fut_daily", {"trade_date": HISTORIC_DATE}, FUTURES_FIELDS["fut_daily"])
    matrix = {}
    for key, official in EXCHANGES.items():
        rows, error = basic[key]
        rows = [row for row in rows if row.get("exchange") in (official, key) and suffix(row["ts_code"]) == key]
        dates = checked_dates(rows, "list_date")
        expiries = checked_dates(rows, "delist_date")
        result = {"fut_basic": {"status": "pass" if dates and expiries else "blocked",
                                "reason": error or (None if dates and expiries else "missing_list_or_delist_dates"),
                                "earliest_list_year": int(min(dates)[:4]) if dates else None}}
        for api, (rows, error) in recent.items():
            fields = FUTURES_FIELDS[api]
            valid = [row for row in rows if suffix(row["ts_code"]) == key and row["trade_date"] == DATE
                     and all(row.get(field) not in ("", None) for field in fields)]
            if api == "fut_mapping":
                valid = [row for row in valid if suffix(row["mapping_ts_code"]) == key]
            if api in ("fut_daily", "fut_settle"):
                valid = [row for row in valid if positive_settlement(row["settle"])]
            result[api] = {"status": "pass" if valid else "blocked",
                           "reason": error or (None if valid else "exchange_sample_missing_or_incomplete"),
                           "rows": len(valid)}
        history_ok = any(suffix(row["ts_code"]) == key and row["trade_date"] == HISTORIC_DATE
                         and positive_settlement(row.get("settle")) for row in old)
        result["earliest_sampled_daily_year"] = int(HISTORIC_DATE[:4]) if history_ok else (
            int(DATE[:4]) if result["fut_daily"]["status"] == "pass" else None)
        result["older_sample_status"] = "pass" if history_ok else old_error or "exchange_sample_missing_or_incomplete"
        matrix[key] = result
    return matrix


def positive_settlement(value):
    try:
        return amount(value) > 0
    except InvalidOperation:
        return False


def minute_capability(client):
    symbol = "000001.SZ"
    rows, error = query(client, "stk_mins", {"ts_code": symbol, "freq": "5min",
                        "start_date": FREEZE + " 09:30:00", "end_date": FREEZE + " 15:00:00"}, MINUTES)
    try:
        times = {datetime.fromisoformat(row["trade_time"]).date().isoformat() for row in rows}
        valid = times == {FREEZE} and all(row["ts_code"] == symbol and positive_settlement(row["close"]) for row in rows)
    except (ValueError, TypeError):
        valid = False
    return {"status": "pass" if valid else "blocked", "reason": error or (None if valid else "minute_sample_invalid"),
            "rows": len(rows) if valid else 0}


def probe(samples, *, transport=None, pause=None):
    real_transport = transport is None
    budget = Budget(transport or build_opener(NoRedirect()).open)
    options = {"pause": pause} if pause is not None else {}
    try:
        client = TushareClient(ROOT, transport=budget, request_interval=1.15, **options)
        blocked = None if client.configured else "credential_unconfigured"
    except (OSError, TushareError, ValueError):
        client, blocked = None, "credential_configuration_invalid"
    base = {"reference_day": FREEZE, "status": "blocked", "daily_parity_ok": False, "sidecar_etf_ok": False,
            "futures_daily_ok": False, "futures_exchanges": [], "stk_mins_ok": False,
            "market_http_requests": 0, "requests_budget": MAX_REQUESTS}
    if blocked:
        return dict(base, reason=blocked, futures={key: {"status": "blocked", "reason": blocked} for key in EXCHANGES})
    stock_apis = {"daily": DAILY_FIELDS, "daily_basic": INDICATORS, "adj_factor": ("ts_code", "trade_date", "adj_factor")}
    results = {code: {api: parity(client, code, api, fields, samples[code]) for api, fields in apis.items()}
               for codes, apis in ((STOCKS, stock_apis), (ETFS, {key: FIELDS[key] for key in ("fund_daily", "fund_adj")}))
               for code in codes}
    futures = future_matrix(client)
    available = [key for key, result in futures.items()
                 if all(result[api]["status"] == "pass" for api in ("fut_basic", "fut_daily", "fut_mapping"))]
    mins = minute_capability(client)
    daily_ok, etf_ok = (all(test["status"] == "pass" for code in codes for test in results[code].values())
                        for codes in (STOCKS, ETFS))
    return dict(base, status="complete" if daily_ok and etf_ok and len(available) == len(EXCHANGES)
                and mins["status"] == "pass" else "partial", parity=results, futures=futures,
                daily_parity_ok=daily_ok, sidecar_etf_ok=etf_ok, futures_daily_ok=len(available) == len(EXCHANGES),
                futures_exchanges=available, stk_mins_ok=mins["status"] == "pass", stk_mins=mins,
                market_http_requests=budget.calls if real_transport else 0, dispatches=budget.calls)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true", help="Explicitly authorize the bounded market probe")
    args = parser.parse_args()
    require_runtime_guard()
    samples = signed_samples()
    if args.fetch:
        result = probe(samples)
    else:
        result = dict(reference_day=FREEZE, status="blocked", reason="awaiting_rotated_credential", market_http_requests=0,
                      daily_parity_ok=False, sidecar_etf_ok=False, futures_daily_ok=False, futures_exchanges=[],
                      stk_mins_ok=False, futures={key: {"status": "blocked", "reason": "probe_not_run"} for key in EXCHANGES})
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    write_json(REPORT, result)
    print(f"gateway_probe={result['status']} market_http_requests={result['market_http_requests']}")
    return int(result.get("daily_parity_ok") is False and args.fetch)


if __name__ == "__main__":
    raise SystemExit(main())
