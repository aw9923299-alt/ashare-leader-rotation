from collections import defaultdict
from datetime import datetime, time
import json

from research.pit import forward_session as fs, multi_shadow_ledger as ledger
from scripts.run_phase5a_multi_shadow import next_signals, proxy_parts

from ..db import read_snapshot
from . import observer_service, shadow_service


def china_now():
    return datetime.now(fs.CN)


def proxy_count(settings, db, latest, next_open, capital):
    if not next_open:
        return 0
    live_day = latest["day"]
    if capital == 450000:
        try:
            tickets = [row for row in shadow_service.ticket_rows(settings)
                       if row["account"] == "E4M" and row.get("as_of") == live_day
                       and row["opening_day"] == next_open]
        except FileNotFoundError:
            tickets = []
        if tickets:
            return sum(row["state"] == "PROXY_ORDER" for row in tickets)
    signals = json.loads(latest["signals"])
    if not (signals.get("defense_due") or signals.get("attack_due") or signals["m200"].get("flip")):
        return 0
    entries = [(row["day"], json.loads(row["parts"])) for row in
               db.execute("SELECT day,parts FROM sessions ORDER BY day")]
    entries.append((next_open, proxy_parts(live_day, next_open, entries[-1][1])))
    market = ledger.Market(ledger.Snapshot(), fs.FREEZE, entries)
    books, attack = market.books(capital, include_v5=True)
    return len(ledger.fills_for(market, ledger.E4M, books[ledger.E4M], attack[ledger.E4M], next_open))


def action(calendar, day, clock, pending):
    today = clock.date().isoformat()
    signal = next_signals(calendar, day or "") if day else {}
    expected = [session for session in calendar if session <= today and
                (session < today or clock.time() >= time(18, 30))]
    next_open = next((session for session in calendar if day and session > day), None)
    if day and pending and next_open and next_open >= today and (next_open > today or clock.time() < time(9, 25)):
        opening = "今日" if next_open == today else f"{next_open[5:]}（下一交易日）"
        return "ACTION_REQUIRED", f"{opening} 9:25 开盘有 {pending} 笔影子调仓指令，请核对买卖明细。"
    if not day or not calendar or (expected and day < expected[-1]):
        return "DATA_PENDING", "行情或账本仍在更新，请等最新入账后再核对指令。"
    if today in (signal.get("weekly_defense"), signal.get("month_end_etf")):
        names = "周度和月末 ETF" if signal.get("weekly_defense") == signal.get("month_end_etf") else (
            "周度" if signal.get("weekly_defense") == today else "月末 ETF")
        return "SIGNAL_TONIGHT", f"今天（{today[5:]}）收盘后生成{names}信号，预计 18:30 更新。"
    return "HOLD_STEADY", "今日暂无待执行的开盘指令，安心持有。"


def daily_brief(settings, capital, clock):
    if clock.tzinfo is not None:
        clock = clock.astimezone(fs.CN)
    with read_snapshot(settings.database) as db:
        latest = db.execute("SELECT day,signals,parts FROM sessions ORDER BY day DESC LIMIT 1").fetchone()
        day = latest["day"] if latest else None
        calendar = json.loads(latest["parts"])["calendar"]["sessions"] if latest else []
        signals = next_signals(calendar, day) if day else {}
        next_open = next((session for session in calendar if session > day), None) if day else None
        actionable = next_open and next_open >= clock.date().isoformat() and (
            next_open > clock.date().isoformat() or clock.time() < time(9, 25))
        pending = proxy_count(settings, db, latest, next_open, capital) if actionable else 0
        holding_rows = observer_service.flagship(db, day, capital)
        point = next((r for r in reversed(shadow_service.curve_rows(db, capital))
                      if r["account"] == "E4M"), None)
        m200 = json.loads(latest["signals"]).get("m200") if latest else None
    stock_rows = [row for row in holding_rows if row["asset"] == "stock"]
    groups = defaultdict(list)
    for row in stock_rows:
        if row["industry"]:
            groups[row["industry"]].append(row["code"])
    concentrated = [dict(industry=industry, count=len(codes), codes=codes)
                    for industry, codes in sorted(groups.items()) if len(codes) >= 2]
    level, headline = action(calendar, day, clock, pending)
    weekly = signals.get("weekly_defense") or "待日历确认"
    month_end = signals.get("month_end_etf") or "待日历确认"
    holdings = f"当前主力持有 {len(stock_rows)} 只股票"
    if stock_rows:
        holdings += f"（{'、'.join(row['name'] or row['code'] for row in stock_rows)}）"
    if concentrated:
        holdings += "。其中" + "、".join(f"{row['industry']}占 {row['count']} 只" for row in concentrated) + "，持仓偏集中"
    strength = "大盘状态等待最新账本。"
    if m200:
        deviation = m200["deviation_pct"]
        direction = f"{'低于' if deviation < 0 else '高于'} 200 日线 {abs(deviation):.2f}%" if deviation else "位于 200 日线"
        strength = (f"大盘{'弱市' if m200['state'] == 'weak' else '强市'}（沪深 300 {direction}），"
                    f"ETF 进攻仓位上限{'自动减半至' if m200['state'] == 'weak' else '为'} {m200['attack_cap_pct']:.0f}%。")
    cash = "闲置现金等待最新账本。"
    if point:
        cash = f"闲置现金 ¥{point['cash_cents'] / 100:,.0f}（{point['cash_pct']:.2f}%）。"
        if point["cash_cents"]:
            cash += "预留开盘买单资金后，可考虑场内货基 511880 或国债逆回购。研究按年化 1.5% 估算现金收益，可抵多少红利税取决于实际收益和持有期。"
    bullets = [
        dict(tag="信号节奏", tone="neutral", text=f"下一次周度防御信号 {weekly}，月末 ETF 信号 {month_end}，均预计当日 18:30 更新。"),
        dict(tag="主力持仓", tone="warning" if concentrated else "neutral", text=f"{holdings}。" if point else "持仓等待最新账本。"),
        dict(tag="大盘强弱", tone="neutral", text=strength),
        dict(tag="闲置现金", tone="neutral", text=cash),
    ]
    fields = ("nav_cents", "return_pct", "drawdown_pct", "cash_cents", "cash_pct")
    summary = (dict({key: point[key] for key in fields}, holdings_count=len(stock_rows),
                    concentrated_industries=concentrated) if point else None)
    return dict(as_of_session=day, today_cn=clock.date(), action_level=level, headline=headline, bullets=bullets,
                e4m_summary=summary, pending_orders_count=pending,
                observer_tip=observer_service.tip(settings, capital, day))
