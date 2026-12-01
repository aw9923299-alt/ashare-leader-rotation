"""Classify signed Phase 18A.2 short-term metrics without changing existing advice."""

from ..phase19_schemas import ExtremesRadarHint

BOUNDARY = ("顶底极值用于震荡市分批锁利与防恐慌割肉/分批建仓参考，"
            "严禁用于清仓猜顶或高频机械做 T；强趋势底仓以 MA10 作右侧保护。")
LABELS = {
    "overheated": ("top", "过热锁利窗口", "两项过热指标均达到阈值，复核分批锁利与 MA10 保护位。"),
    "warming": ("top", "动能升温", "一项指标达到过热阈值，留意 MA10 保护位。"),
    "normal": ("neutral", "短线常态", "乖离率和 RSI 均处于常态区间。"),
    "cooling": ("bottom", "短线偏冷", "一项指标达到超跌阈值，观察后续企稳。"),
    "oversold": ("bottom", "超跌底部区", "两项超跌指标均达到阈值，可复核原有仓位计划。"),
    "oversold_strict": ("bottom", "深度超跌底", "两项深度超跌指标均达到阈值，留意后续企稳。"),
    "unavailable": ("unavailable", "样本不足", "需要已签发收盘价及至少 20 个有效交易日。"),
}


def extremes_radar(hint):
    bias, rsi = hint.bias_20d_pct, hint.rsi_14
    if bias is None or rsi is None:
        zone = "unavailable"
    elif bias >= 8 and rsi >= 70:
        zone = "overheated"
    elif bias <= -8 and rsi <= 32:
        zone = "oversold_strict"
    elif bias <= -6 and rsi <= 35:
        zone = "oversold"
    elif bias >= 8 or rsi >= 70:
        zone = "warming"
    elif bias <= -6 or rsi <= 35:
        zone = "cooling"
    else:
        zone = "normal"
    side, label, headline = LABELS[zone]
    return ExtremesRadarHint(zone=zone, side=side, label=label, headline=headline, boundary_note=BOUNDARY,
                            as_of=hint.as_of, bias_20d_pct=bias, rsi_14=rsi, ret_10d_pct=hint.ret_10d_pct,
                            ma10_trailing_price=hint.ma10_trailing_price)
