"""Read committed model journals and reproduce their published next-open projections offline."""

from bisect import bisect_right
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import csv
import json
import sqlite3
from threading import RLock

from core.integrity import IntegrityError
from research.pit import etf_ledger, multi_shadow_ledger as shadow
from research.v2 import phase15_three_pillar_observer as observer
from research.v2.eligibility import CONSTITUENT_STOCK_MODELS, execution_buy_blocker, membership_at

from ..db import read_snapshot
from . import market_service


REFERENCE_CAPITAL = 450_000
LARGE_REFERENCE_CAPITAL = 2_000_000
OBSERVER = "三柱观察"
SHADOW = "现役影子"
CATALOG = {
    observer.V3: ("三柱 V3", OBSERVER, "弱市切债", "防御股票、进攻 ETF 与宏观配置。弱市按 V3 信号将进攻仓切到国债。"),
    observer.PRIMARY: ("三柱 60/40", OBSERVER, "均衡", "60% E4M 进攻防御组合，40% 宏观配置。"),
    observer.LOW_VOL: ("三柱 50/50", OBSERVER, "低波", "50% E4M 进攻防御组合，50% 宏观配置。"),
    observer.MACRO: ("宏观 GNB", OBSERVER, "跨资产", "黄金、纳指与国债，按月根据动量和逆波动分配。"),
    shadow.E4M: ("E4M 主力", SHADOW, "均衡", "股票防御与宽基进攻，弱市收缩 ETF 仓位。"),
    shadow.DEF: ("DEF50 防御", SHADOW, "稳健", "周频防御股票配置，保留现金袖子。"),
    shadow.V5: ("V5 波动率增强", SHADOW, "波动率控制", "沿用防御袖子，以波动率和再平衡阈值控制 ETF 仓位。"),
    shadow.C3: ("C3 探索", SHADOW, "探索观察", "月初执行的多因子股票组合。"),
}
SOURCE_ERRORS = (OSError, sqlite3.Error, IntegrityError, KeyError, IndexError, ValueError, RuntimeError,
                 AssertionError, TypeError, ImportError)
MARKET_LOCK = RLock()


def distribution_terms(event, etf):
    kind = event.get("kind", event.get("type", "ex"))
    cash = event.get("cash_per_share") or event.get("holder_cash") or event.get("cash") or 0
    per_share = Decimal(str(cash)) if kind in {"ex", "cash", "cash_dividend"} else Decimal(0)
    bonus = Decimal(str(event.get("shares_per_share") or event.get("bonus") or 0))
    top = event.get("ratio_numerator") or event.get("numerator")
    bottom = event.get("ratio_denominator") or event.get("denominator")
    factor = Decimal(str(top)) / Decimal(str(bottom)) if etf and top and bottom else 1 + bonus
    return per_share, factor


@dataclass(frozen=True)
class Target:
    code: str
    name: str
    asset_class: str
    weight: float


@dataclass(frozen=True)
class Signal:
    day: str
    targets: tuple[Target, ...]
    weak_bond: bool = False
    opening: str | None = None
    rebalance_scope: frozenset[str] | None = None
    attack_codes: frozenset[str] = frozenset()


@dataclass
class Model:
    key: str
    signals: list[Signal]
    official: dict[str, float]
    reason: str | None = None
    anchors: dict = field(default_factory=dict)
    official_by_capital: dict[int, dict[str, float]] = field(default_factory=dict)
    constituent_required: bool | None = None

    def __post_init__(self):
        if self.constituent_required is None:
            self.constituent_required = self.key in CONSTITUENT_STOCK_MODELS

    @property
    def latest(self):
        return self.signals[-1] if self.signals else None

    def reference(self, cash_cents):
        if cash_cents >= 100_000_000 and self.official_by_capital.get(LARGE_REFERENCE_CAPITAL):
            return LARGE_REFERENCE_CAPITAL, self.official_by_capital[LARGE_REFERENCE_CAPITAL], None
        note = "200 万元官方曲线缺失，使用 45 万元档" if cash_cents >= 100_000_000 else None
        return REFERENCE_CAPITAL, self.official, note


@dataclass(frozen=True)
class Bar:
    opening: int | None
    close: int | None
    upper: int | None
    lower: int | None


@dataclass
class Market:
    days: list[str]
    models: dict[str, Model]
    bars: dict
    benchmark: dict[str, float]
    view: market_service.MarketView | None = None
    events: dict = field(default_factory=dict)
    delisted: dict[str, str] = field(default_factory=dict)
    membership: dict[tuple[str, str], bool | None] | None = None

    def __post_init__(self):
        self._indices = {day: i for i, day in enumerate(self.view.dates)} if self.view is not None else {}
        if self.view is not None:
            self.events = self.view.events
            self.delisted = self.view.delisted

    def model(self, key):
        return self.models.get(key) or Model(key, [], {}, "缺少已入账的本地模型信号")

    def opening_day(self, signal):
        if signal.opening:
            return signal.opening
        return next((d for d in self.days if d > signal.day), None)

    def buy_blocker(self, day, code, *, constituent_required, etf):
        if not constituent_required or etf:
            return None
        if self.membership is not None:
            member = self.membership.get((day, code))
        else:
            i = self._indices.get(day)
            j = self.view.cols.get(code) if self.view is not None else None
            member = membership_at(self.view.member, i, j) if i is not None and j is not None else None
        return execution_buy_blocker(True, member)

    def bar(self, day, code):
        if (day, code) in self.bars:
            return self.bars[day, code]
        i = self._indices.get(day)
        if i is None or (code not in self.view.cols and code not in self.view.fund_cols):
            return None
        view = self.view
        etf = code in view.fund_cols
        prices, opened, j = view.series(code)
        scale = 1000 if etf else 100

        def ticks(key):
            value = market_service.number(prices[key][i, j])
            return int(value * scale + .5) if value is not None and value > 0 else None

        if etf:
            reference = ticks("pre_close")
            pct = etf_ledger.limit_pct(code, day)
            limits = ((reference * (100 + pct) + 50) // 100, (reference * (100 - pct) + 50) // 100) if reference else (None, None)
        else:
            limits = ticks("up_limit"), ticks("down_limit")
        opening = ticks("open")
        if not opening and not ticks("pre_close") and (not etf or not ticks("close")):
            return None
        return Bar(opening if opened[i] else None, ticks("close"), *limits)

    def close(self, day, code, *, etf=False):
        price, quoted = self.raw_close(day, code)
        return self.adjust_mark(code, price, quoted, day, etf=etf), quoted

    def adjust_mark(self, code, price, quoted, day, *, etf=False):
        if price is None or quoted == day:
            return price
        etf = code in self.view.fund_cols if self.view is not None else etf
        adjusted = Decimal(price)
        for event in sorted(self.events.get(code, ()), key=lambda event: event["day"]):
            if quoted < event["day"] <= day:
                cash, factor = distribution_terms(event, etf)
                adjusted = (adjusted - cash * (1000 if etf else 100)) / factor
        return max(0, int(adjusted.to_integral_value(ROUND_HALF_UP)))

    def raw_close(self, day, code):
        i = self._indices.get(day)
        if i is not None:
            if code not in self.view.cols and code not in self.view.fund_cols:
                return None, None
            price, marked = self.view.price(code, i)
            return (int(price * (1000 if code in self.view.fund_cols else 100) + .5), marked) if price else (None, None)
        for d in reversed(self.days[:bisect_right(self.days, day)]):
            bar = self.bar(d, code)
            if bar and bar.close:
                return bar.close, d
        return None, None

    def settlement_price(self, day, code):
        if self.view is not None and code in self.view.cols:
            i = bisect_right(self.view.dates, day) - 1
            if i >= 0 and self.view.dates[i] == day:
                i -= 1
            if i >= 0:
                price, _ = self.view.price(code, i)
                return int(price * 100 + .5) if price else None
        for date in reversed(self.days[:bisect_right(self.days, day)]):
            if date < day and (bar := self.bar(date, code)) and bar.close:
                return bar.close
        return None

    def industry(self, day, code):
        i = self._indices.get(day)
        if i is None or code not in self.view.cols:
            return "未分类"
        return self.view.stock_name_at(code, i)[1] or "未分类"

    def adv_cap(self, day, code):
        i = self._indices.get(day)
        if i is None or i < 5:
            return None
        prices, opened, j = self.view.series(code)
        amount = prices["amount"][i - 5:i, j]
        active = opened[i - 5:i]
        if any(market_service.number(value) is None for value in amount[active]):
            return None
        # Amount is in thousands of yuan. 1% of the five-session mean, in cents.
        return int(sum(amount[active]) * 200 + 1e-5)


def scheduled_shadow(signals):
    defense, attack = signals.get("defense_due"), signals.get("attack_due")
    return {
        shadow.DEF: defense,
        shadow.E4M: defense or attack or signals.get("m200", {}).get("flip"),
        shadow.C3: signals.get("core_due"),
        shadow.V5: defense or attack or signals.get("vol_monitor", {}).get("resize_due"),
    }


def shadow_projections(day, following, state, active, rankings, names):
    """Project committed rankings at the signal close, independently of reference fills."""
    result = {}
    for key in active:
        rank_key, slots, budget = ("core", 5, 1.) if key == shadow.C3 else ("defense", 3, .5)
        stocks = list(dict.fromkeys(rankings.get(rank_key, ())))[:slots]
        targets = [Target(code, names.get(code, code), "stock", budget / slots) for code in stocks]
        codes = tuple(dict.fromkeys(rankings.get("attack", ())))
        if codes and key in (shadow.E4M, shadow.V5):
            cap = (state["vol_monitor"]["effective_attack_cap_pct"] if key == shadow.V5 else state["m200"]["attack_cap_pct"])
            targets.extend(Target(code, names.get(code, code), "etf", min(.5, max(0., float(cap) / 100)) / len(codes))
                           for code in codes if cap)
        result[key] = Signal(day, tuple(targets), opening=following)
    return result


@lru_cache(maxsize=3)
def shadow_anchors(reports_dir):
    specs = {
        shadow.E4M: ("phase4c_etf_barbell", "phase4c_portfolio_summary.csv"),
        shadow.DEF: ("phase4b_portfolio", "phase4b_portfolio_summary.csv"),
        shadow.C3: ("phase4b_portfolio", "phase4b_portfolio_summary.csv"),
        shadow.V5: ("phase6a_vol_and_pit_probe", "phase6a_target_vol_summary.csv"),
    }
    result = {}
    for key, (folder, filename) in specs.items():
        try:
            with (reports_dir / folder / filename).open(encoding="utf-8-sig", newline="") as source:
                candidates = list(csv.DictReader(source))
            official_key = shadow.phase6a.V5 if key == shadow.V5 else key
            result[key] = {row["window"]: _anchor(row) for row in candidates
                           if row.get("key", row.get("model")) == official_key
                           and row.get("window") in ("IS", "OOS", "W_Bear") and row.get("scenario", "2bp") == "2bp"
                           and (key != shadow.V5 or row.get("pool") == "ETF5")
                           and row.get("capital_rmb", row.get("capital", str(REFERENCE_CAPITAL))) == str(REFERENCE_CAPITAL)}
        except (OSError, ValueError):
            result[key] = {}
    return result


def _anchor(row):
    result = {key: row[key] for key in ("first", "last") if row.get(key)}
    result.update({key: float(row[key]) for key in ("cagr_pct", "max_dd_pct", "calmar") if row.get(key)})
    if row.get("sessions"):
        result["sessions"] = int(row["sessions"])
    return result


def read_shadow(settings):
    with read_snapshot(settings.database) as db:
        sessions = [(day, json.loads(parts), json.loads(state)) for day, parts, state in
                    db.execute("SELECT day,parts,signals FROM sessions ORDER BY day")]
        official = {key: {} for key, info in CATALOG.items() if info[1] == SHADOW}
        for day, key, capital, nav in db.execute("SELECT day,account,capital,nav_cents FROM daily ORDER BY day"):
            if key in official:
                official[key].setdefault(capital, {})[day] = nav
    return sessions, official


def shadow_models(settings, sessions, official, calendar):
    anchors = shadow_anchors(settings.reports_dir)
    result = {key: Model(key, [], nav.get(REFERENCE_CAPITAL, {}), anchors=anchors.get(key, {}), official_by_capital=nav)
              for key, nav in official.items()}
    rankings, names = {}, {}
    for day, parts, state in sessions:
        for sleeve in ("defense", "core", "attack"):
            if state.get(sleeve + "_due"):
                rankings[sleeve] = state[sleeve]
        for section in ("stocks_opening", "etf_quotes"):
            names.update({code: row["name"] for code, row in parts.get(section, {}).get("rows", {}).items() if row.get("name")})
        active = [key for key, due in scheduled_shadow(state).items()
                  if due and any(day in curve for curve in official.get(key, {}).values())]
        j = bisect_right(calendar, day)
        if not active or j == len(calendar):
            continue
        try:
            projections = shadow_projections(day, calendar[j], state, active, rankings, names)
        except SOURCE_ERRORS:
            for key in active:
                result[key].reason = "影子信号预览依赖的本地证据缺失或无法核验"
            continue
        for key, signal in projections.items():
            result[key].signals.append(signal)
            result[key].reason = None
    return result


def observer_models(settings, sessions, calendar):
    path = observer.journal_path(settings.shadow_dir, settings.database)
    with read_snapshot(path) as db:
        official = {key: {} for key in observer.ROUTES}
        for key, day, capital, nav in db.execute("SELECT route,day,capital,nav_cents FROM daily ORDER BY day"):
            if key in official:
                official[key].setdefault(capital, {})[day] = nav
    try:
        anchors = observer.anchors(settings.reports_dir, REFERENCE_CAPITAL)
    except SOURCE_ERRORS:
        anchors = {}
    models = {k: Model(k, [], nav.get(REFERENCE_CAPITAL, {}), anchors=anchors.get(k, {}), official_by_capital=nav)
              for k, nav in official.items()}
    if not any(official.values()):
        return models
    packets = observer.quote_prefix(settings.shadow_dir, calendar)
    covered = [(d, p) for d, p, _ in sessions if d in packets]
    if not covered:
        return models
    _, panel, actions, _ = observer.signed_funds()
    ends = set(observer.calendar_ends(calendar))
    from research.pit.etf_ledger import Signal as ETFSignal

    stocks, attack, macro = (), (), ()
    previous_weak = None
    prior_by_route = {}
    for i, (day, _) in enumerate(covered):
        j = bisect_right(calendar, day)
        if j == len(calendar):
            continue
        following = calendar[j]
        weekly = observer.fs.week(day) != observer.fs.week(following)
        monthly = day in ends
        annual = day[:4] != following[:4]
        if not (weekly or monthly or annual):
            continue
        # Build this prefix before projecting. No subsequent bars, shares, or disclosures enter.
        entries = covered[:i + 1]
        base = observer.forward_market(entries)
        prev = len(base.days) - 1
        prior_week = max((t for t in base.weeks if t < prev), default=prev)
        if previous_weak is None:
            previous_weak = bool(base.weak[prior_week])
        weak = bool(base.weak[prev]) if weekly else previous_weak
        if weekly:
            ranked = tuple(base.stock.codes[c] for c in observer.stock_order(base.stock, base.member, prev, composite=False))
            retained = tuple(code for code in ranked[:5] if code in stocks)
            stocks = (retained + tuple(code for code in ranked if code not in retained))[:3]
        if monthly:
            momentum = observer.OpenSessionMomentum(base.etf.adjusted, base.etf.opened)
            attack = tuple(base.etf.codes[c] for c in momentum.rank(prev, range(len(base.etf.codes)), ETFSignal(240, 20)))
            macro = observer.current_targets(observer.xasset_tape(base, panel, actions, entries, packets).etf, {prev})
        names = base.names
        del base
        for key, model in models.items():
            if not any(day in curve for curve in model.official_by_capital.values()):
                continue
            equity_pct = observer.MIXES[observer.PRIMARY if key == observer.V3 else key] / 100 if key != observer.MACRO else 0
            picks = (observer.BOND,) if key == observer.V3 and weak and (weekly or monthly or key in prior_by_route) else attack
            previous_picks = prior_by_route.get(key, ())
            scope = set()
            if annual:
                scope.update(("defense", "attack", "macro"))
            if monthly:
                scope.update(("attack", "macro"))
            if equity_pct and weekly:
                scope.add("defense")
                if weak != previous_weak or picks != previous_picks:
                    scope.add("attack")
            if not scope or (key == observer.MACRO and "macro" not in scope):
                continue
            weights = {row["code"]: Target(row["code"], row["name"], "etf",
                                          row["weight_pct"] / 100 * (1 - equity_pct))
                       for row in macro if row["weight_pct"]}
            if equity_pct:
                weights.update({code: Target(code, names.get(code, code), "stock", equity_pct / 6) for code in stocks})
                for code in picks:
                    amount = equity_pct * (.25 if weak else .5) / len(picks)
                    held = weights.get(code)
                    weights[code] = Target(code, observer.MACRO_NAMES.get(code, names.get(code, code)), "etf",
                                           amount + (held.weight if held else 0))
            targets = list(weights.values())
            if targets and sum(t.weight for t in targets) > 1:
                last = targets[-1]
                targets[-1] = Target(last.code, last.name, last.asset_class, 1 - sum(t.weight for t in targets[:-1]))
            model.signals.append(Signal(day, tuple(targets), bool(equity_pct and observer.BOND in picks),
                                        following, frozenset(scope), frozenset((*picks, *previous_picks))))
            prior_by_route[key] = picks
        previous_weak = weak
    return models


def _stamp(path):
    wal = market_service.file_stamp(path.with_name(path.name + "-wal"))
    # A read-only connection can create an empty SQLite WAL sidecar. It adds no data.
    return market_service.file_stamp(path), wal if wal and wal[1] else None


def load_market(settings):
    shadow_path = settings.database
    observer_path = settings.shadow_dir / observer.FOLDER / observer.DB_NAME
    with MARKET_LOCK:
        return _load_market(settings, _stamp(shadow_path), _stamp(observer_path),
                            market_service.directory_stamps(observer_path.parent / "xasset_quotes" / "sessions", suffix=".json"))


@lru_cache(maxsize=1)
def _load_market(settings, _shadow_stamp, _observer_stamp, _quotes_stamp):
    models, sessions, view = {}, [], None
    try:
        sessions, official = read_shadow(settings)
        calendar = observer.combined_calendar(p["calendar"]["sessions"] for _, p, _ in sessions)
        models.update(shadow_models(settings, sessions, official, calendar))
    except SOURCE_ERRORS:
        calendar = []
        models.update({key: Model(key, [], {}, "影子账本缺失或无法读取")
                       for key, info in CATALOG.items() if info[1] == SHADOW})
    try:
        models.update(observer_models(settings, sessions, calendar))
    except SOURCE_ERRORS:
        models.update({key: Model(key, [], {}, "三柱观察账本或本地行情缺失，请先刷新 Phase 15 观察盘")
                       for key in observer.ROUTES})
    days = [d for d, _, _ in sessions]
    benchmark = {d: float(p["index_quote"]["row"]["close"]) for d, p, _ in sessions}
    if days:
        try:
            view = market_service.market_view(settings)
        except SOURCE_ERRORS:
            for model in models.values():
                model.reason = "本地签发行情无法读取，暂不能模拟成交"
    return Market(days, models, {}, benchmark, view)
