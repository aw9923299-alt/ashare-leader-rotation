"""Warehouse, FX and gold series from the independent local observer database."""

from datetime import date, datetime, timedelta, timezone
import json
import sqlite3
from zoneinfo import ZoneInfo

from ..db import read_snapshot
from ..phase19_schemas import HardDataCard, HardDataPoint, HardDataSnapshot
from .phase19_storage import observer_path, observer_writer

DATABASE = "hard_data.sqlite3"
FEEDS = {
    "CU_WSR": ("沪铜仓单", "铜加工与铜矿链"),
    "AL_WSR": ("沪铝仓单", "云铝股份 / 天山铝业"),
    "LH_WSR": ("生猪仓单", "牧原股份"),
    "USDCNH": ("离岸美元兑人民币", "外资与出口链风向"),
    "SGE_GOLD": ("上金所现货金", "黄金压舱柱"),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS hard_data_series (
    feed_key TEXT NOT NULL, trade_date TEXT NOT NULL, value REAL NOT NULL, unit TEXT NOT NULL,
    change_1d REAL, pct_1d REAL, meta_json TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (feed_key, trade_date)
);
CREATE TABLE IF NOT EXISTS hard_data_sync_log (
    updated_at TEXT PRIMARY KEY, as_of TEXT NOT NULL, status TEXT NOT NULL,
    rows_written INTEGER NOT NULL, market_http_requests INTEGER NOT NULL
);
"""


def percent(current, prior):
    return (current["value"] / prior["value"] - 1) * 100 if prior["unit"] == current["unit"] and prior["value"] else None


def write_series(settings, as_of, records, status, requests):
    now = datetime.now(timezone.utc).isoformat()
    with observer_writer(settings, DATABASE, SCHEMA) as db:
        db.executemany("""
            INSERT INTO hard_data_series(feed_key, trade_date, value, unit, meta_json, updated_at)
            VALUES(?, ?, ?, ?, ?, ?) ON CONFLICT(feed_key, trade_date) DO UPDATE SET
            value=excluded.value, unit=excluded.unit, meta_json=excluded.meta_json, updated_at=excluded.updated_at
        """, [(key, day, value, unit, json.dumps(meta, ensure_ascii=False, allow_nan=False), now)
               for key, day, value, unit, meta in records])
        for key in sorted({row[0] for row in records}):
            db.execute("""
                WITH changes AS (
                    SELECT trade_date, value, unit, lag(value) OVER prices AS prior_value,
                           lag(unit) OVER prices AS prior_unit
                    FROM hard_data_series WHERE feed_key=? WINDOW prices AS (ORDER BY trade_date)
                )
                UPDATE hard_data_series AS target
                SET change_1d = CASE WHEN changes.unit = changes.prior_unit THEN changes.value - changes.prior_value END,
                    pct_1d = CASE WHEN changes.unit = changes.prior_unit AND changes.prior_value != 0
                                  THEN 100 * (changes.value / changes.prior_value - 1) END
                FROM changes WHERE target.feed_key=? AND changes.trade_date=target.trade_date
            """, (key, key))
        db.execute("INSERT INTO hard_data_sync_log VALUES(?, ?, ?, ?, ?)",
                   (now, as_of.isoformat(), status, len(records), requests))


def snapshot(settings, today=None):
    today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    path = observer_path(settings, DATABASE)
    rows_by_feed = {}
    status = "unconfigured"
    if path.is_file():
        try:
            with read_snapshot(path) as db:
                for key in FEEDS:
                    rows_by_feed[key] = db.execute("""
                        SELECT trade_date, value, unit, change_1d, pct_1d FROM hard_data_series
                        WHERE feed_key=? AND trade_date<=? ORDER BY trade_date DESC LIMIT 21
                    """, (key, today.isoformat())).fetchall()
        except sqlite3.Error:
            rows_by_feed.clear()
            status = "stale"
    cards = []
    for key, (label, hint) in FEEDS.items():
        card = HardDataCard(feed_key=key, label=label, linked_holdings_hint=hint)
        rows = rows_by_feed.get(key)
        if rows:
            latest = rows[0]
            change = latest["change_1d"]
            trend = None
            if change:
                negative, positive = (("去库", "累库") if key.endswith("_WSR") else
                                      ("贬值", "升值") if key == "USDCNH" else ("走弱", "走强"))
                trend = positive if change > 0 else negative
            card = HardDataCard(feed_key=key, label=label, linked_holdings_hint=hint,
                                latest_date=latest["trade_date"], latest_value=latest["value"], unit=latest["unit"],
                                chg_1d_pct=latest["pct_1d"], chg_5d_pct=percent(latest, rows[5]) if len(rows) > 5 else None,
                                chg_20d_pct=percent(latest, rows[20]) if len(rows) > 20 else None, trend_tag=trend,
                                sparkline=[HardDataPoint(trade_date=row["trade_date"], value=row["value"])
                                           for row in reversed(rows[:20]) if row["unit"] == latest["unit"]])
        cards.append(card)
    if any(card.latest_date for card in cards):
        cutoff = today - timedelta(days=7)
        status = "ok" if all(card.latest_date and card.latest_date >= cutoff for card in cards) else "stale"
    return HardDataSnapshot(status=status, items=cards, market_http_requests=0)
