import json

import duckdb
import pytest

from backend.app.config import ROOT
from backend.app.main import app
from backend.app.services import data_center_read as read


@pytest.fixture
def lake(tmp_path):
    root = tmp_path.resolve()
    path = root / "meta/catalog.duckdb"
    path.parent.mkdir()
    with duckdb.connect(str(path)) as db:
        db.execute("""CREATE TABLE sync_watermarks(dataset VARCHAR, last_date DATE, updated_at TIMESTAMPTZ, details_json JSON);
                      CREATE VIEW v_cn_futures_inventory_signals AS SELECT 'RB' underlying, CURRENT_DATE trade_date,
                      'RB2612.SHF' dominant_contract, 100 cont_close, 0 momentum_20d, 0 momentum_60d,
                      10 total_vol, '吨' unit, 0 destock_5d, 0 destock_20d;""")
    return root


@pytest.mark.parametrize(("message", "state"), [("read failed", "degraded"), ("database is locked", "busy")])
def test_open_failure_retains_only_prior_success_time(lake, monkeypatch, message, state):
    good = read.lake_snapshot(lake)
    assert good.status == "ready" and good.last_success_at and set(good.coverage.values()) == {"ok"}

    def broken(_):
        raise RuntimeError(message)

    monkeypatch.setattr(read.runner, "local_catalog", broken)
    failed = read.lake_snapshot(lake)
    assert failed.status == state and failed.diagnostic
    assert failed.last_success_at == good.last_success_at
    assert failed.coverage == {"catalog": "failed", "sync_watermarks": "not_read",
                               "v_cn_futures_inventory_signals": "not_read"}


@pytest.mark.parametrize(("statement", "failed", "succeeded"), [
    ("DROP VIEW v_cn_futures_inventory_signals", "v_cn_futures_inventory_signals", "sync_watermarks"),
    ("DROP TABLE sync_watermarks", "sync_watermarks", "v_cn_futures_inventory_signals"),
])
def test_partial_catalog_never_reports_ready(lake, statement, failed, succeeded):
    with duckdb.connect(str(lake / "meta/catalog.duckdb")) as db:
        db.execute(statement)
    result = read.lake_snapshot(lake)
    assert result.status == "degraded" and result.diagnostic
    assert result.last_success_at is None
    assert result.coverage[failed] == "failed" and result.coverage[succeeded] == "ok"
    if succeeded == "v_cn_futures_inventory_signals":
        assert [row["underlying"] for row in result.futures] == ["RB"]


def test_live_contract_and_signed_projection():
    for spec in (app.openapi(), app.state.catalog_overview_openapi()):
        overview = spec["components"]["schemas"]["DataCenterOverview"]
        assert {"busy", "degraded"}.issubset(overview["properties"]["lake_status"]["enum"])
        for field in ("lake_coverage", "lake_last_success_at", "lake_diagnostic"):
            assert field in overview["properties"] and field not in overview["required"]
    signed = json.loads((ROOT / "backend/openapi_phase25.json").read_text())["components"]["schemas"]["DataCenterOverview"]
    assert signed["properties"]["lake_status"]["enum"] == ["ready", "uninitialized", "deps_missing"]


def test_writer_connection_excludes_read_only_catalog_until_release(lake):
    path = lake / "meta/catalog.duckdb"
    with duckdb.connect(str(path)):
        locked = read.lake_snapshot(lake)
        assert locked.status == "busy" and locked.last_success_at is None
    assert read.lake_snapshot(lake).status == "ready"
