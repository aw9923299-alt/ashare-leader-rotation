"""Short-term indicators derived from a signed, caller-selected close-price prefix."""

from bisect import bisect_right
from math import isfinite
from statistics import mean

from ..phase18a2_schemas import OverheatLockHint
from .wallet_diagnosis_service import adjusted_prices

BIAS_THRESHOLD = 8.0
RSI_THRESHOLD = 70.0
BOUNDARY_NOTE = ("基于已签发日线收盘价。震荡市出现过热且已有浮盈时，可按既定纪律分批锁利。"
                 "强趋势中以 MA10 为右侧保护参考，等收盘有效跌破后再复核持仓。提示只供复核。")


def wilder_rsi(prices, period=14):
    changes = [b - a for a, b in zip(prices, prices[1:])]
    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]
    gain, loss = mean(gains[:period]), mean(losses[:period])
    for up, down in zip(gains[period:], losses[period:], strict=True):
        gain += (up - gain) / period
        loss += (down - loss) / period
    return 100 * gain / (gain + loss) if gain or loss else 50.0


def overheat_metrics(prices):
    """Trading observations only. Expected non-trading gaps have no close."""
    closes = [float(price) for price in prices if isfinite(price) and price > 0]
    if len(closes) < 20:
        return None
    close = closes[-1]
    result = dict(
        bias_20d_pct=100 * (close / mean(closes[-20:]) - 1),
        rsi_14=wilder_rsi(closes),
        ret_10d_pct=100 * (close / closes[-11] - 1),
        ma10_trailing_price=mean(closes[-10:]),
    )
    return result if all(isfinite(value) for value in result.values()) else None


def position_overheat_hint(view, code, price_as_of):
    if not price_as_of or code not in view.cols and code not in view.fund_cols:
        return unavailable()
    dates = view.fund_dates if code in view.fund_cols else view.dates
    last = bisect_right(dates, min(view.as_of, price_as_of)) - 1
    if last < 0:
        return unavailable()
    day = dates[last]
    prices = adjusted_prices(view, code, last)
    metrics = overheat_metrics(prices) if isfinite(prices[-1]) else None
    if metrics is None:
        return unavailable(day)

    bias_hot = metrics["bias_20d_pct"] >= BIAS_THRESHOLD
    rsi_hot = metrics["rsi_14"] >= RSI_THRESHOLD
    if bias_hot and rsi_hot:
        level, label = "overheated", "短期过热"
        headline = "乖离率和 RSI 均达到过热阈值。如已有浮盈，可复核既定锁利纪律。"
    elif bias_hot or rsi_hot:
        level, label = "warming", "升温观察"
        headline = "一项指标已达到过热阈值，留意收盘价与 MA10 参考位。"
    else:
        level, label = "normal", "温度正常"
        headline = "两项短期指标均低于过热阈值。"
    return OverheatLockHint(level=level, label=label, as_of=day, headline=headline,
                            boundary_note=BOUNDARY_NOTE, bias_threshold_pct=BIAS_THRESHOLD,
                            rsi_threshold=RSI_THRESHOLD, **metrics)


def unavailable(day=None):
    return OverheatLockHint(level="unavailable", label="数据不足", as_of=day,
                            headline="需要最新的已签发收盘价及至少 20 个有效交易日。",
                            boundary_note=BOUNDARY_NOTE)
