"""Raw Tushare futures tape, causal roll schedule, and inventory signals."""
from collections import defaultdict
from datetime import date, timedelta
import json
from math import isfinite
import re
from unicodedata import normalize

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
BASIC = ("ts_code", "exchange", "fut_code", "multiplier", "per_unit", "list_date", "delist_date", "quote_unit")
BARS = ("ts_code", "trade_date", "open", "high", "low", "close", "settle", "pre_settle", "vol", "oi", "amount")
DAILY_LIMIT = 2000
WSR_CLASSIFIERS = ("year", "grade", "brand", "place", "is_ct")
WSR_DETAILS = (*WSR, "wh_id", "area", *WSR_CLASSIFIERS)
WSR_LIMIT = 1000


def warehouse_site(row, name):
    """Identify a published site and the separately reported receipt categories."""
    site = str(row.get("wh_id") or "").strip() or name
    qualifiers = tuple("" if row.get(key) is None else str(row[key]).strip() for key in WSR_CLASSIFIERS)
    return site, str(row.get("area") or "").strip(), qualifiers


def warehouse_scope(rows, product, exchange):
    if product != "CU" or exchange != "SHFE":
        return rows
    # Some Tushare responses use CU for both SHFE copper and INE bonded copper.
    international = re.compile(r"国际|保税|(?<![A-Z])BC(?![A-Z])")
    return [row for row in rows if not international.search(normalize("NFKC", row.get("fut_name") or "").upper())]


def normalize_untraded_quotes(rows, contracts):
    """Decode the source's zero OHL sentinel without allowing zero prices in the lake."""
    def number(raw):
        return float(raw) if raw is not None and str(raw).strip() else None

    normalized = []
    for row in rows:
        if (row["ts_code"].upper() in contracts and number(row["vol"]) == 0 and number(row["amount"]) == 0
                and all(number(row[k]) == 0 for k in ("open", "high", "low"))):
            settlement = number(row["settle"])
            if settlement is not None and isfinite(settlement) and settlement > 0 and number(row["close"]) == settlement:
                row = dict(row, open=None, high=None, low=None)
        normalized.append(row)
    return normalized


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
        # Commodity contracts are quoted per unit and publish unit size per lot.
        multiplier = row["multiplier"]
        if multiplier is None or isinstance(multiplier, str) and not multiplier.strip():
            multiplier = row.get("per_unit")
        if multiplier is None or isinstance(multiplier, str) and not multiplier.strip():
            raise ValueError("Missing futures multiplier and per-lot quantity")
        multiplier = float(multiplier)
        if listing > expiry or not isfinite(multiplier) or multiplier <= 0:
            raise ValueError("Invalid futures listing dates or multiplier")
        yield dict(contract_code=code, underlying=product, exchange=exchange, multiplier=multiplier,
                   list_date=listing, delist_date=expiry, price_unit=row["quote_unit"])


def daily_rows(rows, current, exchange, contracts):
    if len(rows) >= DAILY_LIMIT:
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
        values = {k: float(row[k]) for k in ("settle", "pre_settle", "vol", "oi")}
        if (any(not isfinite(value) for value in values.values())
                or values["settle"] <= 0 or values["pre_settle"] <= 0
                or values["vol"] < 0 or values["oi"] < 0):
            raise ValueError("Invalid futures settlement, volume or open interest")
        inactive = values["vol"] == 0
        for field in ("open", "high", "low", "close", "amount"):
            raw = row[field]
            if raw is None or isinstance(raw, str) and not raw.strip():
                if not inactive:
                    raise ValueError(f"Missing {field} on traded futures bar")
                values[field] = 0.0 if field == "amount" else None
            else:
                value = float(raw)
                if not isfinite(value) or value < 0 or field != "amount" and value == 0:
                    raise ValueError(f"Invalid futures {field}")
                values[field] = value
        high, low = values["high"], values["low"]
        if (high is not None and any(values[k] is not None and values[k] > high for k in ("open", "close", "low"))
                or low is not None and any(values[k] is not None and values[k] < low for k in ("open", "close"))):
            raise ValueError("Inconsistent futures high and low")
        yield dict(trade_date=current, contract_code=code, underlying=contract["underlying"],
                   exchange=exchange, multiplier=contract["multiplier"], margin_rate=None, **values)


def daily_batch(client, checkpoint, exchange, stamp, contracts, all_exchanges, *, resume):
    """Keep date batching when the gateway accepts a contract suffix as the venue."""
    def fetch(path, params):
        if not resume or not path.is_file():
            dump(path, client.query("fut_daily", {"trade_date": stamp, **params}, BARS))
        return load(path)

    for alias in EXCHANGES[exchange]:
        folder = checkpoint / exchange
        if alias != exchange:
            folder /= alias
        rows = fetch(folder / f"{stamp}.json", {"exchange": alias})
        if rows:
            return rows
    if stamp not in all_exchanges:
        all_exchanges[stamp] = fetch(checkpoint / "all_exchanges" / f"{stamp}.json", {})
    rows = all_exchanges[stamp]
    if len(rows) >= DAILY_LIMIT:
        raise ValueError("All-exchange daily response may be truncated")
    return [row for row in rows if (contract := contracts.get(row["ts_code"].upper()))
            and contract["exchange"] == exchange]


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
                )) * coalesce(d.close, d.settle) AS cont_close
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


def synchronize(root, client, products, start, end, *, resume=False, on_progress=None):
    if not products or any(not re.fullmatch("[A-Z]{1,3}", p) for p in products) or start > end:
        raise ValueError("Invalid futures products or date window")
    with open_catalog(root) as conn:
        try:
            counts = _ingest(root, client, set(products), start, end, resume, on_progress=on_progress)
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


def _ingest(root, client, products, start, end, resume, *, on_progress=None):
    market = root / "cn_futures"
    stage = "拉取 6 交易所合约主档"
    if on_progress:
        on_progress(stage, 0, len(EXCHANGES), "开始读取合约主档")
    metadata = []
    for completed, exchange in enumerate(EXCHANGES, 1):
        rows = client.query("fut_basic", {"exchange": exchange, "fut_type": "1"}, BASIC)
        metadata.extend(contract_rows(rows, exchange, products))
        if on_progress:
            on_progress(stage, completed, len(EXCHANGES), "已读取交易所主档", {"current_item": exchange})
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
    sessions = [start + timedelta(days=offset) for offset in range((end-start).days+1)
                if (start.weekday() + offset) % 7 < 5]
    stage = "按日同步期货行情与仓单"
    if on_progress:
        on_progress(stage, 0, len(sessions), "准备按交易日核查")
    for completed, current in enumerate(sessions, 1):
        stamp = current.strftime("%Y%m%d")
        all_exchanges = {}
        for exchange in exchanges:
            batch = daily_batch(client, checkpoint, exchange, stamp, contracts, all_exchanges, resume=resume)
            raw_bars = normalize_untraded_quotes(batch, contracts)
            bar_parts[exchange, current.year].extend(daily_rows(raw_bars, current, exchange, contracts))
        receipt = checkpoint / "warehouse_v2" / f"{stamp}.json"
        if not resume or not receipt.is_file():
            dump(receipt, client.query("fut_wsr", {"trade_date": stamp}, WSR_DETAILS))
        raw = load(receipt)
        for product in sorted(products):
            exchange = next(row["exchange"] for row in metadata if row["underlying"] == product)
            pattern = {product: "|".join(EXCHANGES[exchange])}
            product_rows = raw
            if len(raw) >= WSR_LIMIT:
                symbol_receipt = checkpoint / "warehouse_v2" / product / f"{stamp}.json"
                if not resume or not symbol_receipt.is_file():
                    dump(symbol_receipt, client.query("fut_wsr", {"trade_date": stamp, "symbol": product}, WSR_DETAILS))
                product_rows = load(symbol_receipt)
                if len(product_rows) >= WSR_LIMIT:
                    raise ValueError("Product warehouse response may be truncated")
            scoped = warehouse_scope(product_rows, product, exchange)
            if result := warehouse(scoped, stamp, product, products=pattern, identity=warehouse_site):
                total, unit, details = result
                stocks.append(dict(trade_date=current, underlying=product, exchange=exchange,
                                   total_vol=total, unit=unit, warehouses=json.dumps(details)))
        if on_progress:
            on_progress(stage, completed, len(sessions), "已处理日线与仓单回执", {"current_item": str(current)})
    retrieved = {r["underlying"] for part in bar_parts.values() for r in part}
    listed = {r["underlying"] for r in metadata if r["list_date"] <= end and r["delist_date"] >= start}
    if retrieved and listed - retrieved:
        raise ValueError("Incomplete futures product coverage in the requested window")
    for (exchange, year), bars in bar_parts.items():
        validate_daily(bars)
        upsert(market / f"daily_bars/exchange={exchange}/year={year}/part.parquet", FUT_BARS,
               ("trade_date", "contract_code"), bars)
    bars = [r for path in market.glob("daily_bars/exchange=*/year=*/part.parquet")
            for r in pq.ParquetFile(path).read().to_pylist()]
    validate_daily(bars)
    stage = "生成无未来函数主力换月表"
    if on_progress:
        on_progress(stage, 0, 1, "按上一会话持仓量计算主力")
    rolls = list(roll_map(bars, contracts))
    atomic_parquet(market / "dominant_map/part.parquet", pa.Table.from_pylist(rolls, schema=ROLL_PHASE21))
    path = market / "warehouse_receipts/part.parquet"
    if on_progress:
        on_progress(stage, 1, 1, "主力换月表已落盘")
    stage = "聚合仓单去库指标"
    if on_progress:
        on_progress(stage, 0, 1, "计算仓单跨日变动")
    old = pq.ParquetFile(path).read().to_pylist() if path.is_file() else []
    inventory = list(inventory_rows({(r["trade_date"],r["underlying"]): r for r in old+stocks}.values()))
    atomic_parquet(path, pa.Table.from_pylist(inventory, schema=RECEIPTS_PHASE21))
    if on_progress:
        on_progress(stage, 1, 1, "仓单去库指标已落盘")
    return {name: (max((r[field] for r in data), default=None), len(data)) for name, field, data in
            (("contracts","list_date",metadata), ("daily_bars","trade_date",bars),
             ("dominant_map","trade_date",rolls), ("warehouse_receipts","trade_date",inventory))}
