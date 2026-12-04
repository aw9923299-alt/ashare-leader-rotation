"""Verify historical SC warehouse units against published exchange stock reports."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

MAX_REPORT_BYTES = 2_000_000


def sc_report_url(current):
    return f"https://www.shfe.com.cn/data/tradedata/future/dailydata/{current:%Y%m%d}dailystock.dat"


def verify_sc_units(raw, current, observed):
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError("Exchange stock report exceeds size limit")
    report = json.loads(raw.decode("utf-8-sig"))
    if report["o_tradingday"] != current.strftime("%Y%m%d"):
        raise ValueError("Exchange stock report date differs")
    detail, regions, subtotals, totals = Counter(), defaultdict(int), {}, []
    for row in report["o_cursor"]:
        if row["VARNAME"].partition("$$")[0] != "中质含硫原油":
            continue
        quantity = row["WRTWGHTS"]
        if row["WGHTUNIT"] != "3" or not isinstance(quantity, str) or not quantity.isdecimal():
            raise ValueError("Exchange crude oil inventory unit or quantity differs")
        volume = int(quantity)
        kind, region = row["ROWSTATUS"], row["REGSORT"]
        if kind == "0":
            name = row["WHABBRNAME"].partition("$$")[0].strip()
            if not name:
                raise ValueError("Exchange stock report lacks a warehouse name")
            if volume:
                detail[name, volume] += 1
            regions[region] += volume
        elif kind == "1" and region not in subtotals:
            subtotals[region] = volume
        elif kind == "2":
            totals.append(volume)
        else:
            raise ValueError("Unexpected exchange stock report row type")
    if (not detail or detail != Counter(observed) or totals != [sum(regions.values())]
            or any(regions.get(region) != volume for region, volume in subtotals.items())):
        raise ValueError("Exchange crude oil detail, subtotal or total differs")
    return dict(source_url=sc_report_url(current), sha256=sha256(raw).hexdigest(), verified_total=totals[0])


def local_sc_report(root, current, download):
    path = Path(root)/"cn_futures/evidence/ine"/current.strftime("%Y%m%d")/"dailystock.dat"
    if path.is_file():
        return path.read_bytes()
    raw = download(sc_report_url(current))
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError("Exchange stock report exceeds size limit")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".tmp")
    partial.write_bytes(raw)
    partial.replace(path)
    return raw
