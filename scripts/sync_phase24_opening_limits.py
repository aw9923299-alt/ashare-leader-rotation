"""Collect Tushare's dated, pre-open contract limits for the macro17 study."""

import argparse
from datetime import date, timedelta
import json
from math import isfinite
from pathlib import Path
import sys

import pyarrow as pa

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.lake.cn_futures import MACRO_PRODUCTS, PRODUCT_SPECS, standard_code, window_slices
from research.lake.offline import dump
from research.lake.phase21_storage import atomic_parquet, require_unique
from research.lake.schemas import D, F, S, lake_root, schema
from tushare_client import TushareClient, TushareError

FIELDS = ("trade_date", "ts_code", "up_limit", "down_limit")
LIMITS = schema((D, "trade_date"), (S, "contract_code"), (F, "up_limit down_limit"))
# Split conservatively before either the documented cap or a smaller gateway cap.
PAGE_CAP = 3000


def limits_for(client, product, first, last):
    response = client.query("ft_limit", dict(cont=product, start_date=first.strftime("%Y%m%d"),
                                            end_date=last.strftime("%Y%m%d")), FIELDS)
    if len(response) >= PAGE_CAP:
        if first == last:
            raise ValueError(f"ft_limit single-day cap: {product} {first}")
        middle = first + (last - first) // 2
        yield from limits_for(client, product, first, middle)
        yield from limits_for(client, product, middle + timedelta(days=1), last)
        return
    for row in response:
        day, code = date.fromisoformat(str(row["trade_date"])), row["ts_code"]
        if not first <= day <= last or not standard_code(code, product, PRODUCT_SPECS[product].exchange):
            raise ValueError(f"Unexpected ft_limit key: {product} {day} {code}")
        up, down = (float(row[key]) if row[key] is not None else float("nan") for key in FIELDS[-2:])
        if not (isfinite(up) and isfinite(down) and 0 < down < up):
            raise ValueError(f"Invalid ft_limit prices: {day} {code}")
        yield dict(trade_date=day, contract_code=code, up_limit=up, down_limit=down)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", required=True, type=date.fromisoformat)
    parser.add_argument("--end-date", required=True, type=date.fromisoformat)
    parser.add_argument("--settings-root", type=Path)
    args = parser.parse_args()
    if args.start_date > args.end_date:
        parser.error("Inverted date window")
    repo = Path(__file__).resolve().parents[1]
    root = lake_root(repo) / "cn_futures" / "opening_limits"
    client = TushareClient(args.settings_root or repo)
    client.cache = root / "provider_cache"
    records = []
    try:
        for product in MACRO_PRODUCTS:
            product_rows = [row for first, last in window_slices(args.start_date, args.end_date, 300)
                            for row in limits_for(client, product, first, last)]
            if not product_rows:
                raise ValueError(f"ft_limit returned no contract limits for {product}")
            print(json.dumps(dict(product=product, rows=len(product_rows))), flush=True)
            records.extend(product_rows)
        require_unique(records, ("trade_date", "contract_code"))
        atomic_parquet(root / "part.parquet", pa.Table.from_pylist(records, schema=LIMITS))
        dump(root / "receipt.json", dict(api="ft_limit", start=args.start_date.isoformat(), end=args.end_date.isoformat(),
                                        rows=len(records), source_receipts=client.receipts))
    except (ValueError, TushareError) as exc:
        print(json.dumps(dict(status="failed", reason=str(exc))), flush=True)
        return 1
    print(json.dumps(dict(status="ok", rows=len(records))), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
