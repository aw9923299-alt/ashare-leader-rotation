"""Verify warehouse units against published SHFE and INE stock reports."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

MAX_REPORT_BYTES = 2_000_000
STOCK_UNITS = {"SC": ("中质含硫原油", "3", "桶"), "AG": ("白银", "1", "千克"), "AU": ("黄金", "1", "千克")}


def sc_report_url(current):
    return f"https://www.shfe.com.cn/data/tradedata/future/dailydata/{current:%Y%m%d}dailystock.dat"


def verify_sc_units(raw, current, observed):
    return verify_stock_units(raw, current, observed, "SC")


def verify_stock_units(raw, current, observed, product):
    product_name, unit_code, _ = STOCK_UNITS[product]
    if len(raw) > MAX_REPORT_BYTES:
        raise ValueError("Exchange stock report exceeds size limit")
    report = json.loads(raw.decode("utf-8-sig"))
    if report["o_tradingday"] != current.strftime("%Y%m%d"):
        raise ValueError("Exchange stock report date differs")
    rows = [row for row in report["o_cursor"] if row["VARNAME"].partition("$$")[0] == product_name]
    legacy = all("REGSORT" in row for row in rows)
    if not legacy and any("REGSORT" in row for row in rows):
        raise ValueError("Mixed exchange report schemas")
    detail, regions, subtotals, totals = Counter(), defaultdict(int), {}, []
    for row in rows:
        quantity = row["WRTWGHTS"]
        if isinstance(quantity, str) and quantity.isascii() and quantity.isdecimal():
            quantity = int(quantity)
        if row["WGHTUNIT"] != unit_code or type(quantity) is not int or quantity < 0:
            raise ValueError("Exchange inventory unit or quantity differs")
        volume = quantity
        kind = row["ROWSTATUS"]
        region = row["REGSORT"] if legacy else row["REGNAME"].partition("$$")[0].strip()
        if kind != "2" and not region:
            raise ValueError("Exchange stock report lacks a region")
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
    total = sum(regions.values())
    # The gold report publishes one aggregate warehouse. Silver can publish only the
    # regional subtotal when all reported stocks are in that single region.
    published_total = totals == [total] or (not totals and (
        (product == "AU" and len(detail) == 1) or (product == "AG" and regions == subtotals)))
    if (not detail or detail != Counter(observed) or not published_total
            or any(regions.get(region) != volume for region, volume in subtotals.items())):
        raise ValueError("Exchange warehouse detail, subtotal or total differs")
    return dict(source_url=sc_report_url(current), sha256=sha256(raw).hexdigest(), verified_total=total)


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
