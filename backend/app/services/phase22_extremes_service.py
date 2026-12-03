"""Phase 20 extreme regimes over a signed MarketView prefix."""

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from math import ceil
from threading import RLock
from weakref import ref

import numpy as np

from core.factor_court import midranks

from .extremes_radar_service import extremes_radar
from .market_service import MarketView, number
from .overheat_lock_service import position_overheat_hint

POOL = "PIT300_ex688"
SCAN_LOCK = RLock()
TOP_LABELS = {
    "t1a_sector_climax": "板块拥挤天量顶",
    "t1b_weak_close": "放量滞涨派发",
    "t1_climax": "高潮天量派发",
    "t2_range_top": "箱体震荡顶",
    "t3_lowvol_trend_lock": "缩量主升锁筹",
}
TREND_LOCK_HEADLINE = "缩量主升锁筹特征，切勿左侧盲目猜顶，切换 MA10 右侧移动保护"


@dataclass(frozen=True)
class StockState:
    name: str
    industry: str
    close: float
    open: float | None
    high: float | None
    low: float | None
    change: float | None
    pe: float | None
    dividend: float | None
    bias: float | None
    rsi: float | None
    volume_ratio: float | None
    ret60: float | None
    ma20: float | None
    ma60: float | None
    ma200: float | None

    @property
    def b0(self):
        return self.bias is not None and self.rsi is not None and self.bias <= -.08 and self.rsi <= 32

    @property
    def t0(self):
        return self.bias is not None and self.rsi is not None and self.bias >= .08 and self.rsi >= 70

    @property
    def b1(self):
        return self.b0 and self.pe is not None and 0 < self.pe <= 50


@dataclass(frozen=True)
class SectorState:
    size: int
    oversold: int
    overheated: int
    change: float
    rising: int
    has_b1: bool

    @property
    def oversold_pct(self):
        return 100 * self.oversold / self.size

    @property
    def overheat_pct(self):
        return 100 * self.overheated / self.size

    @property
    def rising_pct(self):
        return 100 * self.rising / self.size

    @property
    def cluster(self):
        return self.oversold_pct >= 30 and self.has_b1


@dataclass(frozen=True)
class CrossSection:
    member_count: int
    stocks: dict[str, StockState]
    sectors: dict[str, SectorState]
    recent: tuple[tuple[dict[str, StockState], dict[str, SectorState]], ...]
    value_ranks: dict[str, int]
    value_scores: dict[str, float]

    def reversal(self, industry):
        sector = self.sectors.get(industry)
        return bool(sector and sector.change >= .015 and sector.rising_pct >= 70
                    and any(industry in breadth and breadth[industry].cluster for _, breadth in self.recent))

    def bottom_tier(self, symbol, stock):
        sector = self.sectors.get(stock.industry)
        b2 = stock.b1 and sector is not None and sector.oversold_pct >= 30
        b3 = stock.b1 and self.reversal(stock.industry) and any(
            symbol in stocks and stocks[symbol].b0 for stocks, _ in self.recent)
        if (b2 or b3) and self.value_ranks.get(symbol, float("inf")) <= ceil(.30 * len(self.value_ranks)):
            return "b4_double_click"
        if b3:
            return "b3_sector_reversal"
        if b2:
            return "b2_sector_cluster"
        if stock.b1:
            return "b1_fund_safe"
        return "b0_raw_oversold" if stock.b0 else "none"


def top_regime(stock, sector):
    ratio = stock.volume_ratio
    if ratio is None:
        return "none"
    if ratio >= 2 and sector and sector.overheat_pct >= 30:
        return "t1a_sector_climax"
    if ratio >= 1.8 and (
        (stock.open is not None and stock.close < stock.open)
        or (stock.high is not None and stock.low is not None and stock.high > stock.low
            and (stock.close - stock.low) / (stock.high - stock.low) <= .35)
    ):
        return "t1b_weak_close"
    if ratio >= 2:
        return "t1_climax"
    if (ratio < 1.5 and stock.ret60 is not None and stock.ret60 >= .15
            and stock.ma20 is not None and stock.ma60 is not None and stock.ma20 > stock.ma60):
        return "t3_lowvol_trend_lock"
    if ratio >= 1.2 and ((stock.ret60 is not None and stock.ret60 < .15)
                         or (stock.ma200 is not None and stock.close < stock.ma200)):
        return "t2_range_top"
    return "none"


def stock_states(view, symbol, left, end):
    """Calculate one Wilder prefix and emit only the requested open market sessions."""
    px, opened, column = view.series(symbol)
    close = px["close"][:end + 1, column]
    factor = px["adj_factor"][:end + 1, column]
    sessions = np.flatnonzero(opened[:end + 1] & np.isfinite(close) & np.isfinite(factor)
                              & (close > 0) & (factor > 0))
    start = sessions.searchsorted(left)
    if start == len(sessions):
        return
    scaled = close[sessions] * factor[sessions]
    volume = px["vol"][sessions, column]
    changes = np.diff(scaled)
    gains, losses = np.maximum(changes, 0).tolist(), np.maximum(-changes, 0).tolist()
    up = sum(gains[:14]) / 14
    down = sum(losses[:14]) / 14
    # Fold the prefix once without per-session indexing, preserving Wilder's operation order.
    prior_end = max(14, start - 1)
    for gain, loss in zip(gains[14:prior_end], losses[14:prior_end]):
        up = (13 * up + gain) / 14
        down = (13 * down + loss) / 14
    for k in range(start, len(sessions)):
        i = sessions[k]
        if k > 14:
            up = (13 * up + gains[k - 1]) / 14
            down = (13 * down + losses[k - 1]) / 14
        name, industry = view.stock_name_at(symbol, i)
        pe, dividend = view.stock_valuation_at(symbol, i)
        price, anchor = float(close[i]), factor[i]
        prev = number(px["pre_close"][i, column])
        ma20, ma60, ma200 = (float(scaled[k + 1 - n:k + 1].mean() / anchor) if k + 1 >= n else None
                             for n in (20, 60, 200))
        vol = volume[max(0, k - 19):k + 1]
        valid_vol = vol[np.isfinite(vol)]
        vol_mean = float(valid_vol.mean()) if len(valid_vol) else 0.
        rsi = (100 * up / (up + down) if up + down else 50.) if k >= 14 else None
        yield i, StockState(
            name, industry, price, *(number(px[key][i, column]) for key in ("open", "high", "low")),
            price / prev - 1 if prev and prev > 0 else None, pe, dividend,
            price / ma20 - 1 if ma20 else None, rsi,
            number(vol[-1] / vol_mean) if k >= 19 and vol_mean > 0 else None,
            float(scaled[k] / scaled[k - 60] - 1) if k >= 60 else None, ma20, ma60, ma200,
        )


def sector_states(stocks):
    groups = defaultdict(list)
    for stock in stocks.values():
        if (stock.industry not in {"", "行业未分类"} and stock.bias is not None
                and stock.rsi is not None and stock.change is not None):
            groups[stock.industry].append(stock)
    return {
        industry: SectorState(len(rows), sum(s.b0 for s in rows), sum(s.t0 for s in rows),
                              sum(s.change for s in rows) / len(rows), sum(s.change > 0 for s in rows),
                              any(s.b1 for s in rows))
        for industry, rows in groups.items() if len(rows) >= 3
    }


def cross_section(view, as_of, pool=POOL):
    # The signed view identity also invalidates cached results after a same-day re-sign.
    with SCAN_LOCK:
        return cached_cross_section(ref(view), as_of, pool)


@lru_cache(maxsize=4)
def cached_cross_section(view_ref, as_of, pool):
    if pool != POOL:
        raise ValueError(f"Unsupported extremes pool: {pool}")
    view = view_ref()
    end = view.dates.index(as_of)
    left = max(0, end - 5)
    window = [{} for _ in range(left, end + 1)]
    member = view.member[left:end + 1]
    for j in np.flatnonzero(member.any(axis=0)):
        symbol = view.codes[j]
        for i, state in stock_states(view, symbol, left, end):
            if member[i - left, j]:
                window[i - left][symbol] = state
    stocks = window[-1]
    positives = {symbol: row for symbol, row in stocks.items() if row.pe is not None and row.pe > 0}
    ep = midranks([1 / row.pe for row in positives.values()])
    dv = midranks([max(0, row.dividend or 0) for row in positives.values()])
    scores = dict(zip(positives, ((ep + dv) / 2).tolist(), strict=True))
    ordered = sorted(scores, key=lambda symbol: (-scores[symbol], symbol))
    ranks = {symbol: rank for rank, symbol in enumerate(ordered, 1)}
    return CrossSection(int(member[-1].sum()), stocks, sector_states(stocks),
                        tuple((rows, sector_states(rows)) for rows in window[:-1]), ranks, scores)


def enhance_hint(hint, stock, section, symbol):
    sector = section.sectors.get(stock.industry)
    regime = top_regime(stock, sector) if hint.zone == "overheated" else "none"
    if symbol in section.stocks:
        bottom = section.bottom_tier(symbol, stock) if hint.zone == "oversold_strict" else "none"
    else:
        bottom = ("b1_fund_safe" if stock.b1 else "b0_raw_oversold") if hint.zone == "oversold_strict" else "none"
    stance = "neutral"
    if regime == "t3_lowvol_trend_lock":
        stance = "hold_trailing_ma10"
    elif hint.zone == "overheated":
        stance = "trim_profit"
    elif bottom == "b4_double_click":
        stance = "double_click_buy_zone"
    elif hint.side == "bottom":
        stance = "watch_bottom"
    return hint.model_copy(update=dict(
        top_regime=regime, top_regime_label=TOP_LABELS.get(regime), action_stance=stance,
        vol_ratio_20d=stock.volume_ratio, ret_60d_pct=100 * stock.ret60 if stock.ret60 is not None else None,
        sector_name=stock.industry or None, sector_size=sector.size if sector else None,
        sector_overheat_pct=sector.overheat_pct if sector else None,
        sector_oversold_pct=sector.oversold_pct if sector else None, bottom_tier=bottom,
        headline=TREND_LOCK_HEADLINE if stance == "hold_trailing_ma10" else hint.headline,
    ))


def equity_extremes_hint(view, symbol, overheat_hint):
    hint = extremes_radar(overheat_hint)
    if hint.zone == "unavailable" or not isinstance(view, MarketView) or symbol not in view.cols:
        return hint
    as_of = hint.as_of.isoformat()
    section = cross_section(view, as_of)
    stock = section.stocks.get(symbol)
    if stock is None:
        i = view.dates.index(as_of)
        stock = next((row for _, row in stock_states(view, symbol, i, i)), None)
    return enhance_hint(hint, stock, section, symbol) if stock is not None else hint


def pool_extremes_scan(view, held, e4m):
    with SCAN_LOCK:
        scan = cached_pool_scan(ref(view), view.as_of, POOL)
    return dict(scan, **{
        side: {key: [dict(row, held_in_wallet=row["symbol"] in held, in_e4m_core=row["symbol"] in e4m)
                     for row in rows] for key, rows in scan[side].items()}
        for side in ("bottom_buckets", "top_buckets")
    })


@lru_cache(maxsize=4)
def cached_pool_scan(view_ref, as_of, pool):
    view = view_ref()
    section = cross_section(view, as_of, pool)
    double_click, resonance, isolated, trims, locks = [], [], [], [], []
    for symbol, stock in section.stocks.items():
        if not (stock.b0 or stock.t0):
            continue
        hint = enhance_hint(extremes_radar(position_overheat_hint(view, symbol, as_of)),
                            stock, section, symbol)
        item = dict(symbol=symbol, name=stock.name, industry=stock.industry or "行业未分类", close=stock.close,
                    change_pct=100 * stock.change if stock.change is not None else None,
                    pe_ttm=stock.pe, dv_ttm=stock.dividend, valuediv_rank=section.value_ranks.get(symbol),
                    extremes_radar=hint)
        if hint.bottom_tier == "b4_double_click":
            double_click.append(item)
        elif hint.bottom_tier in ("b2_sector_cluster", "b3_sector_reversal"):
            resonance.append(item)
        elif hint.bottom_tier in ("b0_raw_oversold", "b1_fund_safe"):
            isolated.append(item)
        if hint.top_regime == "t3_lowvol_trend_lock":
            locks.append(item)
        elif hint.top_regime in TOP_LABELS:
            trims.append(item)
    groups = defaultdict(list)
    for item in double_click:
        groups[item["industry"]].append(item["symbol"])
    priority = {}
    for symbols in groups.values():
        # SQL RANK semantics: tied values get the same rank. Both ranks start at 1.
        for symbol in symbols:
            bias, value = section.stocks[symbol].bias, section.value_scores[symbol]
            priority[symbol] = 2 + sum(section.stocks[c].bias < bias for c in symbols) + sum(
                section.value_scores[c] > value for c in symbols)
    double_click.sort(key=lambda row: (priority[row["symbol"]], row["symbol"]))
    for items in (resonance, isolated):
        items.sort(key=lambda row: (section.stocks[row["symbol"]].bias, row["symbol"]))
    for items in (trims, locks):
        items.sort(key=lambda row: (-section.stocks[row["symbol"]].volume_ratio, row["symbol"]))
    breadth = [
        dict(industry=name, sector_n=sector.size, oversold_count=sector.oversold, oversold_pct=sector.oversold_pct,
             overheat_count=sector.overheated, overheat_pct=sector.overheat_pct,
             sector_ret_1d_pct=100 * sector.change, rising_pct=sector.rising_pct,
             reversal_triggered=section.reversal(name))
        for name, sector in section.sectors.items() if max(sector.oversold_pct, sector.overheat_pct) >= 30
    ]
    breadth.sort(key=lambda row: (-max(row["oversold_pct"], row["overheat_pct"]), row["industry"]))
    return dict(as_of=as_of, pool=pool, scanned_count=section.member_count,
                summary=dict(b4_double_click_count=len(double_click), b2_b3_resonance_count=len(resonance),
                             high_risk_knife_count=len(isolated), t1_t2_trim_count=len(trims),
                             t3_trend_lock_count=len(locks)),
                sector_breadth=breadth,
                bottom_buckets=dict(double_click=double_click, resonance_watch=resonance,
                                    high_risk_isolated=isolated),
                top_buckets=dict(trim_alerts=trims, trend_locks=locks))
