"""DuckDB views, causal US adjustments and a fail-closed SQLite bridge."""
from pathlib import Path

import duckdb

from research.lake.schemas import DATASETS, RECEIPTS_PHASE21, ROLL_PHASE21

DB_NAME = "research_lake.duckdb"
SQLITE_NAMES = ("shadow_v7a", "wallet_user", "observer_v15")
OFFLINE_CONFIG = {"autoinstall_known_extensions": False, "autoload_known_extensions": False,
                  "threads": 2, "memory_limit": "1280MiB", "preserve_insertion_order": False}
DUCK_TYPES = {"date32[day]": "DATE", "string": "VARCHAR", "double": "DOUBLE", "bool": "BOOLEAN",
              "timestamp[us]": "TIMESTAMP"}


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def connect(path=":memory:", *, read_only=False):
    return duckdb.connect(str(path), read_only=read_only, config=OFFLINE_CONFIG)


def attach_production_sqlite_ro(conn, shadow_dir):
    """Load only an already-installed sqlite extension, then mount SQLite databases read-only."""
    directory = Path(shadow_dir)
    relative = {
        "shadow_v7a": (),
        "wallet_user": ("wallet",),
        "observer_v15": ("observer_v15",),
    }
    files = {}
    for name, subdir in relative.items():
        filename = f"{name}.sqlite3"
        candidates = (directory / filename, directory.joinpath(*subdir, filename))
        files[name] = next((p.resolve() for p in candidates if p.is_file()), None)
    missing = [name for name, path in files.items() if path is None]
    if missing:
        raise FileNotFoundError(f"Missing production SQLite files: {', '.join(missing)}")
    conn.execute("SET autoinstall_known_extensions=false")
    conn.execute("SET autoload_known_extensions=false")
    conn.execute("LOAD sqlite")
    attached = []
    try:
        for name, path in files.items():
            conn.execute(f"ATTACH {literal(path.as_posix())} AS {name} (TYPE SQLITE, READ_ONLY)")
            attached.append(name)
    except duckdb.Error:
        for name in reversed(attached):
            conn.execute(f"DETACH {name}")
        raise
    return tuple(attached)


def register_views(conn, root):
    """Create typed views for all contracts, including typed empty optional datasets."""
    from pyarrow.parquet import read_schema

    root = Path(root).resolve()
    for name, spec in DATASETS.items():
        glob = spec.pattern.format(**dict.fromkeys(spec.partitions, "*"))
        paths = sorted(root.glob(glob))
        compatible = {
            "cn_futures_dominant_map": ROLL_PHASE21,
            "cn_futures_warehouse_receipts": RECEIPTS_PHASE21,
        }.get(name, spec.columns)
        if any(read_schema(path) not in (spec.columns, compatible) for path in paths):
            raise ValueError(f"{name} Parquet does not match its schema")
        if paths:
            fields = ", ".join(f'"{field.name}"' for field in spec.columns)
            src = f"SELECT {fields} FROM read_parquet({literal((root / glob).as_posix())}, hive_partitioning=false)"
        else:
            empty = ", ".join(f'CAST(NULL AS {DUCK_TYPES[str(f.type)]}) AS "{f.name}"' for f in spec.columns)
            src = f"SELECT {empty} WHERE false"
        conn.execute(f"CREATE OR REPLACE VIEW v_{name} AS {src}")

    conn.execute("""
        CREATE OR REPLACE MACRO pit_price(price, historical_factor, asof_factor)
            AS price * historical_factor / NULLIF(asof_factor, 0);
        CREATE OR REPLACE VIEW v_cn_futures_dominant_execution AS
            SELECT m.*, b.exchange, b.open, b.high, b.low, b.close, b.settle, b.pre_settle,
                   b.vol, b.oi, b.amount, b.multiplier, b.margin_rate
            FROM v_cn_futures_dominant_map m
            LEFT JOIN v_cn_futures_daily_bars b
              ON b.trade_date=m.trade_date AND b.contract_code=m.dominant_contract AND b.underlying=m.underlying;
        CREATE OR REPLACE MACRO us_pit_factors(cutoff) AS TABLE
            WITH actions AS (
                SELECT symbol, ex_date,
                       product(split_from / split_to) FILTER (WHERE action_type='split') AS split,
                       sum(cash_amount) FILTER (WHERE action_type='dividend') AS cash
                FROM v_us_equity_corp_actions WHERE ex_date <= cutoff GROUP BY symbol, ex_date
            )
            SELECT a.symbol, a.ex_date, coalesce(a.split, 1) AS split_factor,
                   CASE WHEN a.cash IS NULL THEN 1
                        WHEN p.close * coalesce(a.split, 1) > a.cash
                        THEN 1 - a.cash / (p.close * coalesce(a.split, 1))
                        ELSE error('Missing or invalid prior US daily close for dividend') END AS dividend_factor
            FROM actions a
            ASOF LEFT JOIN v_us_equity_daily_bars p ON a.symbol=p.symbol AND a.ex_date>p.trade_date_ny;
    """)
    for resolution in ("daily", "min"):
        conn.execute(f"""
            CREATE OR REPLACE MACRO us_equity_pit_{resolution}(cutoff) AS TABLE
                WITH applied AS (
                    SELECT b.*, cutoff AS as_of_date,
                           coalesce(f.split_factor, 1) AS split_factor,
                           coalesce(f.dividend_factor, 1) AS dividend_factor
                    FROM v_us_equity_{resolution}_bars b
                    LEFT JOIN LATERAL (
                        SELECT product(split_factor) AS split_factor, product(dividend_factor) AS dividend_factor
                        FROM us_pit_factors(cutoff) a
                        WHERE a.symbol=b.symbol AND a.ex_date>b.trade_date_ny
                    ) f ON true
                    WHERE b.trade_date_ny<=cutoff
                )
                SELECT *, open*split_factor*dividend_factor AS adj_open,
                          high*split_factor*dividend_factor AS adj_high,
                          low*split_factor*dividend_factor AS adj_low,
                          close*split_factor*dividend_factor AS adj_close,
                          vwap*split_factor*dividend_factor AS adj_vwap,
                          volume/split_factor AS adj_volume
                FROM applied;
        """)
    conn.execute("""
        CREATE OR REPLACE VIEW v_us_equity_pit_bars AS
            SELECT *, 'daily' AS resolution FROM us_equity_pit_daily(getvariable('as_of_date')::DATE)
            UNION ALL
            SELECT *, 'minute' AS resolution FROM us_equity_pit_min(getvariable('as_of_date')::DATE);
    """)
