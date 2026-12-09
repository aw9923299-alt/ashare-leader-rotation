"""Additional OpenAPI types for the isolated paper account API."""

from datetime import date
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from typing_extensions import Annotated


PaperModelKey = Literal["THREE_PILLAR_V3", "THREE_PILLAR_60_40", "THREE_PILLAR_50_50",
                        "MACRO_GNB_SHARPE_INVVOL", "E4M", "DEF50", "V5", "C3"]
PaperStatus = Literal["active", "archived"]
PaperValuationStatus = Literal["cash", "priced", "stale", "unpriceable"]
PaperSlippage = Literal["l3_2bp", "stress_7bp"]
PaperAsset = Literal["stock", "etf"]
PaperSide = Literal["BUY", "SELL"]
PaperReason = Literal["initial_build", "model_signal", "auto_sync", "manual_override", "delist_settlement"]
PaperName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
PAPER_CODE = r"^[0-9]{6}\.(SH|SZ|BJ)$"


class PaperRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PaperResponse(BaseModel):
    market_http_requests: Literal[0] = 0


class PaperCreate(PaperRequest):
    name: PaperName
    model_key: PaperModelKey
    benchmark_key: Literal["CSI300_Index"] = "CSI300_Index"
    initial_cash_cents: int = Field(gt=0, le=100_000_000_000, strict=True)
    start_mode: Literal["latest", "backfill"] = "latest"
    start_day: date | None = None
    auto_rebalance: bool = False
    execute_immediately: bool = False
    slippage_mode: PaperSlippage = "l3_2bp"
    notes: str = Field("", max_length=2000)


class Phase26BootstrapDefaultRequest(PaperRequest):
    initial_cash_rmb: int = Field(450_000, gt=0, le=1_000_000_000, strict=True)
    start_mode: Literal["latest", "backfill"] = "backfill"
    start_day: date | None = None
    slippage_mode: PaperSlippage = "l3_2bp"
    auto_rebalance: bool = True


class Phase26BootstrapDefaultItem(BaseModel):
    model_key: PaperModelKey
    status: Literal["created", "existing", "skipped_unavailable"]
    portfolio_id: str | None
    reason: str | None


class Phase26BootstrapDefaultResponse(PaperResponse):
    created_count: int
    existing_count: int
    skipped_count: int
    start_day: date | None
    items: list[Phase26BootstrapDefaultItem]


class PaperPatch(PaperRequest):
    name: PaperName | None = None
    auto_rebalance: bool | None = None
    slippage_mode: PaperSlippage | None = None
    notes: str | None = Field(None, max_length=2000)
    status: PaperStatus | None = None


class PaperRebalanceRequest(PaperRequest):
    trade_day: date | None = None
    preview_token: str | None = Field(None, pattern=r"^[0-9a-f]{64}$")
    price_overrides: dict[str, Annotated[float, Field(gt=0, le=1_000_000, allow_inf_nan=False)]] = Field(
        default_factory=dict, max_length=300, json_schema_extra={"propertyNames": {"pattern": PAPER_CODE}})

    @field_validator("price_overrides")
    @classmethod
    def valid_codes(cls, overrides):
        if any(not re.fullmatch(PAPER_CODE, code) for code in overrides):
            raise ValueError("覆写价键须为带交易所后缀的证券代码")
        return overrides


class PaperTarget(BaseModel):
    code: str
    name: str
    asset_class: PaperAsset
    target_weight_pct: float


class PaperAnchor(BaseModel):
    first: str | None = None
    last: str | None = None
    sessions: int | None = None
    cagr_pct: float | None = None
    max_dd_pct: float | None = None
    calmar: float | None = None


class PaperModel(PaperResponse):
    key: PaperModelKey
    name: str
    category: str
    risk_label: str
    description: str
    recommended: bool
    in_default_comparison: bool
    available: bool
    unavailable_reason: str | None
    latest_signal_day: date | None
    next_open_day: date | None
    history_start_day: date | None
    history_end_day: date | None
    target_positions: list[PaperTarget]
    weak_bond_active: bool
    anchors: dict[str, PaperAnchor]


class PaperModels(PaperResponse):
    default_comparison_models: list[PaperModelKey]
    items: list[PaperModel]


class PaperPortfolio(PaperResponse):
    id: str
    name: str
    model_key: PaperModelKey
    benchmark_key: str
    initial_cash_cents: int
    cash_cents: int
    start_day: date
    last_synced_day: date | None
    auto_rebalance: bool
    auto_rebalance_since: date | None
    official_reference_capital_rmb: int
    official_reference_note: str | None
    slippage_mode: PaperSlippage
    status: PaperStatus
    is_default_suite: bool
    notes: str
    created_at: str
    updated_at: str
    nav_cents: int | None
    valuation_status: PaperValuationStatus | None = None
    valuation_reason: str | None = None
    total_return_pct: float | None
    max_drawdown_pct: float | None
    pending_rebalance: bool
    qdii_premium_notice: str | None
    weak_bond_active: bool


class PaperLeg(BaseModel):
    code: str
    name: str
    asset_class: PaperAsset
    side: PaperSide
    shares: int
    price_ticks: int
    reference_price_ticks: int
    gross_cents: int
    commission_cents: int
    stamp_cents: int
    transfer_fee_cents: int
    slippage_cents: int


class PaperBlocker(BaseModel):
    code: str
    side: PaperSide
    reason: Literal["missing_quote", "suspended", "limit_up", "limit_down", "below_lot",
                    "insufficient_cash", "liquidity_cap", "t1_locked", "not_constituent", "membership_unknown"]
    detail: str


class PaperConflictDetail(BaseModel):
    message: str
    blockers: list[PaperBlocker]


class PaperConflict(BaseModel):
    code: Literal["conflict"]
    message: str
    detail: PaperConflictDetail


class PaperPreview(PaperResponse):
    portfolio_id: str
    signal_day: date
    trade_day: date | None
    next_open_day: date | None
    preview_token: str | None
    waiting_reason: str | None
    weak_bond_active: bool
    diff_legs: list[PaperLeg]
    blockers: list[PaperBlocker]
    estimated_cash_after_cents: int
    estimated_idle_cash_pct: float
    total_fee_cents: int
    total_slippage_cents: int
    qdii_premium_notice: str | None


class PaperMutation(PaperResponse):
    portfolio: PaperPortfolio
    execution: PaperPreview | None = None


class PaperDeleted(PaperResponse):
    id: str


class PaperSync(PaperResponse):
    portfolios_synced: int
    fills_written: int
    nav_days_written: int
    skipped: dict[str, str]


class PaperFill(PaperLeg):
    id: str
    portfolio_id: str
    signal_day: date
    trade_day: date
    reason: PaperReason
    created_at: str


class PaperFills(PaperResponse):
    items: list[PaperFill]
    total: int
    offset: int
    limit: int
    has_more: bool


class PaperNav(BaseModel):
    day: date
    nav_cents: int | None
    cash_cents: int
    holdings_value_cents: int | None
    daily_return: float | None
    valuation_status: PaperValuationStatus | None = None
    valuation_reason: str | None = None
    benchmark_nav_norm: float | None
    official_model_nav_norm: float | None
    turnover_cents: int
    holding_count: int
    weak_bond_active: bool
    is_provisional: bool


class PaperPosition(BaseModel):
    code: str
    name: str
    asset_class: PaperAsset
    shares: int
    avg_cost_cents: int
    avg_cost_rmb: float
    updated_day: date
    last_price_rmb: float | None
    mark_day: date | None
    market_value_cents: int | None
    unrealized_pnl_cents: int | None
    weight_pct: float | None
    valuation_status: PaperValuationStatus | None = None
    valuation_reason: str | None = None
    in_model_target: bool
    industry: str


class PaperMetrics(BaseModel):
    valuation_status: PaperValuationStatus | None = None
    valuation_reason: str | None = None
    sessions: int
    short_sample: bool
    sample_note: str | None
    total_return_pct: float | None
    cagr_pct: float | None
    max_drawdown_pct: float | None
    max_drawdown_start_day: date | None
    max_drawdown_end_day: date | None
    calmar: float | None
    sharpe: float | None
    sortino: float | None
    annual_volatility_pct: float | None
    annual_oneway_turnover_pct: float | None
    fee_cents: int
    slippage_cents: int
    fee_initial_pct: float | None
    fee_average_nav_pct: float | None
    slippage_initial_pct: float | None
    slippage_average_nav_pct: float | None
    cumulative_excess_pct: float | None
    annual_excess_pct: float | None
    information_ratio: float | None
    daily_win_rate_pct: float | None
    monthly_win_rate_pct: float | None


class PaperFIFO(BaseModel):
    closed_trades: int
    trade_win_rate_pct: float | None
    profit_loss_ratio: float | None
    avg_holding_days: float | None


class PaperContribution(BaseModel):
    code: str
    name: str
    realized_pnl_cents: int
    unrealized_pnl_cents: int | None
    total_pnl_cents: int | None


class PaperMonth(BaseModel):
    month: str
    return_pct: float | None


class PaperTracking(BaseModel):
    first_day: date | None
    last_day: date | None
    sessions: int
    tracking_error_pct: float | None
    cumulative_gap_bp: float | None
    round_lot_idle_cash_bp: float | None
    extra_slippage_override_bp: float | None
    delay_missed_bp: float | None
    model_basis_residual_bp: float | None


class PaperAnalytics(PaperResponse):
    portfolio: PaperPortfolio
    positions: list[PaperPosition]
    curve: list[PaperNav]
    metrics: PaperMetrics
    fifo: PaperFIFO
    tracking: PaperTracking
    assets: dict[str, float | None]
    industries: dict[str, float | None]
    monthly: list[PaperMonth]
    top: list[PaperContribution]
    bottom: list[PaperContribution]


class PaperComparePoint(BaseModel):
    day: date
    nav_norm: float | None
    benchmark_nav_norm: float | None
    drawdown_pct: float | None
    valuation_status: PaperValuationStatus | None = None
    valuation_reason: str | None = None


class PaperCompareItem(BaseModel):
    portfolio: PaperPortfolio
    metrics: PaperMetrics
    curve: list[PaperComparePoint]
    official_gap_bp: float | None


class PaperCompare(PaperResponse):
    align: Literal["common", "inception"]
    common_start_day: date | None
    common_end_day: date | None
    items: list[PaperCompareItem]
