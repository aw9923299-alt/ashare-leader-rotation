"""Strict Arrow types and Hive path contracts for the three markets."""
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
import os
from zoneinfo import ZoneInfo

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

D, S, F, B, T = pa.date32(), pa.string(), pa.float64(), pa.bool_(), pa.timestamp("us")


def schema(*groups):
    return pa.schema([(name, dtype) for dtype, names in groups for name in names.split()])


OHLC = "open high low close"
STOCK_FIELDS = OHLC + " pre_close vol amount adj_factor up_limit down_limit pe_ttm pb dv_ttm turnover_rate circ_mv"
CN_BARS = schema((D, "trade_date"), (S, "ts_code"), (F, STOCK_FIELDS), (B, "is_open"))
CN_ETF = schema((D, "trade_date"), (S, "ts_code"), (F, OHLC + " pre_close vol amount adj_factor official_adj_factor"),
                (B, "is_open"))
INSTRUMENTS = schema((S, "ts_code name industry"), (D, "list_date delist_date"), (B, "is_star"))
CMEM = schema((D, "trade_date"), (S, "ts_code pool"), (B, "in_pool"))
CACTIONS = schema((S, "ts_code asset action_type"), (D, "ann_date ex_date pay_date"), (F, "div_cash ratio"))
FUT_BARS = schema((D, "trade_date"), (S, "contract_code underlying exchange"),
                  (F, OHLC + " settle pre_settle vol oi amount multiplier margin_rate"))
ROLL = schema((D, "trade_date"), (S, "underlying dominant_contract next_contract"), (F, "roll_ratio roll_spread"))
RECEIPTS = schema((D, "trade_date"), (S, "underlying exchange"), (F, "total_vol"), (S, "unit warehouses"))
ROLL_PHASE21 = ROLL.append(pa.field("is_roll_day", B)).append(pa.field("oi_as_of", D))
RECEIPTS_PHASE21 = RECEIPTS.append(pa.field("daily_change", F)).append(pa.field("destock_20d", F))
US_BARS = schema((T, "ts_utc"), (D, "trade_date_ny"), (S, "symbol"), (F, OHLC + " volume vwap"))
US_ACTIONS = schema((S, "symbol"), (D, "ex_date"), (S, "action_type"), (F, "split_from split_to cash_amount"))


@dataclass(frozen=True)
class Dataset:
    pattern: str
    columns: pa.Schema
    key: tuple
    partitions: tuple = ()

    def place(self, root, **parts):
        if set(parts) != set(self.partitions):
            raise ValueError(f"Partition fields must be {self.partitions}")
        for field, value in parts.items():
            if field == "year":
                valid = len(str(value)) == 4 and str(value).isascii() and str(value).isdigit()
            else:
                valid = str(value).isascii() and str(value).replace(".", "").replace("-", "").replace("_", "").isalnum()
            if not valid or field == "pool" and value not in {"PIT300", "PIT500", "PIT800"}:
                raise ValueError(f"Invalid partition {field}={value}")
        return Path(root) / self.pattern.format(**parts)


DATASETS = {
    "cn_equity_daily_bars": Dataset("cn_equity/daily_bars/year={year}/part.parquet", CN_BARS, ("trade_date", "ts_code"), ("year",)),
    "cn_equity_pit300_bars": Dataset("cn_equity/daily_bars_pit300/year={year}/part.parquet", CN_BARS, ("trade_date", "ts_code"), ("year",)),
    "cn_equity_instruments": Dataset("cn_equity/instruments.parquet", INSTRUMENTS, ("ts_code",)),
    "cn_equity_index_members": Dataset("cn_equity/index_members/pool={pool}/members.parquet", CMEM, ("trade_date", "ts_code", "pool"), ("pool",)),
    "cn_equity_etf_daily_bars": Dataset("cn_equity/etf_daily_bars/part.parquet", CN_ETF, ("trade_date", "ts_code")),
    "cn_equity_corp_actions": Dataset("cn_equity/corp_actions.parquet", CACTIONS, ()),
    "cn_futures_daily_bars": Dataset("cn_futures/daily_bars/exchange={exchange}/year={year}/part.parquet", FUT_BARS, ("trade_date", "contract_code"), ("exchange", "year")),
    "cn_futures_dominant_map": Dataset("cn_futures/dominant_map/part.parquet", ROLL, ("trade_date", "underlying")),
    "cn_futures_warehouse_receipts": Dataset("cn_futures/warehouse_receipts/part.parquet", RECEIPTS, ("trade_date", "underlying", "exchange")),
    "us_equity_daily_bars": Dataset("us_equity/daily_bars/year={year}/part.parquet", US_BARS, ("trade_date_ny", "symbol"), ("year",)),
    "us_equity_min_bars": Dataset("us_equity/min_bars/symbol={symbol}/year={year}/part.parquet", US_BARS, ("ts_utc", "symbol"), ("symbol", "year")),
    "us_equity_corp_actions": Dataset("us_equity/corp_actions/part.parquet", US_ACTIONS, ("symbol", "ex_date", "action_type")),
}


def lake_root(repo):
    return Path(os.environ.get("ASHARE_LAKE_DIR", Path(repo) / "data/lake")).resolve()


def write_partition(root, name, table, **parts):
    spec = DATASETS[name]
    path = spec.place(root, **parts)
    if table.schema != spec.columns:
        raise ValueError(f"{name} schema differs from contract: {table.schema}")
    for col in spec.key:
        if table[col].null_count:
            raise ValueError(f"{name} key {col} cannot be null")
    if spec.key and table.select(spec.key).group_by(list(spec.key)).aggregate([([], "count_all")]).num_rows != len(table):
        raise ValueError(f"{name} has duplicate keys")
    for part, value in parts.items():
        if part == "year":
            dates = "trade_date_ny" if "trade_date_ny" in table.column_names else "trade_date"
            matches = pc.equal(pc.year(table[dates]), int(value))
        else:
            matches = pc.equal(table[part], value)
        if pc.any(pc.invert(pc.fill_null(matches, False))).as_py():
            raise ValueError(f"{name} row outside {part}={value}")
    if name.startswith(("cn_futures", "us_equity")):
        validate_market(name, table)
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path, compression="zstd", row_group_size=100_000)


def validate_market(name, table):
    def require(mask, field, *, optional=False):
        if pc.any(pc.invert(pc.fill_null(mask, optional))).as_py():
            raise ValueError(f"{name} invalid {field}")

    def positive(field, *, optional=False):
        require(pc.and_(pc.is_finite(table[field]), pc.greater(table[field], 0)), field, optional=optional)

    def nonnegative(field):
        require(pc.and_(pc.is_finite(table[field]), pc.greater_equal(table[field], 0)), field)

    if name.endswith(("daily_bars", "min_bars")):
        nullable_ohlc = name == "cn_futures_daily_bars"
        if nullable_ohlc:
            unpriced = pc.and_(pc.is_null(table["open"]), pc.and_(pc.is_null(table["high"]), pc.is_null(table["low"])))
            with_settlement = pc.and_(unpriced, pc.and_(pc.greater(table["close"], 0), pc.greater(table["settle"], 0)))
            # Contract dates are checked by the futures adapter with its contract metadata.
            expiry_only = pc.fill_null(pc.and_(pc.and_(unpriced, pc.is_null(table["close"])),
                pc.and_(pc.equal(table["oi"], 0),
                        pc.and_(pc.greater(table["settle"], 0), pc.greater(table["pre_settle"], 0)))), False)
        for field in OHLC.split():
            if nullable_ohlc:
                column = table[field]
                valid = pc.fill_null(pc.and_(pc.is_finite(column), pc.greater(column, 0)), False)
                missing_untraded = pc.and_(pc.is_null(column), pc.equal(table["vol"], 0))
                acceptable_missing = pc.or_(missing_untraded, expiry_only)
                if field != "close":
                    acceptable_missing = pc.or_(acceptable_missing, pc.fill_null(with_settlement, False))
                require(pc.or_(valid, acceptable_missing), field)
            else:
                positive(field)
        for field in ("open", "close", "low"):
            require(pc.greater_equal(table["high"], table[field]), "high", optional=nullable_ohlc)
        for field in ("open", "close"):
            require(pc.less_equal(table["low"], table[field]), "low", optional=nullable_ohlc)
    if name == "cn_futures_daily_bars":
        for field in ("settle", "pre_settle", "multiplier"):
            positive(field)
        positive("margin_rate", optional=True)
        require(pc.less_equal(table["margin_rate"], 1), "margin_rate", optional=True)
        for field in ("vol", "oi", "amount"):
            nonnegative(field)
        for field in ("underlying", "exchange"):
            require(pc.not_equal(table[field], ""), field)
    if name == "cn_futures_dominant_map":
        require(pc.not_equal(table["dominant_contract"], ""), "dominant_contract")
        positive("roll_ratio", optional=True)
        require(pc.is_finite(table["roll_spread"]), "roll_spread", optional=True)
    if name == "cn_futures_warehouse_receipts":
        nonnegative("total_vol")
        require(pc.not_equal(table["unit"], ""), "unit")
    if name in {"us_equity_daily_bars", "us_equity_min_bars"}:
        nonnegative("volume")
        positive("vwap", optional=True)
        ny = ZoneInfo("America/New_York")
        local_dates = pa.array([ts.replace(tzinfo=timezone.utc).astimezone(ny).date() if ts else None
                                for ts in table["ts_utc"].to_pylist()], type=D)
        require(pc.equal(local_dates, table["trade_date_ny"]), "New York trade date")
    if name == "us_equity_corp_actions":
        split = pc.equal(table["action_type"], "split")
        dividend = pc.equal(table["action_type"], "dividend")
        require(pc.or_(split, dividend), "action_type")
        require(pc.if_else(split, pc.and_(pc.greater(table["split_from"], 0),
                                         pc.greater(table["split_to"], 0)), True), "split ratio")
        require(pc.if_else(split, pc.and_(pc.is_finite(table["split_from"]),
                                         pc.is_finite(table["split_to"])), True), "finite split ratio")
        require(pc.if_else(dividend, pc.and_(pc.is_finite(table["cash_amount"]),
                                            pc.greater(table["cash_amount"], 0)), True), "cash_amount")
