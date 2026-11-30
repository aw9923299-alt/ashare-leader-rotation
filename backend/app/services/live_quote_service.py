"""Allowlisted public quote reads and in-memory estimates over frozen close balances."""
from datetime import datetime, time, timedelta
from decimal import Decimal
import json
import math
import re
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from research.pit.forward_session import CN
from tushare_client import NoRedirect

from ..config import TEN_MINUTE_LIVE_QUOTES_SEC
from ..db import read_snapshot
from .market_service import market_view
from .observer_service import latest_lines, read_observer
from .shadow_service import ticket_rows
from .wallet_service import WALLET_LOCK, cents, wallet_path

PROVIDERS = {
    "tencent_https": ("qt.gtimg.cn", "/q=", "https://gu.qq.com/"),
    "sina_https": ("hq.sinajs.cn", "/list=", "https://finance.sina.com.cn/"),
}
INDEX = "000300.SH"
MAX_CODES = 30
CODE = re.compile(r"([0-9]{6})\.(SH|SZ)")
LINE = re.compile(r'(?:v_|var\s+hq_str_)((?:sh|sz)\d{6})="([^"\r\n]*)";?')
TRADING = ((time(9, 15), time(11, 35)), (time(12, 55), time(15, 5)))


def enabled(settings):
    return settings.live_quotes_enabled and not settings.api_read_only and settings.live_quotes_provider in PROVIDERS


def provider_url(provider, symbols):
    host, prefix, _ = PROVIDERS[provider]
    return f"https://{host}{prefix}" + ",".join(symbols)


def validate_url(url):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc not in {item[0] for item in PROVIDERS.values()}
            or parts.query or parts.fragment):
        raise ValueError("Quote URL outside the allowlist")
    prefix = next(p for host, p, _ in PROVIDERS.values() if parts.netloc == host)
    symbols = parts.path[len(prefix):].split(",")
    if (not parts.path.startswith(prefix) or not 0 < len(symbols) <= MAX_CODES
            or not all(re.fullmatch(r"(?:sh|sz)\d{6}", symbol) for symbol in symbols)):
        raise ValueError("Quote request has invalid symbols")


def fetch_https(url, headers):
    validate_url(url)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(Request(url, headers=headers), timeout=5) as response:
        payload = response.read(128 * 1024 + 1)
    if len(payload) > 128 * 1024:
        raise ValueError("Oversize quote response")
    return payload


def positive(text):
    try:
        value = float(text)
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def parse_snapshot(raw, provider, requested, stamp):
    text = raw.decode("gb18030", errors="replace")
    result = {}
    for symbol, payload in LINE.findall(text):
        if symbol not in requested:
            continue
        field = payload.split("~" if provider == "tencent_https" else ",")
        try:
            if provider == "tencent_https":
                last, previous, bid, ask = map(positive, (field[3], field[4], field[9], field[19]))
                quoted = datetime.strptime(field[30], "%Y%m%d%H%M%S").replace(tzinfo=CN)
            else:
                last, previous, bid, ask = map(positive, (field[3], field[2], field[6], field[7]))
                quoted = datetime.fromisoformat(field[30] + "T" + field[31]).replace(tzinfo=CN)
        except (IndexError, ValueError):
            continue
        if (last is None or previous is None or quoted.date() != stamp.date()
                or not -timedelta(minutes=1) <= stamp - quoted <= timedelta(minutes=5)):
            continue
        if symbol not in result or quoted > result[symbol]["quoted_at_cn"]:
            result[symbol] = dict(code=requested[symbol], last_rmb=last, previous_close_rmb=previous,
                                  best_bid_rmb=bid, best_ask_rmb=ask, change_pct=100 * (last / previous - 1),
                                  quoted_at_cn=quoted)
    return {row["code"]: row for row in result.values()}


def estimate(account, quotes):
    if account is None:
        return None
    holdings = account["holdings"]
    quoted = [row for row in holdings if row["code"] in quotes]
    if holdings and not quoted:
        return None
    change = sum(cents(Decimal(str(quotes[row["code"]]["last_rmb"])) * Decimal(str(row["shares"])))
                 - row["market_value_cents"] for row in quoted)
    prior = account["nav_cents"]
    return dict(is_intraday_estimate=True, nav_rmb=(prior + change)/100, previous_nav_rmb=prior/100,
                pnl_rmb=change/100, pnl_pct=100*change/prior if prior else None,
                quoted_holdings=len(quoted), total_holdings=len(holdings))


class LiveQuoteService:
    def __init__(self, settings, *, transport=None, clock=None, timer=None):
        self.settings = settings
        self.transport = transport or fetch_https
        self.real_transport = transport is None
        self.clock = clock or (lambda: datetime.now(CN))
        self.timer = timer or monotonic
        self.lock = Lock()
        self.cache_key = None
        self.expiry = 0.
        self.quotes = {}
        self.updated = None
        self.failure = None
        self.calls = 0

    def close_state(self):
        with read_snapshot(self.settings.database) as db:
            latest = db.execute("SELECT day,parts FROM sessions ORDER BY day DESC LIMIT 1").fetchone()
        if latest is None:
            return None, []
        return latest["day"], json.loads(latest["parts"])["calendar"]["sessions"]

    def instruments(self, day, capital):
        settings = self.settings
        capital = int(capital)
        accounts = {}
        holdings = []
        with read_snapshot(settings.database) as db:
            for r in db.execute("SELECT * FROM daily WHERE day=? AND capital=? AND account IN ('E4M','DEF50')", (day, capital)):
                positions = [dict(row) for row in db.execute("""SELECT code,shares,market_value_cents FROM holdings
                              WHERE day=? AND account=? AND capital=? ORDER BY asset,code""", (day, r["account"], capital))]
                assert r["nav_cents"] == r["cash_cents"] + r["receivable_cents"] + sum(p["market_value_cents"] for p in positions)
                accounts[r["account"]] = dict(nav_cents=r["nav_cents"], holdings=positions)
                holdings.extend(p["code"] for p in positions)
            holdings.extend(r[0] for r in db.execute("""SELECT DISTINCT code FROM holdings WHERE day=?
                             AND account IN ('E4M','DEF50','V5','C3') ORDER BY code""", (day,)))
        try:
            tickets = [r["code"] for r in ticket_rows(settings) if r["state"] == "PROXY_ORDER" and r.get("as_of") == day]
        except FileNotFoundError:
            tickets = []
        observer_codes = []
        for tier in (450000, 2000000):
            lines, _, _ = read_observer(settings, lambda db: latest_lines(db, tier), ({}, {}, {}))
            observer_codes.extend(r["code"] for r in json.loads(lines.get("E4M_INDCAP1", {}).get("holdings", "[]")))
        view = market_view(settings)
        i = view.dates.index(day)
        ranks, _, _ = view.ranks(i)
        wallet_codes = []
        path = wallet_path(settings)
        if path.is_file():
            with WALLET_LOCK, read_snapshot(path) as wallet:
                row = wallet.execute("SELECT day, cash_cents FROM snapshots ORDER BY day DESC LIMIT 1").fetchone()
                if row:
                    portfolio = []
                    for code, shares in wallet.execute("SELECT code,shares FROM positions WHERE day=? ORDER BY code", (row["day"],)):
                        wallet_codes.append(code)
                        if code in view.cols or code in view.fund_cols:
                            mark, _ = view.price(code, i)
                            if mark is not None:
                                portfolio.append(dict(code=code, shares=shares, market_value_cents=cents(mark * shares)))
                    if len(portfolio) == len(wallet_codes):
                        accounts["wallet"] = dict(holdings=portfolio,
                                                  nav_cents=row["cash_cents"] + sum(p["market_value_cents"] for p in portfolio))
        priority = (INDEX, *view.xmanifest["verified_sidecar_codes"], *holdings, *tickets, *view.funds,
                    *observer_codes, *wallet_codes, *list(ranks)[:10])
        codes = [c for c in dict.fromkeys(priority) if c and CODE.fullmatch(c)][:MAX_CODES]
        return codes, accounts

    def snapshot(self, capital):
        with self.lock:
            return self._snapshot(capital)

    def _snapshot(self, capital):
        provider = self.settings.live_quotes_provider
        result = dict(status="disabled", provider=provider, quotes=[], updated_at_cn=self.updated,
                      as_of_session=None, market_http_requests=self.calls, reason=None,
                      e4m_intraday=None, def50_intraday=None, wallet_intraday=None, is_intraday_estimate=True)
        if not enabled(self.settings):
            return result
        try:
            day, calendar = self.close_state()
            now = self.clock().astimezone(CN)
            today = now.date().isoformat()
            result["as_of_session"] = day
            if today not in calendar or not any(start <= now.time() <= end for start, end in TRADING):
                return dict(result, status="market_closed")
            index = calendar.index(today)
            if not day or index == 0 or day != calendar[index-1]:
                return dict(result, status="degraded", reason="上一交易日账本尚未就绪")
            codes, accounts = self.instruments(day, capital)
            requested = {code[-2:].lower() + code[:6]: code for code in codes}
            # The ten-minute worker is clock-aligned, so page reads cannot delay its next refresh.
            interval = self.settings.live_quotes_interval_sec
            slot = int(now.timestamp()) // interval if interval == TEN_MINUTE_LIVE_QUOTES_SEC else None
            key = (today, day, provider, slot)
            if key != self.cache_key or (slot is None and self.timer() >= self.expiry):
                self.cache_key = key
                self.expiry = self.timer() + interval
                self.quotes, self.failure = {}, None
                try:
                    url = provider_url(provider, requested)
                    validate_url(url)
                    if self.real_transport:
                        self.calls += 1
                    payload = self.transport(url, {"User-Agent": "Mozilla/5.0", "Referer": PROVIDERS[provider][2]})
                    self.quotes = parse_snapshot(payload, provider, requested, self.clock().astimezone(CN))
                    if self.quotes:
                        self.updated = self.clock().astimezone(CN)
                    else:
                        self.failure = "行情回包缺少有效的当日价格"
                except Exception:
                    self.failure = "行情源暂不可用，等待下一次刷新"
            if self.failure:
                return dict(result, status="degraded", reason=self.failure, market_http_requests=self.calls)
            return dict(result, status="live", quotes=list(self.quotes.values()), updated_at_cn=self.updated,
                        e4m_intraday=estimate(accounts.get("E4M"), self.quotes),
                        def50_intraday=estimate(accounts.get("DEF50"), self.quotes),
                        wallet_intraday=estimate(accounts.get("wallet"), self.quotes), market_http_requests=self.calls)
        except Exception:
            return dict(result, status="degraded", reason="本地估值输入暂不可用", market_http_requests=self.calls)
