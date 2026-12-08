"""Raw Tushare futures tape, causal roll schedule, and inventory signals."""
from collections import defaultdict
from datetime import date, timedelta
import json
from math import isfinite
import re

import pyarrow as pa
import pyarrow.parquet as pq

from research.cn_futures.products import (ALL_PRODUCT_SPECS, ALL_PRODUCTS, LEGACY_PRODUCTS, MACRO_CTA_BUCKETS,
                                          MACRO_PRODUCTS, PRESETS, PRODUCT_SPECS, VOL_SESSIONS)
from research.lake.offline import dump, load
from research.lake.phase21_storage import (atomic_parquet, day, open_catalog, parquet_view,
                                           register_phase20, require_unique, upsert, watermark)
from research.lake.schemas import D, F, S, FUT_BARS, OHLC, RECEIPTS_PHASE21, ROLL_PHASE21, schema, validate_market
from scripts.sync_phase19_hard_data import (WSR_DETAILS, WSR_LIMIT, WarehouseEvidenceError, warehouse, warehouse_scope,
                                           warehouse_site)

EXCHANGES = {"SHFE": ("SHFE", "SHF"), "DCE": ("DCE",), "CZCE": ("CZCE", "ZCE"),
             "INE": ("INE",), "GFEX": ("GFEX", "GFE"), "CFFEX": ("CFFEX", "CFX")}
PRODUCTS = LEGACY_PRODUCTS
CONTRACT = schema((S, "contract_code underlying exchange"), (F, "multiplier"),
                  (D, "list_date delist_date"), (S, "price_unit"))
BASIC = ("ts_code", "exchange", "fut_code", "multiplier", "per_unit", "list_date", "delist_date", "quote_unit")
BARS = ("ts_code", "trade_date", "open", "high", "low", "close", "settle", "pre_settle", "vol", "oi", "amount")
DAILY_LIMIT = 2000
SYNC_MODES = ("auto", "daily", "range")
WSR_WINDOW_DAYS = 90
OHL = ("open", "high", "low")
DELIVERY_WINDOW_DAYS = 31


class RangeAdmissionError(ValueError):
    """Fixed codes for a provider range that cannot be admitted."""


def sync_mode(mode, start, end):
    if mode not in SYNC_MODES:
        raise ValueError("Invalid futures sync mode")
    return ("range" if (end - start).days + 1 > 30 else "daily") if mode == "auto" else mode


def optional_price(raw):
    return float(raw) if raw is not None and str(raw).strip() else None


def normalize_untraded_quotes(rows, contracts):
    """Normalize the provider's absent continuous-auction prices."""
    normalized = []
    for row in rows:
        if row["ts_code"].upper() in contracts:
            ohl = tuple(optional_price(row[k]) for k in OHL)
            vol = optional_price(row["vol"])
            if vol is not None and vol > 0 and ohl in ((None,)*3, (0,)*3):
                prices = (optional_price(row[k]) for k in ("close", "settle", "pre_settle"))
                if all(p is not None and isfinite(p) and p > 0 for p in prices):
                    row = dict(row, open=None, high=None, low=None)
            elif (vol == 0 and ohl == (0,)*3 and optional_price(row["amount"]) == 0
                  and (settle := optional_price(row["settle"])) is not None and isfinite(settle)
                  and settle > 0 and optional_price(row["close"]) == settle):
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
        ohlc = tuple(optional_price(row[k]) for k in OHLC.split())
        in_delivery_window = (contract["delist_date"] - current).days <= DELIVERY_WINDOW_DAYS
        delivery_unpriced = in_delivery_window and ohlc in ((None,) * 4, (0,) * 4)
        # The existing close-only tape keeps its reported close even when all
        # continuous-auction prices are missing. The 31-day gate applies when
        # the close is also absent.
        unpriced_open = not inactive and ohlc[:3] in ((None,) * 3, (0,) * 3)
        for field in ("open", "high", "low", "close", "amount"):
            raw = row[field]
            if (delivery_unpriced and field != "amount") or (unpriced_open and field in OHL):
                values[field] = None
            elif raw is None or isinstance(raw, str) and not raw.strip():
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


def validate_daily(rows, contracts=None):
    require_unique(rows, ("trade_date", "contract_code"))
    if contracts is not None:
        for row in rows:
            if row["vol"] and row["open"] is None:
                contract = contracts.get(row["contract_code"])
                if contract is None or not contract["list_date"] <= row["trade_date"] <= contract["delist_date"]:
                    raise ValueError("Unpriced futures bar outside confirmed listing interval")
                if row["close"] is None and (contract["delist_date"] - row["trade_date"]).days > DELIVERY_WINDOW_DAYS:
                    raise ValueError("Unpriced traded bar is outside the delivery window")
    validate_market("cn_futures_daily_bars", pa.Table.from_pylist(rows, schema=FUT_BARS))


def dominant_rank(row, contracts):
    code = row["contract_code"]
    return -row["oi"], -row["vol"], contracts[code]["delist_date"], code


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
                    return dominant_rank(row, contracts)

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
    conn.execute(f"""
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
                   1-total_vol/nullif(lag(total_vol,20) OVER w,0) AS destock_20d,
                   list(total_vol) OVER (PARTITION BY underlying ORDER BY trade_date
                       ROWS BETWEEN 119 PRECEDING AND CURRENT ROW) AS recent
            FROM v_cn_futures_warehouse_receipts WINDOW w AS (PARTITION BY underlying ORDER BY trade_date)
        ), momentum AS (
            SELECT trade_date, underlying, dominant_contract, cont_close, cont_ret,
                   cont_close/nullif(lag(cont_close,20) OVER w,0)-1 AS momentum_20d,
                   cont_close/nullif(lag(cont_close,60) OVER w,0)-1 AS momentum_60d
            FROM v_cn_futures_dominant_bars WINDOW w AS (PARTITION BY underlying ORDER BY trade_date)
        )
        SELECT m.*, i.* EXCLUDE (trade_date,underlying,recent),
            CASE WHEN len(i.recent)=120 THEN
                len(list_filter(i.recent, value -> value <= i.total_vol))/120.0 END AS wsr_rank_120d
        FROM momentum m LEFT JOIN inventory i USING (trade_date,underlying);
        CREATE OR REPLACE VIEW v_cn_futures_term_structure AS
        SELECT r.trade_date, r.underlying, r.dominant_contract, r.next_contract, r.oi_as_of,
            c1.delist_date AS dominant_expiry, c2.delist_date AS next_expiry,
            (coalesce(d1.settle,d1.close)/nullif(coalesce(d2.settle,d2.close),0)-1.0)
              *365.0/greatest(15.0,datediff('day',c1.delist_date,c2.delist_date)) AS carry_ann
        FROM v_phase21_futures_roll r
        LEFT JOIN v_cn_futures_daily_bars d1 ON (r.trade_date,r.dominant_contract)=(d1.trade_date,d1.contract_code)
        LEFT JOIN v_cn_futures_daily_bars d2 ON (r.trade_date,r.next_contract)=(d2.trade_date,d2.contract_code)
        LEFT JOIN v_cn_futures_contracts c1 ON r.dominant_contract=c1.contract_code
        LEFT JOIN v_cn_futures_contracts c2 ON r.next_contract=c2.contract_code;
        CREATE OR REPLACE VIEW v_cn_futures_cta_panel AS
        WITH risk AS (
            SELECT trade_date,underlying,dominant_contract,is_roll_day,oi_as_of,settle,multiplier,
                -- Both columns are annualized decimals on a 242-session year.
                CASE WHEN count(cont_ret) OVER w20=20 THEN stddev_samp(cont_ret) OVER w20 * sqrt({float(VOL_SESSIONS)}) END AS vol_20d,
                CASE WHEN count(cont_ret) OVER w60=60 THEN stddev_samp(cont_ret) OVER w60 * sqrt({float(VOL_SESSIONS)}) END AS vol_60d
            FROM v_cn_futures_dominant_bars
            WINDOW w20 AS (PARTITION BY underlying ORDER BY trade_date ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
                   w60 AS (PARTITION BY underlying ORDER BY trade_date ROWS BETWEEN 59 PRECEDING AND CURRENT ROW)
        )
        SELECT risk.*, i.momentum_20d AS ret_20d, i.momentum_60d AS ret_60d,
               t.carry_ann, i.destock_5d, i.destock_20d, i.wsr_rank_120d
        FROM risk LEFT JOIN v_cn_futures_term_structure t USING (trade_date,underlying)
                  LEFT JOIN v_cn_futures_inventory_signals i USING (trade_date,underlying);
    """)


def synchronize(root, client, products, start, end, *, resume=False, on_progress=None, mode="auto", audit=None,
                czce_workbook=None, ine_report=None):
    if not products or not set(products) <= ALL_PRODUCT_SPECS.keys() or start > end:
        raise ValueError("Invalid futures products or date window")
    selected = sync_mode(mode, start, end)
    diagnostics = {} if audit is None else audit
    diagnostics["mode"] = selected
    with open_catalog(root) as conn:
        try:
            counts = _ingest(root, client, set(products), start, end, resume, on_progress=on_progress,
                             mode=selected, audit=diagnostics, czce_workbook=czce_workbook, ine_report=ine_report)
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


def _ingest(root, client, products, start, end, resume, *, on_progress=None, mode="daily", audit=None,
            czce_workbook=None, ine_report=None):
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
    requested_contracts = {code: row for code, row in contracts.items() if row["underlying"] in products}
    checkpoint = market / "checkpoints"
    if mode == "range":
        bar_parts, stocks = range_backfill(client, checkpoint, requested_contracts, start, end, resume,
                                           on_progress, audit if audit is not None else {},
                                           czce_workbook=czce_workbook, ine_report=ine_report)
    else:
        bar_parts, stocks = daily_backfill(client, checkpoint, requested_contracts, metadata, start, end,
                                           resume, on_progress, czce_workbook=czce_workbook, ine_report=ine_report)
    for (exchange, year), bars in bar_parts.items():
        if not bars:
            continue
        validate_daily(bars, contracts)
        upsert(market / f"daily_bars/exchange={exchange}/year={year}/part.parquet", FUT_BARS,
               ("trade_date", "contract_code"), bars)
    bars = [r for path in market.glob("daily_bars/exchange=*/year=*/part.parquet")
            for r in pq.ParquetFile(path).read().to_pylist()]
    validate_daily(bars, contracts)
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


def warehouse_observation(product, current, rows, *, czce_workbook=None, ine_report=None):
    exchange = ALL_PRODUCT_SPECS[product].exchange
    scope = warehouse_scope(rows, product, exchange)
    aliases = {product: "|".join(EXCHANGES[exchange])}
    try:
        result = warehouse(scope, current.strftime("%Y%m%d"), product, products=aliases, identity=warehouse_site,
                           czce_workbook=czce_workbook, ine_report=ine_report)
    except WarehouseEvidenceError as exc:
        raise RangeAdmissionError(str(exc)) from None
    if result:
        total, unit, details = result
        return dict(trade_date=current, underlying=product, exchange=exchange,
                    total_vol=total, unit=unit, warehouses=json.dumps(details))
    return None


def daily_backfill(client, checkpoint, requested_contracts, metadata, start, end, resume, on_progress, *,
                   czce_workbook=None, ine_report=None):
    bar_parts = defaultdict(list)
    stocks = []
    sessions = [start + timedelta(days=offset) for offset in range((end-start).days+1)
                if (start.weekday() + offset) % 7 < 5]
    stage = "按日同步期货行情与仓单"
    if on_progress:
        on_progress(stage, 0, len(sessions), "准备按交易日核查")
    for completed, current in enumerate(sessions, 1):
        stamp = current.strftime("%Y%m%d")
        active = {row["underlying"] for row in metadata if row["list_date"] <= current <= row["delist_date"]}
        all_exchanges = {}
        observed = set()
        for exchange in sorted({ALL_PRODUCT_SPECS[product].exchange for product in active}):
            batch = daily_batch(client, checkpoint, exchange, stamp, requested_contracts, all_exchanges, resume=resume)
            raw_bars = normalize_untraded_quotes(batch, requested_contracts)
            rows = list(daily_rows(raw_bars, current, exchange, requested_contracts))
            observed.update(row["underlying"] for row in rows if row["underlying"] in active)
            bar_parts[exchange, current.year].extend(rows)
        if observed and active - observed:
            raise ValueError("Incomplete futures product coverage in an observed session")
        receipt_products = {product for product in observed if not ALL_PRODUCT_SPECS[product].cash_settled}
        if not receipt_products:
            if on_progress:
                on_progress(stage, completed, len(sessions), "无当日适用仓单的行情", {"current_item": str(current)})
            continue
        receipt = checkpoint / "warehouse_v2" / f"{stamp}.json"
        if not resume or not receipt.is_file():
            dump(receipt, client.query("fut_wsr", {"trade_date": stamp}, WSR_DETAILS))
        raw = load(receipt)
        for product in sorted(receipt_products):
            product_rows = raw
            if len(raw) >= WSR_LIMIT:
                symbol_receipt = checkpoint / "warehouse_v2" / product / f"{stamp}.json"
                if not resume or not symbol_receipt.is_file():
                    dump(symbol_receipt, client.query("fut_wsr", {"trade_date": stamp, "symbol": product}, WSR_DETAILS))
                product_rows = load(symbol_receipt)
                if len(product_rows) >= WSR_LIMIT:
                    raise ValueError("Product warehouse response may be truncated")
            if result := warehouse_observation(product, current, product_rows,
                                               czce_workbook=czce_workbook, ine_report=ine_report):
                stocks.append(result)
        if on_progress:
            on_progress(stage, completed, len(sessions), "已处理日线与仓单回执", {"current_item": str(current)})
    return bar_parts, stocks


def range_checkpoint(client, folder, api, params, fields, left, right, resume):
    dates = dict(start_date=left.strftime("%Y%m%d"), end_date=right.strftime("%Y%m%d"))
    receipt = folder / f"{dates['start_date']}_{dates['end_date']}.json"
    if not resume or not receipt.is_file():
        dump(receipt, client.query(api, params | dates, fields))
    return load(receipt)


def window_slices(left, right, size):
    while left <= right:
        stop = min(right, left + timedelta(days=size - 1))
        yield left, stop
        left = stop + timedelta(days=1)


def active_contracts(contracts, start, end):
    return [(code, max(start, row["list_date"]), min(end, row["delist_date"]))
            for code, row in sorted(contracts.items()) if row["list_date"] <= end and row["delist_date"] >= start]


def range_backfill(client, checkpoint, contracts, start, end, resume, on_progress, audit, *,
                   czce_workbook=None, ine_report=None):
    plan = active_contracts(contracts, start, end)
    audit.update(planned_contract_ranges=len(plan), completed_contract_ranges=0, warehouse_root_slices=0,
                 warehouse_leaf_slices=0, warehouse_split_slices=0, saturated_terminal_slices=0)
    bars = defaultdict(list)
    observed = defaultdict(set)
    stage = "按区间同步期货行情"
    for index, (code, left, right) in enumerate(plan):
        if on_progress:
            on_progress(stage, index, len(plan), "读取存续期合约日线", {"current_item": code})
        exchange = contracts[code]["exchange"]
        dates = dict(start_date=left.strftime("%Y%m%d"), end_date=right.strftime("%Y%m%d"))
        receipt = checkpoint / "range_daily" / f"{code}_{dates['start_date']}_{dates['end_date']}.json"
        if not resume or not receipt.is_file():
            dump(receipt, client.query("fut_daily", {"ts_code": code, **dates}, BARS))
        rows = load(receipt)
        if len(rows) >= DAILY_LIMIT:
            audit["saturated_terminal_slices"] += 1
            raise RangeAdmissionError("daily_contract_slice_saturated")
        for raw in rows:
            current = None
            try:
                current = day(raw["trade_date"])
                if raw["ts_code"].upper() != code or not left <= current <= right or current.weekday() >= 5:
                    raise RangeAdmissionError("daily_contract_range_identity_mismatch")
                row, = daily_rows(normalize_untraded_quotes([raw], contracts), current, exchange, contracts)
            except (ValueError, TypeError, KeyError) as exc:
                sample = {}
                for field in BARS[2:]:
                    try:
                        value = optional_price(raw.get(field))
                        sample[field] = value if value is None or isfinite(value) else "nonfinite"
                    except (ValueError, TypeError):
                        sample[field] = "nonnumeric"
                audit.update(failed_contract_code=code, failed_trade_date=current.isoformat() if current else None,
                             failed_delist_date=contracts[code]["delist_date"].isoformat(), numeric_sample=sample)
                if isinstance(exc, RangeAdmissionError):
                    raise
                raise RangeAdmissionError("invalid_daily_contract_bar") from exc
            observed[current].add(row["underlying"])
            bars[exchange, current.year].append(row)
        audit["completed_contract_ranges"] += 1
    if on_progress:
        on_progress(stage, len(plan), len(plan), "合约区间日线已处理")
    if plan and not observed:
        raise RangeAdmissionError("no_daily_bars_in_active_range")
    receipt_days = defaultdict(set)
    for current, products in observed.items():
        active = {row["underlying"] for row in contracts.values() if row["list_date"] <= current <= row["delist_date"]}
        if active - products:
            raise RangeAdmissionError("incomplete_daily_product_coverage")
        for product in sorted(products):
            if not ALL_PRODUCT_SPECS[product].cash_settled:
                receipt_days[product].add(current)
    work = [(product, left, right) for product, days in sorted(receipt_days.items())
            for left, right in window_slices(min(days), max(days), WSR_WINDOW_DAYS)]
    audit["warehouse_root_slices"] = len(work)
    stocks = []
    stage = "按区间同步仓单"

    def collect(product, left, right, completed):
        if on_progress:
            on_progress(stage, completed, len(work), "读取仓单日期切片",
                        {"current_item": f"{product} {left}–{right}"})
        rows = range_checkpoint(client, checkpoint / "range_wsr" / product, "fut_wsr",
                                {"symbol": product}, WSR_DETAILS, left, right, resume)
        if len(rows) >= WSR_LIMIT:
            if left == right:
                audit["saturated_terminal_slices"] += 1
                raise RangeAdmissionError("warehouse_single_day_saturated")
            audit["warehouse_split_slices"] += 1
            split = left + (right - left) // 2
            collect(product, left, split, completed)
            collect(product, split + timedelta(days=1), right, completed)
            return
        audit["warehouse_leaf_slices"] += 1
        groups = defaultdict(list)
        for row in rows:
            current = day(row["trade_date"])
            if not left <= current <= right:
                raise RangeAdmissionError("warehouse_range_identity_mismatch")
            if current in receipt_days[product]:
                groups[current].append(row)
        for current, items in sorted(groups.items()):
            if result := warehouse_observation(product, current, items,
                                               czce_workbook=czce_workbook, ine_report=ine_report):
                stocks.append(result)

    for index, (product, left, right) in enumerate(work):
        collect(product, left, right, index)
    if on_progress:
        on_progress(stage, len(work), len(work), "仓单区间切片已处理")
    audit["observed_products"] = sorted(set().union(*observed.values()))
    audit["warehouse_products"] = sorted({row["underlying"] for row in stocks})
    audit["observed_sessions"] = len(observed)
    return bars, stocks
