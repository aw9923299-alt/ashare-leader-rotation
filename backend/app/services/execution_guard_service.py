"""Ephemeral intraday estimates for the workbench's active equity orders."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import json
from math import isfinite
from sqlite3 import Error as SQLiteError
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from tushare_client import NoRedirect

from . import live_quote_service as l1
from .shadow_service import ticket_rows
from .wallet_service import latest_snapshots, list_trade_plans

MINUTE_HOST = "push2his.eastmoney.com"
MINUTE_PATH = "/api/qt/stock/kline/get"
MAX_BYTES = 128 * 1024
TTL = 30
CENT = Decimal("0.01")
BAR_WINDOWS = ((time(9, 35), time(11, 30)), (time(13, 5), time(15)))
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "*/*"}


def minute_url(symbol, day):
    code, exchange = l1.CODE.fullmatch(symbol).groups()
    return f"https://{MINUTE_HOST}{MINUTE_PATH}?" + urlencode({
        "secid": f"{int(exchange == 'SH')}.{code}", "klt": 5, "fqt": 0,
        "beg": day.replace("-", ""), "end": day.replace("-", ""), "lmt": 50,
        "fields1": "f57,f58", "fields2": "f51,f52,f53,f54,f55,f56,f57",
    })


def validate_minute_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != MINUTE_HOST
            or parsed.path != MINUTE_PATH or parsed.fragment):
        raise ValueError("Minute URL outside the allowlist")
    q = parse_qs(parsed.query, strict_parsing=True)
    try:
        security, = q["secid"]
        start, = q["beg"]
        day = datetime.strptime(start, "%Y%m%d").date().isoformat()
    except (KeyError, ValueError) as exc:
        raise ValueError("Invalid minute URL") from exc
    market, separator, code = security.partition(".")
    if (not separator or market not in {"0", "1"} or not l1.CODE.fullmatch(code + ".SH")
            or url != minute_url(code + (".SH" if market == "1" else ".SZ"), day)):
        raise ValueError("Invalid minute URL")


def fetch_minutes(url, headers):
    validate_minute_url(url)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(Request(url, headers=headers), timeout=5) as response:
        payload = response.read(MAX_BYTES + 1)
    if len(payload) > MAX_BYTES:
        raise ValueError("Oversize minute response")
    return payload


def vwap_from_minutes(raw, symbol, through):
    if len(raw) > MAX_BYTES:
        raise ValueError("Oversize minute response")
    data = json.loads(raw)["data"]
    if not data or data["code"] != symbol[:6]:
        return None
    bars = {}
    for record in data["klines"]:
        stamp, opening, close, high, low, volume, amount = record.split(",")
        stamp = datetime.fromisoformat(stamp).replace(tzinfo=l1.CN)
        if (stamp.date() != through.date() or stamp > through or stamp.minute % 5
                or stamp.second or stamp.microsecond
                or not any(start <= stamp.time() <= end for start, end in BAR_WINDOWS)):
            continue
        o, c, h, lo, vol, turnover = map(l1.positive, (opening, close, high, low, volume, amount))
        if vol is None and turnover is None and Decimal(volume) == Decimal(amount) == 0:
            continue
        if None in (o, c, h, lo, vol, turnover) or not lo <= min(o, c) <= max(o, c) <= h:
            raise ValueError("Invalid completed minute bar")
        # Eastmoney sends volume in 100-share lots and actual turnover in yuan.
        mean = turnover / (100 * vol)
        if not lo * .995 <= mean <= h * 1.005 or stamp in bars:
            raise ValueError("Unreconciled minute amount or duplicate bar")
        bars[stamp] = (turnover, 100 * vol)
    if not bars:
        return None
    vwap = sum(row[0] for row in bars.values()) / sum(row[1] for row in bars.values())
    return vwap if isfinite(vwap) and vwap > 0 else None


def quote_details(raw, provider, requested, stamp):
    quotes = {code: row for code, row in l1.parse_snapshot(raw, provider, requested, stamp).items()
              if all(.001 <= row[key] <= 10_000_000 for key in ("last_rmb", "previous_close_rmb"))}
    for ticker, payload in l1.LINE.findall(raw.decode("gb18030", errors="replace")):
        symbol = requested.get(ticker)
        if symbol is None:
            continue
        fields = payload.split("~" if provider == "tencent_https" else ",")
        try:
            if provider == "tencent_https":
                timestamp = datetime.strptime(fields[30], "%Y%m%d%H%M%S").replace(tzinfo=l1.CN)
                opening = l1.positive(fields[5])
                limit_up = l1.positive(fields[47]) if len(fields) > 48 else None
                limit_down = l1.positive(fields[48]) if len(fields) > 48 else None
                suspended = "停牌" in fields[1]
            else:
                timestamp = datetime.fromisoformat(fields[30] + "T" + fields[31]).replace(tzinfo=l1.CN)
                opening, limit_up, limit_down = l1.positive(fields[1]), None, None
                suspended = len(fields) > 32 and fields[32].strip() == "03"
        except (IndexError, ValueError):
            continue
        if not timedelta(0) <= stamp - timestamp <= timedelta(minutes=5):
            continue
        quote = quotes.get(symbol)
        if quote is None and suspended:
            quote = quotes[symbol] = dict(quoted_at_cn=timestamp)
        if quote and timestamp == quote["quoted_at_cn"]:
            quote.update(opening=opening, limit_up=limit_up, limit_down=limit_down, suspended=suspended)
    return {symbol: quote for symbol, quote in quotes.items() if "suspended" in quote}


def targets(settings, ledger_day, today):
    by_symbol = {}

    def add(symbol, side, is_etf=None):
        if not symbol or not l1.CODE.fullmatch(symbol) or side not in ("BUY", "SELL", "HOLD"):
            return
        if symbol not in by_symbol and len(by_symbol) >= l1.MAX_CODES:
            return
        by_symbol.setdefault(symbol, {})[side] = is_etf if is_etf is not None else symbol.startswith(("15", "16", "5"))

    for plan in list_trade_plans(settings, "cn_equity"):
        if plan["status"] in ("pending", "checked"):
            add(plan["symbol"], plan["side"], plan["asset_class"] == "cn_etf")
    try:
        tickets = ticket_rows(settings)
    except FileNotFoundError:
        tickets = []
    for row in tickets:
        if row["state"] == "PROXY_ORDER" and row["as_of"] == ledger_day and (row.get("opening_day") or "") >= today:
            add(row["code"], (row["side"] or "").upper(), row.get("asset") == "etf")
    for position in latest_snapshots(settings)[1]:
        if position["code"] not in by_symbol:
            add(position["code"], "HOLD")
    return by_symbol


def change(value, base):
    return 100 * (value / base - 1) if value and base else None


def limit_bounds(side, bid, ask, vwap, down, up, is_etf):
    step = Decimal("0.001") if is_etf else CENT
    bid, ask, vwap = (Decimal(str(n)) for n in (bid, ask, vwap))
    if side == "BUY":
        anchor = min(bid + CENT, vwap, ask)
        anchor = min(anchor, Decimal(str(up))) if up else anchor
        high = anchor.quantize(step, rounding=ROUND_FLOOR)
        low = max(Decimal(str(down)) if down else step, high - step)
    else:
        anchor = max(ask - CENT, vwap, bid)
        anchor = max(anchor, Decimal(str(down))) if down else anchor
        low = anchor.quantize(step, rounding=ROUND_CEILING)
        high = min(Decimal(str(up)) if up else low + step, low + step)
    return (float(low), float(high)) if 0 < low <= high else (None, None)


def assess(symbol, side, quote, vwap, is_etf=False):
    last, prev = quote.get("last_rmb"), quote.get("previous_close_rmb")
    bid, ask = quote.get("best_bid_rmb"), quote.get("best_ask_rmb")
    up, down = quote.get("limit_up"), quote.get("limit_down")
    if up and down and not (down < up and (not last or down <= last <= up)):
        up = down = None
    up_distance = 100 * (up - last) / up if up and last and last <= up else None
    down_distance = 100 * (last - down) / down if down and last and last >= down else None
    gap = change(quote.get("opening"), prev)
    bias = change(last, vwap)
    two_sided = bool(bid and ask and bid < ask)
    result = dict(symbol=symbol, side=side, last_price=last, prev_close=prev,
                  open_gap_pct=gap, intraday_vwap=vwap, vwap_bias_pct=bias,
                  bid1=bid, ask1=ask, spread_bp=round(10000 * (ask - bid) / ((ask + bid) / 2), 2) if two_sided else None,
                  tick_impact_bp=round(100 / last, 2) if last else None,
                  limit_up_distance_pct=up_distance, recommended_limit_low=None, recommended_limit_high=None,
                  guard_level="UNAVAILABLE", advice_text="盘口或已完成的 5 分钟成交数据不足，暂缓给出限价。")
    if quote.get("suspended") or any(d is not None and d <= .5 for d in (up_distance, down_distance)):
        result.update(guard_level="LIMIT_LOCKED", advice_text="临近涨跌停或流动性冻结，谨慎挂单。")
    elif side == "BUY" and ((gap is not None and round(gap, 10) >= 3) or
                            (bias is not None and round(bias, 10) >= 1.8)):
        result.update(guard_level="CHASE_WARN",
                      advice_text="短线急拉偏离日内均价，建议等待 10:00 后回踩 VWAP 附近分批挂限价单，避免追高。")
    elif side in ("BUY", "SELL") and two_sided and vwap and last:
        low, high = limit_bounds(side, bid, ask, vwap, down, up, is_etf)
        if low is not None:
            result.update(guard_level="LIMIT_OPTIMAL", advice_text="参考 VWAP 与买卖一档挂限价单。",
                          recommended_limit_low=low, recommended_limit_high=high)
    return result


class ExecutionGuard:
    def __init__(self, settings, *, quote_transport=None, minute_transport=None,
                 clock=None, timer=None, close_state=None, instruments=None):
        self.settings = settings
        self.quote_transport = quote_transport or l1.fetch_https
        self.minute_transport = minute_transport or fetch_minutes
        self.real_quote = quote_transport is None
        self.real_minute = minute_transport is None
        self.clock = clock or (lambda: datetime.now(l1.CN))
        self.timer = timer or monotonic
        self.close_state = close_state or l1.LiveQuoteService(settings).close_state
        self.instruments = instruments or targets
        self.lock = Lock()
        self.cache_key = None
        self.expiry = 0
        self.cache = None

    def snapshot(self):
        base = dict(status="disabled", market_http_requests=0, is_intraday_estimate=True, items=[])
        if not l1.enabled(self.settings):
            return base
        now = self.clock().astimezone(l1.CN)
        today = now.date().isoformat()
        if now.weekday() >= 5 or not any(start <= now.time() <= end for start, end in l1.TRADING):
            return dict(base, status="market_closed")
        try:
            day, calendar = self.close_state()
            if today not in calendar:
                status = "market_closed" if calendar and calendar[0] <= today <= calendar[-1] else "degraded"
                return dict(base, status=status)
            instruments = self.instruments(self.settings, day, today)
        except (OSError, ValueError, LookupError, SQLiteError):
            return dict(base, status="degraded")
        if not instruments:
            return dict(base, status="live", as_of=now)
        key = (today, tuple((symbol, tuple(sides.items())) for symbol, sides in instruments.items()))
        with self.lock:
            if key == self.cache_key and self.timer() < self.expiry:
                return dict(self.cache, market_http_requests=0)
            result = self.refresh(now, instruments)
            self.cache, self.cache_key, self.expiry = result, key, self.timer() + TTL
            return result

    def refresh(self, now, instruments):
        provider = self.settings.live_quotes_provider
        requested = {symbol[-2:].lower() + symbol[:6]: symbol for symbol in instruments}
        url = l1.provider_url(provider, requested)
        l1.validate_url(url)
        count = int(self.real_quote)
        try:
            raw = self.quote_transport(url, {**HEADERS, "Referer": l1.PROVIDERS[provider][2]})
            if len(raw) > MAX_BYTES:
                raise ValueError("Oversize quote response")
            quotes = quote_details(raw, provider, requested, self.clock().astimezone(l1.CN))
        except (OSError, ValueError):
            quotes = {}

        def load_vwap(symbol):
            quote = quotes[symbol]
            if quote["suspended"] or quote["quoted_at_cn"].time() < BAR_WINDOWS[0][0]:
                return symbol, None, 0
            url = minute_url(symbol, now.date().isoformat())
            validate_minute_url(url)
            try:
                payload = self.minute_transport(url, HEADERS)
                return symbol, vwap_from_minutes(payload, symbol, quote["quoted_at_cn"]), int(self.real_minute)
            except (OSError, ValueError, KeyError, TypeError, InvalidOperation):
                return symbol, None, int(self.real_minute)

        vwaps = {}
        if quotes:
            with ThreadPoolExecutor(max_workers=8) as pool:
                for symbol, value, calls in pool.map(load_vwap, quotes):
                    vwaps[symbol] = value
                    count += calls
        items = [assess(symbol, side, quotes.get(symbol, {}), vwaps.get(symbol), is_etf)
                 for symbol, sides in instruments.items() for side, is_etf in sides.items()]
        status = "live" if any(row["guard_level"] != "UNAVAILABLE" or row["intraday_vwap"] is not None
                               for row in items) else "degraded"
        return dict(status=status, as_of=now, items=items, market_http_requests=count, is_intraday_estimate=True)
