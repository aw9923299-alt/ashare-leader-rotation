"""Collect and reconcile four forward ETF series in the Phase 15 sidecar."""
import argparse
from datetime import date, datetime, timedelta
import gzip
import json
from pathlib import Path
import sys
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.config import Settings
from core.integrity import require_runtime_guard
from research.pit import forward_session as fs
from research.pit.pit_dataset import require, writer_lock
from research.v2.audit import write_json
from research.v2.phase12_observer import CROSS_CODES as LEGACY_CODES
from scripts.fetch_phase9b_macro_xasset import Collector
from scripts.fetch_pit_etf import Task, by_date, implemented, number, parse
from tushare_client import TushareClient

INTERVAL = 1.15
CROSS_CODES = (*LEGACY_CODES, "513100.SH")
APIS = ("fund_daily", "fund_adj", "fund_div")


def compact(day):
    return day.replace("-", "")


def task_for(api, code, day):
    stamp = compact(day)
    return Task(api, code, ex_date=stamp) if api == "fund_div" else Task(api, code, stamp, stamp)


def session_day(entry):
    return entry if isinstance(entry, str) else entry[0]


def read_quotes(folder, entries, *, codes=LEGACY_CODES, calendar=None, initial=None):
    quotes = {}
    prior = fs.FREEZE
    for entry in entries:
        day = session_day(entry)
        path = folder / "sessions" / f"{day}.json"
        if not path.is_file():
            break
        packet = fs.load(path)
        require(packet["day"] == day and packet["previous"] == prior and set(packet["quotes"]) == set(codes),
                "侧车报价日期或标的范围不符")
        require(set(packet["requests"]) == {f"{api}:{code}" for code in codes for api in APIS}, "侧车缺采集回执")
        frames = {code: {} for code in codes}
        for key, reference in packet["requests"].items():
            path = (folder / reference["file"]).resolve()
            require(path.is_relative_to(folder.resolve()) and fs.digest(path.read_bytes()) == reference["sha256"],
                    "侧车回执身份不符")
            receipt = fs.load(path)
            api, code = key.split(":")
            task = task_for(api, code, day)
            require(receipt["request"] == task.public_request and receipt["result"] == "accepted", "侧车回执请求不符")
            blob = path.with_name(path.name.removesuffix(".receipt.json") + ".json.gz").read_bytes()
            body = gzip.decompress(blob)
            require(fs.digest(blob) == receipt["gzip_sha256"] and fs.digest(body) == receipt["stored_body_sha256"],
                    "侧车原始回包哈希不符")
            if initial is not None:
                frames[code][api] = parse(task, body)
        for code, row in packet["quotes"].items():
            fs.check_bar(row, code)
            require(row["adj_factor"] > 0 and row["status"] == "open", "侧车复权因子或行情状态不符")
        if initial is not None:
            require(calendar[calendar.index(day) - 1] == prior, "侧车报价缺少上一交易日")
            old = quotes[prior]["quotes"] if prior in quotes else initial
            verified = {code: verify_session(code, day, prior, calendar, frames[code], old[code]) for code in codes}
            require(packet["quotes"] == {code: record[0] for code, record in verified.items()} and
                    sorted(packet["events"], key=lambda e: e["code"]) ==
                    sorted((event for _, event in verified.values() if event), key=lambda e: e["code"]),
                    "侧车逐日报价与核销原始回包不一致")
        quotes[day], prior = packet, day
    return quotes


def verify_session(code, day, previous, calendar, frames, old_row):
    raw_day = compact(day)
    bar = by_date(frames["fund_daily"], code)
    factors = by_date(frames["fund_adj"], code)
    require(set(bar) == set(factors) == {raw_day}
            and len(frames["fund_daily"]) == len(frames["fund_adj"]) == 1, f"{code} 当日行情或复权因子未发布")
    require(all(row["ts_code"] == code for row in frames["fund_div"]), f"{code} 分红回包代码错误")
    cash = implemented(frames["fund_div"], list(map(compact, calendar)), raw_day, raw_day).get(raw_day)
    row = {key: float(number(bar[raw_day][key])) for key in (*fs.OHLC, "amount", "vol")}
    factor = number(factors[raw_day]["adj_factor"])
    old_factor = number(old_row.get("provider_adj_factor", old_row["adj_factor"]))
    old_close = number(old_row["close"])
    require(factor > 0 and old_factor > 0, "复权因子须为正")
    ratio = factor / old_factor
    reference = old_close
    event = None
    if cash:
        dividend = number(cash["div_cash"])
        require(dividend > 0 and dividend < old_close and cash["ann_date"] < day
                and abs(dividend - (old_close - old_close / ratio))
                <= number(".001") + old_close * number(".0001") / old_factor, f"{code} 分红与复权因子无法核销")
        reference -= dividend
        event = dict(code=code, date=day, type="cash_dividend", cash=float(dividend),
                     announced=cash["ann_date"], pay_date=cash["pay_date"])
        require(event["pay_date"] is not None and date.fromisoformat(event["pay_date"]) >= date.fromisoformat(day),
                f"{code} 当日缺可用派息日期")
    else:
        require(abs(ratio - 1) <= number(".0000000001"), f"{code} 复权变化缺已核验权益事件")
    require(abs(number(row["pre_close"]) - reference) <= number(".00100001"),
            f"{code} {previous} 至 {day} 的除权参考价不符")
    fs.check_bar(row, code)
    require(row["low"] * .995 <= 10 * row["amount"] / row["vol"] <= row["high"] * 1.005,
            f"{code} 成交额与成交量单位无法核销")
    if "provider_adj_factor" in old_row:
        # Preserve the official split scale. Vendor factors are used only to reconcile the daily change.
        official = number(old_row["adj_factor"]) * old_close / reference if event else number(old_row["adj_factor"])
        return dict(row, status="open", adj_factor=float(official), provider_adj_factor=float(factor)), event
    return dict(row, status="open", adj_factor=float(factor)), event


def baseline_rows(panel, codes, vendor_factors):
    result = {}
    for code in codes:
        col = list(panel["codes"]).index(code)
        row = {key: float(panel[key][-1, col]) for key in ("close", "adj_factor")}
        if vendor_factors and code in vendor_factors:
            row["provider_adj_factor"] = vendor_factors[code]
        result[code] = row
    return result


def synchronize(folder, entries, panel, status, *, client=None, calendar=None, vendor_factors=None,
                clock=None, pause=None):
    """The entry/three-code form is retained for the archived Phase 12 replay."""
    codes = CROSS_CODES if calendar is not None else LEGACY_CODES
    with writer_lock(folder):
        initial = baseline_rows(panel, codes, vendor_factors)
        cached = read_quotes(folder, entries, codes=codes, calendar=calendar,
                             initial=initial if calendar is not None else None)
        previous = next(reversed(cached), fs.FREEZE)
        old = cached[previous]["quotes"] if cached else initial
        if not any(session_day(entry) > previous for entry in entries):
            return
        client = client or TushareClient(ROOT)
        require(client.configured, "跨资产侧车没有本地行情凭据")
        # The signed collector caps calls per instance. Keep each day in its own
        # receipt directory so the budget also applies when a delayed day is retried.
        last_dispatch = (clock or monotonic)() if cached else None
        for entry in entries:
            day = session_day(entry)
            if day <= previous:
                continue
            sessions = calendar if calendar is not None else entry[1]["calendar"]["sessions"]
            require(sessions[sessions.index(day) - 1] == previous, "侧车采集缺少上一交易日")
            root = folder / "evidence" / day
            root.mkdir(parents=True, exist_ok=True)
            collector = Collector(root, 140, client, interval=INTERVAL, clock=clock, pause=pause)
            if last_dispatch is not None:
                collector.last = max(last_dispatch, collector.last or 0)
            quotes, events, receipts = {}, [], {}
            try:
                for code in codes:
                    frames = {}
                    for api in APIS:
                        task = task_for(api, code, day)
                        collector.receipts.clear()
                        frames[api] = collector.get(task, refresh=True)
                        ref, sha = next(iter(collector.receipts.items()))
                        receipts[f"{api}:{code}"] = dict(file=(root / ref).relative_to(folder).as_posix(), sha256=sha)
                    row, event = verify_session(code, day, previous, sessions, frames, old[code])
                    quotes[code] = row
                    if event:
                        events.append(event)
                destination = folder / "sessions" / f"{day}.json"
                destination.parent.mkdir(exist_ok=True)
                write_json(destination, dict(day=day, previous=previous, quotes=quotes, events=events, requests=receipts))
                previous, old = day, quotes
            finally:
                last_dispatch = collector.last
                counter = "mock_dispatches" if clock is not None else "market_http_requests"
                status[counter] = status.get(counter, 0) + collector.calls


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, help="默认取最新已完成交易日（北京时间）")
    args = parser.parse_args()
    require_runtime_guard()
    settings = Settings.from_env()
    from research.v2.phase15_three_pillar_observer import refresh, trade_calendar
    from research.v2.phase15_forecast import refresh as refresh_forecast

    stamp = datetime.now(fs.CN)
    cutoff = stamp.date() if stamp.hour >= 15 else stamp.date() - timedelta(days=1)
    calendar = trade_calendar(settings.database)
    require(calendar and (calendar[-1] >= cutoff.isoformat() or args.date is not None), "已核验交易日历需要补充")
    day = args.date.isoformat() if args.date else max((d for d in calendar if d <= cutoff.isoformat()), default="")
    require(day in calendar and fs.FREEZE < day <= cutoff.isoformat(), "目标日须为已完成的前瞻交易日")
    status = refresh(settings, through=day, allow_market_http=True)
    refresh_forecast(settings)
    print(json.dumps(status, ensure_ascii=False))
    return int("sidecar_error" in status)


if __name__ == "__main__":
    raise SystemExit(main())
