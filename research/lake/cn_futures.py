"""Raw Tushare futures tape, causal roll schedule, and inventory signals."""
from collections import defaultdict
from datetime import date, timedelta
import json
from math import isfinite
import re

import pyarrow as pa
import pyarrow.parquet as pq

from research.lake.offline import dump, load
from research.lake.phase21_storage import (atomic_parquet, day, open_catalog, parquet_view,
                                           register_phase20, require_unique, upsert, watermark)
from research.lake.schemas import D, F, S, FUT_BARS, RECEIPTS_PHASE21, ROLL_PHASE21, schema, validate_market
from scripts.sync_phase19_hard_data import WSR, warehouse

EXCHANGES = {"SHFE": ("SHFE", "SHF"), "DCE": ("DCE",), "CZCE": ("CZCE", "ZCE"),
             "INE": ("INE",), "GFEX": ("GFEX", "GFE"), "CFFEX": ("CFFEX", "CFX")}
PRODUCTS = ("CU", "AL", "AU", "AG", "RB", "LH", "LC", "IF")
CONTRACT = schema((S, "contract_code underlying exchange"), (F, "multiplier"),
                  (D, "list_date delist_date"), (S, "price_unit"))
BASIC = ("ts_code", "exchange", "fut_code", "multiplier", "list_date", "delist_date", "quote_unit")
BARS = ("ts_code", "trade_date", "open", "high", "low", "close", "settle", "pre_settle", "vol", "oi", "amount")
NUMBERS = BARS[2:]


def standard_code(code, product, exchange):
    suffixes = "|".join(EXCHANGES[exchange])
    digits = "3,4" if exchange == "CZCE" else "4"
    return bool(re.fullmatch(rf"{product}\d{{{digits}}}\.(?:{suffixes})", code))


def contract_rows(rows, exchange, products):
    for row in rows:
        code, product = row["ts_code"].upper(), row["fut_code"].upper()
        if product not in products or not standard_code(code, product, exchange):
            continue
        if row["exchange"].upper() not in EXCHANGES[exchange]:
            raise ValueError("Contract exchange differs from request")
        listing, expiry = day(row["list_date"]), day(row["delist_date"])
        multiplier = float(row["multiplier"])
        if listing > expiry or not isfinite(multiplier) or multiplier <= 0:
            raise ValueError("Invalid futures listing dates or multiplier")
        yield dict(contract_code=code, underlying=product, exchange=exchange, multiplier=multiplier,
                   list_date=listing, delist_date=expiry, price_unit=row["quote_unit"])


def daily_rows(rows, current, exchange, contracts):
    if len(rows) >= 2000:
        raise ValueError("Exchange daily response may be truncated")
    for row in rows:
        code = row["ts_code"].upper()
        contract = contracts.get(code)
        if contract is None:
            continue
        if day(row["trade_date"]) != current or contract["exchange"] != exchange:
            raise ValueError("Contract bar does not match requested date and exchange")
        if not contract["list_date"] <= current <= contract["delist_date"]:
            raise ValueError("Contract bar outside listing interval")
        values = {k: float(row[k]) for k in NUMBERS}
        yield dict(trade_date=current, contract_code=code, underlying=contract["underlying"],
                   exchange=exchange, multiplier=contract["multiplier"], margin_rate=None, **values)


def validate_daily(rows):
    require_unique(rows, ("trade_date", "contract_code"))
    validate_market("cn_futures_daily_bars", pa.Table.from_pylist(rows, schema=FUT_BARS))


def roll_map(rows, contracts):
    """Today's selection uses only the prior session's tape and known listing intervals."""
    groups = defaultdict(lambda: defaultdict(list))
    exchange_sessions = defaultdict(set)
    for row in rows:
        groups[row["exchange"], row["underlying"]][row["trade_date"]].append(row)
        exchange_sessions[row["exchange"]].add(row["trade_date"])
    for (exchange, product), dates in sorted(groups.items()):
        previous, selected, prior_day = [], None, None
        expiry_floor = date.min
        for current in sorted(exchange_sessions[exchange]):
            candidates = {r["contract_code"]: r for r in previous
                          if contracts[r["contract_code"]]["delist_date"] >= current
                          and contracts[r["contract_code"]]["list_date"] <= current
                          and contracts[r["contract_code"]]["delist_date"] >= expiry_floor
                          and (contracts[r["contract_code"]]["delist_date"] > expiry_floor
                               or r["contract_code"] == selected)}
            if candidates:
                def rank(row):
                    return (-row["oi"], -row["vol"], contracts[row["contract_code"]]["delist_date"], row["contract_code"])

                winner = min(candidates.values(), key=rank)
                code = winner["contract_code"]
                expiry = contracts[code]["delist_date"]
                following = [r for r in candidates.values() if contracts[r["contract_code"]]["delist_date"] > expiry]
                next_code = min(following, key=rank)["contract_code"] if following else None
                old = next((r for r in previous if r["contract_code"] == selected), None)
                switched = selected is not None and code != selected
                if switched and old is None:
                    raise ValueError("Old contract prior settlement unavailable on roll")
                ratio = old["settle"] / winner["settle"] if switched else 1.0
                spread = winner["settle"] - old["settle"] if switched else 0.0
                yield dict(trade_date=current, underlying=product, dominant_contract=code, next_contract=next_code,
                           is_roll_day=switched, oi_as_of=prior_day, roll_ratio=ratio, roll_spread=spread)
                selected, expiry_floor = code, expiry
            previous, prior_day = dates.get(current, []), current


def inventory_rows(rows):
    history = defaultdict(list)
    for row in sorted(rows, key=lambda r: (r["underlying"], r["trade_date"])):
        values = history[row["underlying"]]
        if values and values[-1]["unit"].casefold() != row["unit"].casefold():
            raise ValueError("Mixed warehouse units across sessions")
        prior = values[-20]["total_vol"] if len(values) >= 20 else 0
        yield row | {"daily_change": row["total_vol"] - values[-1]["total_vol"] if values else None,
                     "destock_20d": 1 - row["total_vol"] / prior if prior else None}
        values.append(row)


def register_futures(conn, root):
    parquet_view(conn, "v_cn_futures_contracts", root, "cn_futures/contracts.parquet",
                 (("contract_code", "VARCHAR"), ("underlying", "VARCHAR"), ("exchange", "VARCHAR"),
                  ("multiplier", "DOUBLE"), ("list_date", "DATE"), ("delist_date", "DATE"), ("price_unit", "VARCHAR")))
    roll = root / "cn_futures/dominant_map/part.parquet"
    if not roll.is_file() or "oi_as_of" in pq.read_schema(roll).names:
        parquet_view(conn, "v_phase21_futures_roll", root, "cn_futures/dominant_map/part.parquet",
                     (("trade_date", "DATE"), ("underlying", "VARCHAR"), ("dominant_contract", "VARCHAR"),
                      ("next_contract", "VARCHAR"), ("roll_ratio", "DOUBLE"), ("roll_spread", "DOUBLE"),
                      ("is_roll_day", "BOOLEAN"), ("oi_as_of", "DATE")))
    else:
        conn.execute("CREATE OR REPLACE VIEW v_phase21_futures_roll AS SELECT *, false AS is_roll_day, "
                     "NULL::DATE AS oi_as_of FROM v_cn_futures_dominant_map WHERE false")
    conn.execute("""
        CREATE OR REPLACE VIEW v_cn_futures_dominant_bars AS
        WITH adjusted AS (
            SELECT r.*, d.* EXCLUDE (trade_date, underlying),
                exp(sum(ln(r.roll_ratio)) OVER (
                    PARTITION BY r.underlying ORDER BY r.trade_date ROWS UNBOUNDED PRECEDING
                )) * d.close AS cont_close
            FROM v_phase21_futures_roll r LEFT JOIN v_cn_futures_daily_bars d
                ON r.trade_date=d.trade_date AND r.dominant_contract=d.contract_code AND r.underlying=d.underlying
        )
        SELECT *, cont_close / nullif(lag(cont_close) OVER (PARTITION BY underlying ORDER BY trade_date), 0)-1 AS cont_ret
        FROM adjusted;
        CREATE OR REPLACE VIEW v_cn_futures_inventory_signals AS
        WITH inventory AS (
            SELECT trade_date, underlying, unit, total_vol,
                   total_vol-lag(total_vol) OVER w AS daily_change,
                   1-total_vol/nullif(lag(total_vol,5) OVER w,0) AS destock_5d,
                   1-total_vol/nullif(lag(total_vol,20) OVER w,0) AS destock_20d
            FROM v_cn_futures_warehouse_receipts WINDOW w AS (PARTITION BY underlying ORDER BY trade_date)
        ), momentum AS (
            SELECT trade_date, underlying, dominant_contract, cont_close, cont_ret,
                   cont_close/nullif(lag(cont_close,20) OVER w,0)-1 AS momentum_20d,
                   cont_close/nullif(lag(cont_close,60) OVER w,0)-1 AS momentum_60d
            FROM v_cn_futures_dominant_bars WINDOW w AS (PARTITION BY underlying ORDER BY trade_date)
        )
        SELECT m.*, i.* EXCLUDE (trade_date,underlying) FROM momentum m LEFT JOIN inventory i USING (trade_date,underlying);
    """)


def synchronize(root, client, products, start, end, *, resume=False):
    if not products or any(not re.fullmatch("[A-Z]{1,3}", p) for p in products) or start > end:
        raise ValueError("Invalid futures products or date window")
    with open_catalog(root) as conn:
        try:
            counts = _ingest(root, client, set(products), start, end, resume)
            register_phase20(conn, root)
            register_futures(conn, root)
        except Exception:
            for dataset in ("contracts", "daily_bars", "dominant_map", "warehouse_receipts"):
                watermark(conn, f"cn_futures/{dataset}", None, status="failed")
            raise
        for dataset, (last, size) in counts.items():
            watermark(conn, f"cn_futures/{dataset}", last, status="ok" if size else "empty", rows=size,
                      requested_through=end.isoformat())
    return {dataset: size for dataset, (_, size) in counts.items()}


def _ingest(root, client, products, start, end, resume):
    market = root / "cn_futures"
    metadata = [r for exchange in EXCHANGES for r in
                contract_rows(client.query("fut_basic", {"exchange": exchange, "fut_type": "1"}, BASIC), exchange, products)]
    require_unique(metadata, ("contract_code",))
    missing = products - {row["underlying"] for row in metadata}
    if missing:
        raise ValueError("Tushare lacks contract metadata for requested products")
    path = market / "contracts.parquet"
    upsert(path, CONTRACT, ("contract_code",), metadata)
    contracts = {row["contract_code"]: row for row in pq.ParquetFile(path).read().to_pylist()}
    exchanges = sorted({row["exchange"] for row in metadata})
    checkpoint = market / "checkpoints"
    bar_parts = defaultdict(list)
    stocks = []
    for offset in range((end-start).days+1):
        current = start+timedelta(days=offset)
        if current.weekday() >= 5:
            continue
        stamp = current.strftime("%Y%m%d")
        for exchange in exchanges:
            receipt = checkpoint / exchange / f"{stamp}.json"
            if not resume or not receipt.is_file():
                dump(receipt, client.query("fut_daily", {"trade_date": stamp, "exchange": exchange}, BARS))
            bar_parts[exchange, current.year].extend(daily_rows(load(receipt), current, exchange, contracts))
        receipt = checkpoint / "warehouse" / f"{stamp}.json"
        if not resume or not receipt.is_file():
            dump(receipt, client.query("fut_wsr", {"trade_date": stamp}, WSR))
        raw = load(receipt)
        for product in sorted(products):
            exchange = next(row["exchange"] for row in metadata if row["underlying"] == product)
            pattern = {product: "|".join(EXCHANGES[exchange])}
            product_rows = raw
            if len(raw) >= 1500:
                symbol_receipt = checkpoint / "warehouse" / product / f"{stamp}.json"
                if not resume or not symbol_receipt.is_file():
                    dump(symbol_receipt, client.query("fut_wsr", {"trade_date": stamp, "symbol": product}, WSR))
                product_rows = load(symbol_receipt)
            if result := warehouse(product_rows, stamp, product, products=pattern):
                total, unit, details = result
                stocks.append(dict(trade_date=current, underlying=product, exchange=exchange,
                                   total_vol=total, unit=unit, warehouses=json.dumps(details)))
    for (exchange, year), bars in bar_parts.items():
        validate_daily(bars)
        upsert(market / f"daily_bars/exchange={exchange}/year={year}/part.parquet", FUT_BARS,
               ("trade_date", "contract_code"), bars)
    bars = [r for path in market.glob("daily_bars/exchange=*/year=*/part.parquet")
            for r in pq.ParquetFile(path).read().to_pylist()]
    validate_daily(bars)
    rolls = list(roll_map(bars, contracts))
    atomic_parquet(market / "dominant_map/part.parquet", pa.Table.from_pylist(rolls, schema=ROLL_PHASE21))
    path = market / "warehouse_receipts/part.parquet"
    old = pq.ParquetFile(path).read().to_pylist() if path.is_file() else []
    inventory = list(inventory_rows({(r["trade_date"],r["underlying"]): r for r in old+stocks}.values()))
    atomic_parquet(path, pa.Table.from_pylist(inventory, schema=RECEIPTS_PHASE21))
    return {name: (max((r[field] for r in data), default=None), len(data)) for name, field, data in
            (("contracts","list_date",metadata), ("daily_bars","trade_date",bars),
             ("dominant_map","trade_date",rolls), ("warehouse_receipts","trade_date",inventory))}
