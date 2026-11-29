from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

from .schemas import Capital
from .workbench_schemas import Benchmark, Code, CorrelationPair


class WalletAlert(BaseModel):
    level: Literal["danger", "warning", "info"]
    code: str
    title: str
    detail: str


class WalletIndustryWeight(BaseModel):
    industry: str
    weight_pct: float
    market_value_rmb: float
    count: int
    codes: list[Code]


class WalletRiskSummary(BaseModel):
    total_nav_rmb: float | None
    equity_mv_rmb: float
    cash_rmb: float
    cash_pct: float | None
    unpriced_codes: list[Code]
    max_single_position_code: Code | None
    max_single_position_name: str | None
    max_single_position_weight_pct: float | None
    max_single_position_weight_of_equity_pct: float | None
    max_industry: str | None
    max_industry_weight_pct: float | None
    industry_breakdown: list[WalletIndustryWeight]
    hhi_index: float | None = Field(ge=0, le=10000)
    model_overlap_pct: float | None
    avg_ivol_60d_pct: float | None
    ivol_coverage_pct: float | None
    alerts: list[WalletAlert]


class WalletPositionDiagnosis(BaseModel):
    code: Code
    name: str
    asset: Literal["stock", "etf", "unknown"]
    industry: str
    shares: int
    avg_cost: float
    close: float | None
    price_as_of: date | None
    market_value_rmb: float | None
    weight_of_nav_pct: float | None
    weight_of_equity_pct: float | None
    unrealized_pnl_rmb: float | None
    unrealized_pnl_pct: float | None
    in_pit_pool: bool
    pe_ttm: float | None
    dv_ttm: float | None
    valuediv_rank: int | None
    valuediv_total: int | None
    in_valuediv_buffer: bool
    ivol_60d_pct: float | None
    ch4_rank: int | None
    ret_20d_pct: float | None
    ret_60d_pct: float | None
    ma20_bias_pct: float | None
    ma60_bias_pct: float | None
    ma200_bias_pct: float | None
    trend_label: Literal["多头排列", "均线震荡", "弱势空头", "数据不足"]
    model_status: Literal["IN_MODEL_HOLDING", "IN_MODEL_BUFFER", "IN_POOL_NOT_SELECTED", "OUTSIDE_POOL"]
    model_target_shares: float | None
    plain_comment: str


class WalletCorrelation(BaseModel):
    lookback: int
    common_days: int
    codes: list[Code]
    names: list[str]
    matrix: list[list[float | None]]
    high_pairs: list[CorrelationPair]


class WalletDiagnosis(BaseModel):
    has_snapshot: bool
    snapshot_day: date | None
    as_of: date | None
    benchmark_account: Benchmark
    benchmark_as_of: date | None
    capital_rmb: Capital
    risk_summary: WalletRiskSummary | None
    items: list[WalletPositionDiagnosis]
    correlation: WalletCorrelation
