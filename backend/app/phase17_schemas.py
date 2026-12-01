"""Additive Pydantic v2 schemas for Phase 17 Personal Multi-Asset Quant Workbench."""
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .phase18a2_schemas import OverheatLockHint
from .phase19_schemas import ExtremesRadarHint

AssetScope = Literal["all", "cn_equity", "cn_future"]
AssetClass = Literal["cn_equity", "cn_etf", "cn_future"]
PositionDirection = Literal["LONG", "SHORT"]
FuturesExchange = Literal["SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"]
PlanSide = Literal["BUY", "SELL", "OPEN_LONG", "CLOSE_LONG", "OPEN_SHORT", "CLOSE_SHORT"]
PlanStatus = Literal["pending", "checked", "executed", "cancelled"]
PlanSource = Literal["model_signal", "what_if", "manual"]
RecommendationGroup = Literal["BUY_CORE", "HOLD_STRONG", "WATCHLIST", "EXIT_ALERT"]
FuturesAdapterMode = Literal["unconfigured", "manual_reference", "live_connected"]

UnifiedSymbol = Annotated[
    str,
    StringConstraints(
        pattern=r"^([0-9]{6}\.(SH|SZ)|[A-Za-z]{1,3}[0-9]{3,4}\.(SHFE|DCE|CZCE|CFFEX|INE|GFEX))$"
    ),
]


class FactorDimension(BaseModel):
    key: str
    label: str
    raw_display: str
    score: float | None = Field(default=None, ge=0, le=100)
    percentile: float | None = Field(default=None, ge=0, le=100)
    universe_median_score: float | None = Field(default=None, ge=0, le=100)
    portfolio_avg_score: float | None = Field(default=None, ge=0, le=100)
    status: Literal["pass", "neutral", "warn", "na"]
    note: str


class MarketSessionStatus(BaseModel):
    asset_class: Literal["cn_equity", "cn_future"]
    label: str
    state: Literal["open", "closed", "night_session", "unconfigured"]
    as_of_day: date | None = None
    provenance_summary: str


class PortfolioKpiSummary(BaseModel):
    total_equity_rmb: float | None
    stock_equity_rmb: float | None
    futures_equity_rmb: float
    stock_cash_rmb: float | None
    futures_available_rmb: float
    futures_margin_used_rmb: float
    futures_risk_ratio_pct: float | None = None
    stock_exposure_pct: float | None = None
    net_exposure_pct: float | None = None
    portfolio_quant_score: float | None = Field(default=None, ge=0, le=100)
    model_overlap_pct: float | None = None
    avg_ivol_60d_pct: float | None = None
    max_single_weight_pct: float | None = None
    max_single_name: str | None = None
    max_industry_weight_pct: float | None = None
    max_industry_name: str | None = None
    risk_level: Literal["healthy", "caution", "danger"]
    risk_headline: str


class WorkbenchPosition(BaseModel):
    symbol: UnifiedSymbol
    name: str
    asset_class: AssetClass
    direction: PositionDirection = "LONG"
    industry_or_sector: str
    exchange: FuturesExchange | None = None
    quantity: int = Field(gt=0)
    multiplier: float = Field(default=1.0, gt=0)
    avg_cost: float = Field(ge=0)
    cost_recorded: bool
    last_price: float | None = None
    price_as_of: date | None = None
    market_value_rmb: float | None = None
    margin_used_rmb: float | None = None
    leverage: float | None = None
    weight_of_total_pct: float | None = None
    unrealized_pnl_rmb: float | None = None
    unrealized_pnl_pct: float | None = None
    expiry_date: date | None = None
    rollover_days_left: int | None = None
    quant_score: float | None = Field(default=None, ge=0, le=100)
    factor_tags: list[str] = Field(default_factory=list, max_length=2)
    quote_source: Literal['signed_close', 'manual_reference', 'unconfigured'] = 'unconfigured'
    margin_rate_pct: float | None = None
    action_advice: Literal["HOLD", "TRIM", "REPLACE", "ADD", "WATCH", "ROLLOVER"]
    action_label: str
    model_status: Literal[
        "IN_MODEL_HOLDING",
        "IN_MODEL_BUFFER",
        "IN_POOL_NOT_SELECTED",
        "OUTSIDE_POOL",
        "FUTURES_TRACKED",
    ]


class WorkbenchPositionsResponse(BaseModel):
    as_of: date | None
    scope: AssetScope
    has_stock_snapshot: bool
    has_futures_snapshot: bool
    snapshot_day: date | None = None
    stock_snapshot_day: date | None = None
    futures_snapshot_day: date | None = None
    kpi: PortfolioKpiSummary
    items: list[WorkbenchPosition]


class PositionAlternative(BaseModel):
    symbol: UnifiedSymbol
    name: str
    industry_or_sector: str
    quant_score: float = Field(ge=0, le=100)
    score_delta: float | None = None
    key_reason: str
    dimensions: list[FactorDimension]


class PositionAnalysisDetail(BaseModel):
    as_of: date | None
    position: WorkbenchPosition
    verdict_headline: str
    verdict_level: Literal["positive", "warning", "danger", "neutral"]
    dimensions: list[FactorDimension]
    invalidation_rules: list[str]
    alternatives: list[PositionAlternative]
    overheat_lock_hint: OverheatLockHint | None = None
    extremes_radar: ExtremesRadarHint | None = None


class WhatIfRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: UnifiedSymbol
    direction: PositionDirection = "LONG"
    target_weight_pct: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    target_quantity: int | None = Field(default=None, ge=0, le=100_000_000, strict=True)

    @model_validator(mode="after")
    def require_one_target(self):
        if (self.target_weight_pct is None) == (self.target_quantity is None):
            raise ValueError("Specify exactly one of target_weight_pct or target_quantity")
        return self


class WhatIfResult(BaseModel):
    symbol: UnifiedSymbol
    direction: PositionDirection
    current_quantity: int
    suggested_quantity: int
    delta_quantity: int
    estimated_cash_release_rmb: float
    before_position_weight_pct: float | None = None
    after_position_weight_pct: float | None = None
    before_position_industry_weight_pct: float | None = None
    after_position_industry_weight_pct: float | None = None
    before_max_single_weight_pct: float | None = None
    after_max_single_weight_pct: float | None = None
    before_max_industry_weight_pct: float | None = None
    after_max_industry_weight_pct: float | None = None
    before_avg_ivol_pct: float | None = None
    after_avg_ivol_pct: float | None = None
    suggested_plan_side: PlanSide | None = None
    suggested_plan_quantity: int = 0


class RecommendationSizing(BaseModel):
    based_on_equity_rmb: float | None
    using_real_wallet: bool
    target_weight_pct: float
    suggested_quantity: int = Field(ge=0)
    estimated_amount_rmb: float = Field(ge=0)
    cash_sufficient: bool
    post_trade_industry_weight_pct: float | None = None
    concentration_warning: str | None = None


class ModelRecommendation(BaseModel):
    symbol: UnifiedSymbol
    name: str
    asset_class: AssetClass
    direction: PositionDirection = "LONG"
    industry_or_sector: str
    group: RecommendationGroup
    quant_score: float = Field(ge=0, le=100)
    rank: int | None = None
    rank_total: int | None = None
    in_buffer: bool = False
    already_held: bool = False
    last_price: float | None = None
    change_pct: float | None = None
    reasons: list[str]
    dimensions: list[FactorDimension]
    sizing: RecommendationSizing
    invalidation_rules: list[str]
    risk_notes: list[str]
    next_event_hint: str | None = None
    strategy_tags: list[str] = Field(default_factory=list)
    extremes_radar: ExtremesRadarHint | None = None


class RecommendationsResponse(BaseModel):
    as_of: date | None
    scope: AssetScope
    benchmark_account: Literal["E4M", "DEF50"] = "E4M"
    using_real_wallet: bool
    reference_equity_rmb: float | None
    items: list[ModelRecommendation]


class WorkbenchAlert(BaseModel):
    level: Literal["danger", "warning", "info"]
    code: str
    title: str
    detail: str
    action_route: str | None = None


class MarketRegimeSummary(BaseModel):
    m200_state: Literal["strong", "weak"] | None = None
    m200_deviation_pct: float | None = None
    etf_attack_cap_pct: float | None = None
    summary_text: str


class WorkbenchEquityPoint(BaseModel):
    day: date
    personal_equity_rmb: float | None
    shadow_equity_rmb: float | None


class WorkbenchOverview(BaseModel):
    as_of: date | None
    scope: AssetScope
    sessions: list[MarketSessionStatus]
    kpi: PortfolioKpiSummary
    pending_plans_count: int
    next_signal_dates: dict[str, date | None]
    market_regime: MarketRegimeSummary
    top_alerts: list[WorkbenchAlert]
    futures_adapter_mode: FuturesAdapterMode
    equity_history: list[WorkbenchEquityPoint]


class TradePlanItem(BaseModel):
    id: UUID
    created_at: datetime
    updated_at: datetime
    target_day: date | None = None
    asset_class: AssetClass
    symbol: UnifiedSymbol
    name: str
    side: PlanSide
    quantity: int = Field(gt=0)
    reference_price: float = Field(gt=0)
    estimated_cash_rmb: float
    source: PlanSource
    rationale: str
    status: PlanStatus
    executed_price: float | None = None
    executed_quantity: int | None = None
    executed_at: datetime | None = None


class TradePlanCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_day: date | None = None
    asset_class: AssetClass
    symbol: UnifiedSymbol
    name: str = Field(min_length=1, max_length=64)
    side: PlanSide
    quantity: int = Field(gt=0, le=100_000_000, strict=True)
    reference_price: float = Field(gt=0, le=10_000_000, allow_inf_nan=False)
    source: PlanSource = "manual"
    rationale: str = Field(default="", max_length=300)


class TradePlanUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["pending", "checked", "cancelled"] | None = None
    quantity: int | None = Field(default=None, gt=0, le=100_000_000, strict=True)
    reference_price: float | None = Field(default=None, gt=0, le=10_000_000, allow_inf_nan=False)
    rationale: str | None = Field(default=None, max_length=300)


class TradePlanExecute(BaseModel):
    model_config = ConfigDict(extra="forbid")
    executed_price: float = Field(gt=0, le=10_000_000, allow_inf_nan=False)
    executed_quantity: int | None = Field(default=None, gt=0, le=100_000_000, strict=True)
    sync_to_wallet: Literal[True] = True


class PatchPositionCostInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    avg_cost: float = Field(ge=0, le=10_000_000, allow_inf_nan=False)
    direction: PositionDirection = "LONG"


class FuturesPositionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: UnifiedSymbol
    name: str = Field(min_length=1, max_length=64)
    exchange: FuturesExchange
    direction: PositionDirection
    lots: int = Field(gt=0, le=100_000, strict=True)
    multiplier: float = Field(gt=0, le=100_000, allow_inf_nan=False)
    margin_rate_pct: float = Field(gt=0, le=100, allow_inf_nan=False)
    avg_cost: float = Field(ge=0, le=10_000_000, allow_inf_nan=False)
    reference_price: float | None = Field(default=None, gt=0, le=10_000_000, allow_inf_nan=False)
    expiry_date: date | None = None

    @model_validator(mode="after")
    def match_exchange(self):
        if self.symbol.rsplit(".", 1)[1] != self.exchange:
            raise ValueError("Contract exchange must match symbol suffix")
        return self


class FuturesSnapshotInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: date
    equity_rmb: float = Field(ge=0, le=10_000_000_000, allow_inf_nan=False)
    available_rmb: float = Field(ge=0, le=10_000_000_000, allow_inf_nan=False)
    positions: list[FuturesPositionInput] = Field(max_length=200)

    @model_validator(mode="after")
    def unique_contract_directions(self):
        keys = {(p.symbol.upper(), p.direction) for p in self.positions}
        if len(keys) != len(self.positions):
            raise ValueError("Duplicate (symbol, direction) in futures positions")
        return self
