"""Explicit collection of raw US SIP bars and corporate actions."""
import argparse
from datetime import date
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from research.lake.phase21_storage import local_credentials
from research.lake.schemas import lake_root
from research.lake.us_equity_sync import synchronize_us
from research.lake.us_providers import Alpaca, Http, Massive

SYMBOLS = "QQQ,SPY,SMH,XLE,XLV,EEM,GLD,TLT,NVDA,TSLA,AAPL"
KEYS = ("ALPACA_API_KEY","ALPACA_API_SECRET","MASSIVE_API_KEY","MASSIVE_S3_KEY","MASSIVE_S3_SECRET")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--provider",choices=("alpaca","massive"),default="alpaca")
    p.add_argument("--symbols",default=SYMBOLS)
    p.add_argument("--start-date",type=date.fromisoformat,required=True)
    p.add_argument("--end-date",type=date.fromisoformat,required=True)
    p.add_argument("--timeframe",choices=("1d","1m","both"),default="both")
    p.add_argument("--corp-backfill-days",type=int,default=7)
    p.add_argument("--flat-files",action="store_true")
    p.add_argument("--resume",action="store_true",help="Reuse verified completed historical seven-day windows")
    args = p.parse_args()
    repo = Path(__file__).resolve().parents[1]
    http = Http()
    try:
        keys = local_credentials(repo,KEYS)
        market = (Alpaca(keys["ALPACA_API_KEY"],keys["ALPACA_API_SECRET"],http=http) if args.provider=="alpaca" else
                  Massive(keys["MASSIVE_API_KEY"],keys["MASSIVE_S3_KEY"],keys["MASSIVE_S3_SECRET"],http=http))
        counts,findings = synchronize_us(lake_root(repo),market,args.symbols.upper().split(","),args.start_date,
                                         args.end_date,args.timeframe,corp_backfill_days=args.corp_backfill_days,
                                         flat=args.flat_files,resume=args.resume)
    except Exception as exc:
        print(json.dumps(dict(status="failed",error=type(exc).__name__,market_http_requests=http.requests)))
        return 1
    print(json.dumps(dict(status="audit_findings" if findings else "ok",rows=counts,
                          findings=findings,market_http_requests=http.requests),default=str))
    return int(bool(findings))


if __name__=="__main__":
    raise SystemExit(main())
