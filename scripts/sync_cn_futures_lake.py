"""Explicit Tushare collection into the local domestic futures lake."""
import argparse
from datetime import date
import json
from pathlib import Path
import sys
from time import perf_counter, sleep
from urllib.request import Request, build_opener

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.lake.cn_futures import PRESETS, SYNC_MODES, RangeAdmissionError, synchronize
from research.lake.czce_warehouse import MAX_WORKBOOK_BYTES, local_workbook
from research.lake.schemas import lake_root
from tushare_client import NoRedirect, TushareClient


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preset", choices=PRESETS, default="legacy8")
    parser.add_argument("--products", help="Comma-separated product codes overriding the preset")
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--mode", choices=SYNC_MODES, default="auto")
    parser.add_argument("--czce-pickup-evidence", action="store_true",
                        help="Verify ambiguous glass pickup rows using saved or official CZCE workbooks")
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    main_repo = repo.with_name("ashare-leader-rotation")
    settings = main_repo if not (repo / ".env").is_file() and (main_repo / ".env").is_file() else repo
    requests = 0
    exchange_requests = 0
    previous_exchange_request = 0.
    started = perf_counter()
    audit = {}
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
        request = Request(url, headers={"User-Agent":"Mozilla/5.0", "Referer":"https://www.czce.com.cn/"})
        with opener.open(request,timeout=15) as response:
            return response.read(MAX_WORKBOOK_BYTES+1)

    try:
        client = TushareClient(settings, request_interval=2.0, transport=transport)
        root = lake_root(repo)
        client.cache = root / "cn_futures/provider_cache"
        if not client.configured:
            raise ValueError("Missing Tushare configuration")
        products = tuple(code.strip().upper() for code in args.products.split(",")) if args.products else PRESETS[args.preset]
        def workbook(current):
            return local_workbook(root,current,official_download)

        rows = synchronize(root, client, products,args.start_date,args.end_date,resume=args.resume,
                           mode=args.mode,audit=audit,czce_workbook=workbook if args.czce_pickup_evidence else None)
    except Exception as exc:
        reason = str(exc) if isinstance(exc, RangeAdmissionError) else None
        print(json.dumps(dict(status="failed", error=type(exc).__name__, reason=reason, market_http_requests=requests,
                              exchange_http_requests=exchange_requests,
                              elapsed_seconds=round(perf_counter() - started, 2), **audit)))
        return 1
    print(json.dumps(dict(status="ok", rows=rows, market_http_requests=requests, exchange_http_requests=exchange_requests,
                          elapsed_seconds=round(perf_counter() - started, 2), **audit)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
