"""Pluggable domestic futures data & factor provider protocol (Phase 17).

Guardrail: Never fabricate verified market prices or factor scores when no real
domestic futures market-data feed (e.g. CTP / Tushare / exchange settlement tape)
is configured. Missing factor series must report status='na' honestly.
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Protocol


ROLLOVER_WARN_DAYS = 15


def _round_money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class FuturesQuote:
    symbol: str
    reference_price: float | None
    price_as_of: date | None
    source: str  # "manual_reference" | "live_feed" | "unconfigured"


class FuturesDataProvider(Protocol):
    mode: str  # "unconfigured" | "manual_reference" | "live_connected"

    def quote(self, symbol: str, manual_price: float | None, snapshot_day: date | None) -> FuturesQuote:
        ...

    def factor_dimensions(
        self,
        symbol: str,
        direction: str,
        rollover_days_left: int | None,
        margin_rate_pct: float,
    ) -> list[dict]:
        ...


class ManualFuturesProvider:
    """Default zero-network provider backed solely by user-entered snapshot references."""

    def __init__(self, has_snapshot: bool = False):
        self.mode = "manual_reference" if has_snapshot else "unconfigured"

    def quote(self, symbol: str, manual_price: float | None, snapshot_day: date | None) -> FuturesQuote:
        if manual_price is not None and manual_price > 0:
            return FuturesQuote(
                symbol=symbol,
                reference_price=manual_price,
                price_as_of=snapshot_day,
                source="manual_reference",
            )
        return FuturesQuote(symbol=symbol, reference_price=None, price_as_of=None, source="unconfigured")

    def factor_dimensions(
        self,
        symbol: str,
        direction: str,
        rollover_days_left: int | None,
        margin_rate_pct: float,
    ) -> list[dict]:
        rollover_status = "na"
        rollover_score = None
        rollover_display = "未设置到期日"
        rollover_note = "补充合约到期日后可自动开启主力换月倒计时提醒。"
        if rollover_days_left is not None:
            rollover_display = f"剩余 {rollover_days_left} 天"
            if rollover_days_left <= ROLLOVER_WARN_DAYS:
                rollover_status = "warn"
                rollover_score = max(10.0, float(rollover_days_left * 3))
                rollover_note = "距交割/换月较近，建议尽早评估移仓至主力合约。"
            else:
                rollover_status = "pass"
                rollover_score = min(95.0, 60.0 + rollover_days_left * 0.5)
                rollover_note = "合约期限充裕，暂无近期换月压力。"

        return [
            {
                "key": "cta_momentum",
                "label": "时序动量 (CTA)",
                "raw_display": "待接入行情源",
                "score": None,
                "percentile": None,
                "universe_median_score": None,
                "portfolio_avg_score": None,
                "status": "na",
                "note": "尚未配置国内期货日线适配器，暂不计算时序动量得分。",
            },
            {
                "key": "term_structure",
                "label": "期限结构 / 展期",
                "raw_display": "待接入行情源",
                "score": None,
                "percentile": None,
                "universe_median_score": None,
                "portfolio_avg_score": None,
                "status": "na",
                "note": "接入主力/次主力合约曲线后展示升贴水与展期收益。",
            },
            {
                "key": "atr_risk_parity",
                "label": "波动率与杠杆适配",
                "raw_display": f"保证金率 {margin_rate_pct:.1f}%",
                "score": None,
                "percentile": None,
                "universe_median_score": None,
                "portfolio_avg_score": None,
                "status": "na",
                "note": "基于账户保证金率估算名义杠杆；接入日线后启用 ATR 波动率手数测算。",
            },
            {
                "key": "open_interest",
                "label": "持仓量与流动性",
                "raw_display": "待接入行情源",
                "score": None,
                "percentile": None,
                "universe_median_score": None,
                "portfolio_avg_score": None,
                "status": "na",
                "note": "接入交易所日频持仓成交数据后展示流动性分位。",
            },
            {
                "key": "rollover_safety",
                "label": "主力换月安全度",
                "raw_display": rollover_display,
                "score": rollover_score,
                "percentile": None,
                "universe_median_score": None,
                "portfolio_avg_score": None,
                "status": rollover_status,
                "note": rollover_note,
            },
        ]


def evaluate_futures_position(
    *,
    lots: int,
    multiplier: float,
    margin_rate_pct: float,
    direction: str,
    avg_cost: float,
    reference_price: float | None,
    expiry_date: date | None,
    today: date,
) -> dict:
    """Pure valuation helper for a single domestic futures contract position."""
    cost_recorded = avg_cost > 0
    rollover_days = (expiry_date - today).days if expiry_date is not None else None
    if reference_price is None or reference_price <= 0:
        return {
            "market_value_rmb": None,
            "margin_used_rmb": None,
            "leverage": None,
            "unrealized_pnl_rmb": None,
            "unrealized_pnl_pct": None,
            "rollover_days_left": rollover_days,
        }
    notional = Decimal(str(reference_price)) * Decimal(str(multiplier)) * Decimal(lots)
    margin = notional * (Decimal(str(margin_rate_pct)) / Decimal("100"))
    leverage = float(Decimal("100") / Decimal(str(margin_rate_pct)))
    pnl_rmb = None
    pnl_pct = None
    if cost_recorded:
        sign = Decimal("1") if direction == "LONG" else Decimal("-1")
        diff = (Decimal(str(reference_price)) - Decimal(str(avg_cost))) * sign
        pnl_dec = diff * Decimal(str(multiplier)) * Decimal(lots)
        pnl_rmb = _round_money(pnl_dec)
        if margin > 0:
            pnl_pct = round(float(pnl_dec / margin * Decimal("100")), 2)
    return {
        "market_value_rmb": _round_money(notional),
        "margin_used_rmb": _round_money(margin),
        "leverage": round(leverage, 2),
        "unrealized_pnl_rmb": pnl_rmb,
        "unrealized_pnl_pct": pnl_pct,
        "rollover_days_left": rollover_days,
    }
