"""Local Phase 21 catalog, atomic partitions and provider credential handling."""
from contextlib import contextmanager
from datetime import date
from pathlib import Path
import json
import os
from tempfile import NamedTemporaryFile

import pyarrow as pa
import pyarrow.parquet as pq

from research.lake.catalog import connect, literal, register_views


def day(value):
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def local_credentials(root, keys):
    """Only recognize explicitly requested key names. Exported values take priority."""
    result = {}
    for directory in (root.with_name("ashare-leader-rotation"), root):
        path = directory / ".env"
        if path.is_file():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                name, sep, value = line.strip().removeprefix("export ").partition("=")
                name, value = name.strip(), value.strip()
                if sep and name in keys:
                    if value[:1] in ('"', "'") and value[-1:] == value[:1]:
                        value = value[1:-1]
                    result[name] = value
    return {key: os.environ.get(key, result.get(key, "")) for key in keys}


def atomic_parquet(path, table):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
        temp = Path(stream.name)
    try:
        pq.write_table(table, temp, compression="zstd", row_group_size=100_000)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def require_unique(rows, keys):
    identities = [tuple(row[key] for key in keys) for row in rows]
    if any(None in key for key in identities) or len(set(identities)) != len(identities):
        raise ValueError(f"Null or duplicate primary key: {', '.join(keys)}")


def upsert(path, fields, keys, updates, *, order=None):
    updates = list(updates)
    require_unique(updates, keys)
    old = pq.ParquetFile(path).read().to_pylist() if path.is_file() else []
    require_unique(old, keys)
    merged = {tuple(row[k] for k in keys): row for row in old}
    merged.update((tuple(row[k] for k in keys), row) for row in updates)
    ordered = sorted(merged.values(), key=lambda row: tuple(row[k] for k in (order or keys)))
    atomic_parquet(path, pa.Table.from_pylist(ordered, schema=fields))


def parquet_view(conn, name, root, pattern, types):
    root = Path(root).resolve()
    if any(root.glob(pattern)):
        fields = ", ".join(f'CAST("{col}" AS {kind}) AS "{col}"' for col, kind in types)
        query = f"SELECT {fields} FROM read_parquet({literal((root / pattern).as_posix())}, hive_partitioning=false)"
    else:
        fields = ", ".join(f'NULL::{kind} AS "{col}"' for col, kind in types)
        query = f"SELECT {fields} WHERE false"
    conn.execute(f"CREATE OR REPLACE VIEW {name} AS {query}")


@contextmanager
def open_catalog(root):
    """Serialize catalog writers and reuse Phase 20 views, including Chinese equities."""
    path = root / "meta/catalog.duckdb"
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sync_watermarks (
                dataset VARCHAR PRIMARY KEY, last_date DATE, updated_at TIMESTAMPTZ, details_json JSON
            );
            CREATE TABLE IF NOT EXISTS dim_security (
                security_id VARCHAR, symbol VARCHAR, valid_from DATE, valid_to DATE, figi VARCHAR,
                PRIMARY KEY (security_id, valid_from)
            )
        """)
        yield conn


def watermark(conn, dataset, last_date, **details):
    conn.execute("""
        INSERT INTO sync_watermarks VALUES (?, ?, now(), ?)
        ON CONFLICT (dataset) DO UPDATE SET
          last_date=coalesce(greatest(sync_watermarks.last_date, excluded.last_date), excluded.last_date),
          updated_at=excluded.updated_at, details_json=excluded.details_json
    """, [dataset, last_date, json.dumps(details, allow_nan=False)])


def register_phase20(conn, root):
    register_views(conn, root)
