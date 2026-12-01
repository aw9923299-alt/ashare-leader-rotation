"""Explicit SIP REST and S3 transports. No network access at import time."""
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import hmac
import json
from math import isfinite
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, build_opener

from research.lake.catalog import literal
from research.lake.phase21_storage import day
from research.lake.us_equity_schema import NY, minute, symbol_code
from tushare_client import NoRedirect


class ProviderError(RuntimeError):
    pass


class Http:
    def __init__(self, transport=None):
        self.transport = transport or build_opener(NoRedirect()).open
        self.requests = 0

    def get(self, url, headers, *, file=None):
        self.requests += 1
        try:
            with self.transport(Request(url, headers=headers), timeout=90) as response:
                if file is not None:
                    with file.open("wb") as output:
                        shutil.copyfileobj(response, output)
                    return None
                return json.load(response)
        except HTTPError as exc:
            raise ProviderError(f"Provider HTTP {exc.code}") from None
        except (ValueError, URLError, OSError):
            raise ProviderError("Provider response or transport failed") from None


def url_for(host, path, params):
    return f"https://{host}{path}?{urlencode(params)}"


def windows(start, end, size):
    while start <= end:
        last = min(start+timedelta(days=size-1),end)
        yield start,last
        start = last+timedelta(days=1)


def utc_stamp(value,milliseconds=False):
    return datetime.fromtimestamp(int(value)/(1000 if milliseconds else 1),timezone.utc)


def positive(value, *, zero=False):
    result = float(value)
    if not isfinite(result) or result < 0 or not zero and result==0:
        raise ValueError("Invalid corporate action numeric value")
    return result


def action(raw, type_, source, *, is_split):
    symbol = symbol_code(raw.get("symbol") or raw["ticker"])
    ex = day(raw.get("ex_date") or raw.get("execution_date") or raw["effective_date"])
    identity = str(raw["id"])
    if not identity or len(identity)>160:
        raise ValueError("Invalid corporate action event ID")
    result = dict(event_id=f"{source}:{identity}",symbol=symbol,ex_date=ex,source=source)
    if is_split:
        return result | dict(split_from=positive(raw.get("split_from") or raw.get("old_rate") or raw["from_rate"]),
                             split_to=positive(raw.get("split_to") or raw.get("new_rate") or raw["to_rate"]),
                             adj_type=raw.get("adjustment_type",type_))
    amount = raw.get("cash_amount")
    if amount is None and source=="alpaca":
        amount = raw.get("rate",raw.get("cash"))
    currency = raw.get("currency","USD")
    if currency!="USD":
        raise ValueError("USD corporate action required")
    return result | dict(cash_amount=positive(amount,zero=True),div_type=raw.get("distribution_type",type_),
                         currency=currency)


class Alpaca:
    name = "alpaca"
    host = "data.alpaca.markets"

    def __init__(self,key,secret,*,http=None):
        if not key or not secret:
            raise ProviderError("Missing ALPACA_API_KEY or ALPACA_API_SECRET")
        self.http = http or Http()
        self.headers = {"APCA-API-KEY-ID":key,"APCA-API-SECRET-KEY":secret}

    def _pages(self,path,params):
        seen = set()
        while True:
            payload = self.http.get(url_for(self.host,path,params),self.headers)
            yield payload
            page = payload.get("next_page_token")
            if not page:
                return
            if page in seen:
                raise ProviderError("Alpaca pagination token repeated")
            seen.add(page)
            params = params | {"page_token":page}

    def minutes(self,symbols,start,end,conn=None,*,flat=False):
        for left,right in windows(start,end,7):
            params = dict(symbols=",".join(symbols),timeframe="1Min",start=datetime.combine(left,time(),NY).isoformat(),
                          end=datetime.combine(right+timedelta(days=1),time(),NY).isoformat(),limit=10000,
                          adjustment="raw",feed="sip")
            rows = []
            for frame in self._pages("/v2/stocks/bars",params):
                for code, bars in (frame.get("bars") or {}).items():
                    if code not in symbols:
                        raise ProviderError("Unexpected Alpaca symbol")
                    for bar in bars:
                        row = minute(code,bar["t"],bar["n"],self.name,
                                     bar["o"],bar["h"],bar["l"],bar["c"],bar["v"],bar.get("vw"))
                        if left<=row["trading_date"]<=right:
                            rows.append(row)
            yield rows

    def actions(self,symbols,start,end):
        types = {"cash_dividends": False,"forward_splits": True,"reverse_splits": True}
        params = dict(symbols=",".join(symbols),start=str(start),end=str(end),
                      types="cash_dividend,forward_split,reverse_split",limit=1000)
        for frame in self._pages("/v1/corporate-actions",params):
            events = frame.get("corporate_actions")
            if not isinstance(events,dict):
                raise ProviderError("Unrecognized Alpaca corporate action envelope")
            for kind,is_split in types.items():
                for row in events.get(kind,[]):
                    normalized = action(row,kind,self.name,is_split=is_split)
                    if normalized["symbol"] in symbols and start<=normalized["ex_date"]<=end:
                        yield is_split, normalized


class Massive:
    name = "massive"
    host = "api.massive.com"

    def __init__(self,key,s3_key="",s3_secret="",*,http=None):
        if not key:
            raise ProviderError("Missing MASSIVE_API_KEY for REST or corporate actions")
        self.http = http or Http()
        self.headers = {"Authorization":f"Bearer {key}"}
        self.s3 = (s3_key,s3_secret)

    def _pages(self,path,params):
        url = url_for(self.host,path,params)
        seen = set()
        while url:
            if url in seen:
                raise ProviderError("Massive pagination cursor repeated")
            seen.add(url)
            frame = self.http.get(url,self.headers)
            if frame.get("status") not in ("OK","DELAYED"):
                raise ProviderError("Massive denied data or returned an unknown status")
            yield from frame.get("results") or []
            next_url = frame.get("next_url")
            url = None
            if next_url:
                parsed = urlsplit(next_url)
                if (parsed.scheme!="https" or parsed.netloc not in {self.host,"api.polygon.io"}
                        or parsed.path!=path or parsed.fragment):
                    raise ProviderError("Untrusted Massive cursor endpoint")
                pairs = [(k,v) for k,v in parse_qsl(parsed.query) if k.lower()!="apikey" and k!="adjusted"]
                if "adjusted" in params:
                    pairs.append(("adjusted",params["adjusted"]))
                url = urlunsplit(("https",self.host,path,urlencode(pairs),""))

    def minutes(self,symbols,start,end,conn=None,*,flat=False):
        if flat:
            if not all(self.s3):
                raise ProviderError("Missing Massive Flat Files S3 credentials")
            yield from self._flat_files(conn,symbols,start,end)
            return
        for left,right in windows(start,end,14):
            rows = []
            for code in symbols:
                path = f"/v2/aggs/ticker/{quote(code,safe='')}/range/1/minute/{left}/{right}"
                for bar in self._pages(path,dict(adjusted="false",limit=50000,sort="asc")):
                    row = minute(code,utc_stamp(bar["t"],milliseconds=True),bar["n"],self.name,
                                 bar["o"],bar["h"],bar["l"],bar["c"],bar["v"],bar.get("vw"))
                    if left<=row["trading_date"]<=right:
                        rows.append(row)
            yield rows

    def actions(self,symbols,start,end):
        for code in symbols:
            for kind,is_split,bound in (("splits",True,"execution_date"),("dividends",False,"ex_dividend_date")):
                for row in self._pages(f"/stocks/v1/{kind}",
                                       {"ticker":code,f"{bound}.gte":str(start),f"{bound}.lte":str(end),"limit":1000}):
                    if not is_split and "ex_dividend_date" in row:
                        row = row | {"ex_date":row["ex_dividend_date"]}
                    normalized = action(row,kind,self.name,is_split=is_split)
                    if normalized["symbol"]!=code or not start<=normalized["ex_date"]<=end:
                        raise ProviderError("Massive corporate action outside requested coverage")
                    yield is_split, normalized

    def _flat_files(self,conn,symbols,start,end):
        for current,_ in windows(start,end,1):
            # Full-day SIP partitions are named by US data date. Absent weekend files are expected.
            if current.weekday()>=5:
                continue
            object_path = f"/flatfiles/us_stocks_sip/minute_aggs_v1/{current.year}/{current.month:02}/{current}.csv.gz"
            headers = sign_flat_file(object_path,*self.s3,datetime.now(timezone.utc))
            with TemporaryDirectory() as directory:
                local = Path(directory)/"market.csv.gz"
                try:
                    self.http.get("https://files.massive.com"+object_path,headers,file=local)
                except ProviderError as exc:
                    # A missing weekday file is not a confirmed market closure. Do not silently skip it.
                    if str(exc)!="Provider HTTP 404":
                        raise
                    yield from self.minutes(symbols,current,current)
                    continue
                yield read_flat_file(conn,local,symbols,current)


def sign_flat_file(path,key,secret,now):
    """Path-style SigV4 for Massive's read-only S3 GetObject."""
    host = "files.massive.com"
    stamp,datepart = now.strftime("%Y%m%dT%H%M%SZ"),now.strftime("%Y%m%d")
    empty = sha256(b"").hexdigest()
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical = f"GET\n{path}\n\nhost:{host}\nx-amz-content-sha256:{empty}\nx-amz-date:{stamp}\n\n{signed}\n{empty}"
    scope = f"{datepart}/us-east-1/s3/aws4_request"
    message = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{sha256(canonical.encode()).hexdigest()}"
    signing = ("AWS4"+secret).encode()
    for value in (datepart,"us-east-1","s3","aws4_request"):
        signing = hmac.digest(signing,value.encode(),"sha256")
    signature = hmac.digest(signing,message.encode(),"sha256").hex()
    return {"Host":host,"X-Amz-Date":stamp,"X-Amz-Content-Sha256":empty,
            "Authorization":f"AWS4-HMAC-SHA256 Credential={key}/{scope}, SignedHeaders={signed}, Signature={signature}"}


def read_flat_file(conn,path,symbols,current):
    limits = [int(datetime.combine(current,t,NY).timestamp())*10**9 for t in
              (time(0),time(4),time(9,30),time(16),time(20))]
    last = int(datetime.combine(current+timedelta(days=1),time(0),NY).timestamp())*10**9
    out = conn.execute(f"""
        SELECT ticker, make_timestamp_ns(window_start), open, high, low, close, volume, transactions,
               CASE WHEN window_start>=? AND window_start<? THEN 0
                    WHEN window_start>=? AND window_start<? THEN 1
                    WHEN window_start>=? AND window_start<? THEN 2 ELSE 3 END AS session
        FROM read_csv({literal(path.as_posix())}, header=true,
            types={{'ticker':'VARCHAR','volume':'DOUBLE','open':'DOUBLE','close':'DOUBLE','high':'DOUBLE',
                    'low':'DOUBLE','window_start':'BIGINT','transactions':'UINTEGER'}})
        WHERE ticker IN (SELECT unnest(?::VARCHAR[])) AND window_start>=? AND window_start<?
        ORDER BY ticker, window_start
    """, [limits[1],limits[2],limits[2],limits[3],limits[3],limits[4],list(symbols),limits[0],last]).fetchall()
    rows = []
    for code,stamp,o,h,l,c,v,n,session in out:
        row = minute(code,stamp.replace(tzinfo=timezone.utc),n,"massive",o,h,l,c,v,None)
        if row["session"]!=session or row["trading_date"]!=current:
            raise ValueError("Flat File session conversion mismatch")
        rows.append(row)
    return rows
