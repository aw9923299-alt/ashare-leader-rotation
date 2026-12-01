"""Additive read models for the Phase 19 workbench."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

ExtremesZone = Literal["overheated", "warming", "normal", "cooling", "oversold", "oversold_strict", "unavailable"]
ExtremesSide = Literal["top", "bottom", "neutral", "unavailable"]


class ExtremesRadarHint(BaseModel):
    zone: ExtremesZone
    side: ExtremesSide
    label: str
    as_of: date | None = None
    bias_20d_pct: float | None = None
    rsi_14: float | None = Field(default=None, ge=0, le=100)
    ret_10d_pct: float | None = None
    ma10_trailing_price: float | None = Field(default=None, gt=0)
    top_bias_threshold_pct: float = 8.0
    top_rsi_threshold: float = 70.0
    bottom_bias_threshold_pct: float = -6.0
    bottom_rsi_threshold: float = 35.0
    strict_bottom_bias_pct: float = -8.0
    strict_bottom_rsi: float = 32.0
    headline: str
    boundary_note: str
    top_regime: Literal["t1_climax", "t1a_sector_climax", "t1b_weak_close", "t2_range_top",
                        "t3_lowvol_trend_lock", "none"] | None = None
    top_regime_label: str | None = None
    action_stance: Literal["trim_profit", "hold_trailing_ma10", "watch_bottom",
                           "double_click_buy_zone", "neutral"] | None = None
    vol_ratio_20d: float | None = None
    ret_60d_pct: float | None = None
    sector_name: str | None = None
    sector_size: int | None = None
    sector_overheat_pct: float | None = None
    sector_oversold_pct: float | None = None
    bottom_tier: Literal["b4_double_click", "b3_sector_reversal", "b2_sector_cluster",
                         "b1_fund_safe", "b0_raw_oversold", "none"] | None = None


class HardDataPoint(BaseModel):
    trade_date: date
    value: float


class HardDataCard(BaseModel):
    feed_key: Literal["CU_WSR", "AL_WSR", "LH_WSR", "USDCNH", "SGE_GOLD"]
    label: str
    latest_date: date | None = None
    latest_value: float | None = None
    unit: str | None = None
    chg_1d_pct: float | None = None
    chg_5d_pct: float | None = None
    chg_20d_pct: float | None = None
    trend_tag: Literal["去库", "累库", "升值", "贬值", "走强", "走弱"] | None = None
    linked_holdings_hint: str
    sparkline: list[HardDataPoint] = Field(default_factory=list)


class HardDataSnapshot(BaseModel):
    status: Literal["ok", "stale", "unconfigured"]
    items: list[HardDataCard]
    market_http_requests: Literal[0] = 0


class Csi800Holding(BaseModel):
    symbol: str
    shares: int
    selected_on: date
    composite_score: float | None = None
    value_div: float | None = None
    ivol: float | None = None
    low_turn: float | None = None
    mf_big_net_20d: float | None = None
    virtual_pnl_pct: float | None = None


class Csi800Rebalance(BaseModel):
    signal_date: date
    trade_date: date
    targets: list[str]
    buys: list[str]
    sells: list[str]


class Csi800NavPoint(BaseModel):
    trade_date: date
    nav: float
    e4m_nav: float | None = None
    csi500_etf_nav: float | None = None


class Csi800ObserverSnapshot(BaseModel):
    status: Literal["awaiting_first_snapshot", "awaiting_evidence", "ok", "stale"]
    mode: Literal["zero_capital_forward_observer"] = "zero_capital_forward_observer"
    real_capital_rmb: Literal[0.0] = 0.0
    verdict_tag: Literal["POST_HOC_SHADOW_CANDIDATE"] = "POST_HOC_SHADOW_CANDIDATE"
    as_of: date | None = None
    last_rebalance_date: date | None = None
    nav: float | None = None
    cum_return_pct: float | None = None
    max_dd_pct: float | None = None
    e4m_cum_return_pct: float | None = None
    csi500_etf_cum_return_pct: float | None = None
    holdings: list[Csi800Holding] = Field(default_factory=list)
    recent_rebalances: list[Csi800Rebalance] = Field(default_factory=list)
    nav_series: list[Csi800NavPoint] = Field(default_factory=list)
    market_http_requests: Literal[0] = 0
