"""Explicit Tushare collection into the local domestic futures lake."""
import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys
from time import perf_counter, sleep
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.cn_futures.products import MICRO_PRESETS, PRESETS
from research.lake.cn_futures import SYNC_MODES, RangeAdmissionError, synchronize
from research.lake.czce_warehouse import MAX_WORKBOOK_BYTES, local_workbook
from research.lake.ine_warehouse import local_sc_report
from research.lake.offline import dump
from research.lake.schemas import lake_root
from tushare_client import NoRedirect, TushareClient, TushareError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    presets = PRESETS | MICRO_PRESETS
    parser.add_argument("--preset", choices=presets, default="legacy8")
    parser.add_argument("--products", help="Comma-separated product codes overriding the preset")
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--mode", choices=SYNC_MODES, default="auto")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    main_repo = repo.with_name("ashare-leader-rotation")
    settings = main_repo if not (repo / ".env").is_file() and (main_repo / ".env").is_file() else repo
    requests = 0
    exchange_requests = 0
    previous_exchange_request = 0.
    started = perf_counter()
    audit = {}
    root = lake_root(repo)
    opener = build_opener(NoRedirect())

    def transport(request, *, timeout):
        nonlocal requests
        requests += 1
        return opener.open(request, timeout=timeout)

    def official_download(url):
        nonlocal exchange_requests, previous_exchange_request
        sleep(max(0., 1.5 + previous_exchange_request-perf_counter()))
        previous_exchange_request = perf_counter()
        exchange_requests += 1
        referer = f"https://{urlsplit(url).hostname}/"
        request = Request(url, headers={"User-Agent":"Mozilla/5.0", "Referer":referer})
        with opener.open(request,timeout=15) as response:
            return response.read(MAX_WORKBOOK_BYTES+1)

    try:
        client = TushareClient(settings, request_interval=2.0, transport=transport)
        client.cache = root / "cn_futures/provider_cache"
        if not client.configured:
            raise ValueError("Missing Tushare configuration")
        products = tuple(code.strip().upper() for code in args.products.split(",")) if args.products else presets[args.preset]
        def workbook(current):
            return local_workbook(root,current,official_download)

        def sc_report(current):
            return local_sc_report(root, current, official_download)

        rows = synchronize(root, client, products,args.start_date,args.end_date,resume=args.resume,
                           mode=args.mode,audit=audit,czce_workbook=workbook,ine_report=sc_report)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, RangeAdmissionError) else None
        retryable = isinstance(exc, TushareError) and bool(re.search(
            r"请求失败：(网络连接失败|服务限流 429|HTTP (408|425|429|500|502|503|504))$", str(exc)))
        result = dict(status="failed", error=type(exc).__name__, reason=reason, retryable=retryable,
                      market_http_requests=requests, exchange_http_requests=exchange_requests,
                      elapsed_seconds=round(perf_counter() - started, 2), **audit)
        dump(root / "cn_futures/last_blocker.json", result)
        print(json.dumps(result))
        return 1
    result = dict(status="ok", rows=rows, market_http_requests=requests, exchange_http_requests=exchange_requests,
                  elapsed_seconds=round(perf_counter() - started, 2), **audit)
    dump(root / "cn_futures/last_sync.json", result)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
