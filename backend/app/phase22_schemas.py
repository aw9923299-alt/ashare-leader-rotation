"""Read models for the full-pool Phase 22 radar."""

from datetime import date
from typing import Literal

from pydantic import BaseModel

from .phase19_schemas import ExtremesRadarHint


class SectorBreadthItem(BaseModel):
    industry: str
    sector_n: int
    oversold_count: int
    oversold_pct: float
    overheat_count: int
    overheat_pct: float
    sector_ret_1d_pct: float
    rising_pct: float
    reversal_triggered: bool


class ExtremesScanItem(BaseModel):
    symbol: str
    name: str
    industry: str
    close: float
    change_pct: float | None
    pe_ttm: float | None
    dv_ttm: float | None
    valuediv_rank: int | None
    held_in_wallet: bool
    in_e4m_core: bool
    extremes_radar: ExtremesRadarHint


class ExtremesScanSummary(BaseModel):
    b4_double_click_count: int
    b2_b3_resonance_count: int
    high_risk_knife_count: int
    t1_t2_trim_count: int
    t3_trend_lock_count: int


class ExtremesBottomBuckets(BaseModel):
    double_click: list[ExtremesScanItem]
    resonance_watch: list[ExtremesScanItem]
    high_risk_isolated: list[ExtremesScanItem]


class ExtremesTopBuckets(BaseModel):
    trim_alerts: list[ExtremesScanItem]
    trend_locks: list[ExtremesScanItem]


class PoolExtremesScanResponse(BaseModel):
    as_of: date | None = None
    pool: Literal["PIT300_ex688"] = "PIT300_ex688"
    scanned_count: int
    market_http_requests: Literal[0] = 0
    summary: ExtremesScanSummary
    sector_breadth: list[SectorBreadthItem]
    bottom_buckets: ExtremesBottomBuckets
    top_buckets: ExtremesTopBuckets
