from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

from .phase15_schemas import MacroAccuracy, ThreePillar


class BriefBullet(BaseModel):
    tag: Literal["信号节奏", "主力持仓", "大盘强弱", "闲置现金"]
    tone: Literal["neutral", "warning"]
    text: str


class IndustryConcentration(BaseModel):
    industry: str
    count: int
    codes: list[str]


class E4MSummary(BaseModel):
    nav_cents: int
    return_pct: float
    drawdown_pct: float
    cash_cents: int
    cash_pct: float
    holdings_count: int
    concentrated_industries: list[IndustryConcentration]


class DailyBrief(BaseModel):
    as_of_session: date | None
    today_cn: date
    action_level: Literal["ACTION_REQUIRED", "SIGNAL_TONIGHT", "HOLD_STEADY", "DATA_PENDING"]
    headline: str
    bullets: list[BriefBullet] = Field(min_length=4, max_length=4)
    e4m_summary: E4MSummary | None
    pending_orders_count: int
    observer_tip: str


ObserverRoute = Literal["E4M_INDCAP1", "X3_XASSET", "BLEND_60_40"]
RouteStatus = Literal["observing", "pending_sidecar_sync", "awaiting_local_replay"]


class ObserverHolding(BaseModel):
    code: str
    name: str
    asset: Literal["stock", "etf"]
    industry: str | None
    shares: float
    market_value_cents: int


class ObserverTarget(BaseModel):
    code: str
    name: str
    weight_pct: float


class IndcapAblation(BaseModel):
    key: str
    window: str
    capital: int
    level: int
    cap_mode: Literal["UNCAP", "INDCAP2", "INDCAP1"]
    first: date
    last: date
    sessions: int
    cagr_pct: float
    max_dd_pct: float
    sharpe: float | None
    calmar: float | None
    ann_oneway_turnover_pct_true: float
    top_industry_max_pct: float | None


class ObserverLine(BaseModel):
    route: ObserverRoute
    risk_label: str
    status: RouteStatus
    as_of: date | None
    nav_cents: int | None
    cash_cents: int | None
    holdings: list[ObserverHolding]
    targets: list[ObserverTarget]
    stock_industry_count: int
    history: list[IndcapAblation]
    legacy_archived: bool = True


class ObserverSummary(BaseModel):
    as_of_session: date | None
    capital_rmb: int
    xasset_quotes_status: Literal["pending_sidecar_sync", "synced"]
    xasset_quotes_as_of: date
    lines: list[ObserverLine]
    flagship_holdings: list[ObserverHolding]
    flagship_stock_industry_count: int
    phase10_oos_anchor: dict[str, float]
    three_pillar: ThreePillar | None = None


class ObserverPoint(BaseModel):
    route: ObserverRoute
    day: date
    nav_cents: int
    cash_cents: int


class ObserverNav(BaseModel):
    capital_rmb: int
    status: str
    points: list[ObserverPoint]
    three_pillar: ThreePillar | None = None


class ForecastResult(BaseModel):
    day: date
    kind: Literal["stock", "rank", "swap", "etf5", "x3", "m200"]
    status: Literal["pending_maturity", "matured", "data_unavailable"]
    assessment: str
    due_day: date | None
    code: str | None
    old_code: str | None
    action: str | None
    weak: bool | None
    return_1d_pct: float | None
    return_5d_pct: float | None
    return_20d_pct: float | None
    excess_1d_pp: float | None
    excess_5d_pp: float | None
    excess_20d_pp: float | None
    swap_alpha_20d_pp: float | None = None
    month_return_pct: float | None = None
    month_excess_pp: float | None = None
    month_index_excess_pp: float | None = None


class RankIcPoint(BaseModel):
    day: date
    maturity_day: date
    rank_ic: float
    rolling_ic_12w: float | None


class SlippageMatch(BaseModel):
    day: date
    code: str
    shares: int
    wallet_cost_rmb: float
    shadow_price_rmb: float
    slippage_bp: float
    within_one_tick: bool


class SlippageMonth(BaseModel):
    month: str
    average_bp: float
    matches: int


class AccuracyReport(BaseModel):
    scope: Literal["all", "historical", "live"]
    capital_rmb: int
    as_of: date | None
    stock_hit_rate_5d_pct: float | None
    stock_hit_rate_20d_pct: float | None
    avg_excess_20d_pp: float | None
    rolling_ic_12w: float | None
    factor_decay_warning: bool
    swap_win_rate_pct: float | None
    swap_avg_alpha_20d_pp: float | None
    swap_sum_alpha_20d_pp: float | None
    etf_top1_hit_rate_pct: float | None
    etf_top1_avg_excess_pp: float | None
    etf_top1_index_hit_rate_pct: float | None = None
    etf_top1_index_excess_pp: float | None
    x3_etf_hit_rate_pct: float | None
    x3_etf_avg_excess_pp: float | None
    m200_timing_hit_rate_pct: float | None
    m200_avoided_decline_count: int
    m200_missed_up_count: int
    m200_weak_avg_20d_pct: float | None
    m200_strong_avg_20d_pct: float | None
    live_slippage_avg_bp: float | None
    rolling_ic_series: list[RankIcPoint]
    recent_signals: list[ForecastResult]
    recent_swaps: list[ForecastResult]
    recent_slippage: list[SlippageMatch]
    monthly_slippage: list[SlippageMonth]
    counts: dict[str, int]
    macro_accuracy: MacroAccuracy | None = None


class LiveQuote(BaseModel):
    code: str
    last_rmb: float
    previous_close_rmb: float
    change_pct: float
    best_bid_rmb: float | None
    best_ask_rmb: float | None
    quoted_at_cn: datetime


class IntradayEstimate(BaseModel):
    is_intraday_estimate: Literal[True] = True
    nav_rmb: float
    previous_nav_rmb: float
    pnl_rmb: float
    pnl_pct: float | None
    quoted_holdings: int
    total_holdings: int


class LiveSnapshot(BaseModel):
    status: Literal["live", "market_closed", "disabled", "degraded"]
    updated_at_cn: datetime | None
    provider: Literal["tencent_https", "sina_https", "disabled"]
    is_intraday_estimate: Literal[True] = True
    as_of_session: date | None
    quotes: list[LiveQuote]
    e4m_intraday: IntradayEstimate | None
    def50_intraday: IntradayEstimate | None
    wallet_intraday: IntradayEstimate | None
    reason: str | None
    market_http_requests: int
