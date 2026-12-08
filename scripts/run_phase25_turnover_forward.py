#!/usr/bin/env python3
"""Register, prepare, append or finalize the isolated PR43 paper study."""
import argparse
import json
from pathlib import Path
import re
import sys
import subprocess

if not __package__:
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from research.v2.phase25_forward_pack import verify_pack
from research.v2.phase25_turnover_forward import OUT, ROOT, RunStore, synthetic_inputs


def load(path):
    return json.loads(path.read_bytes()) if path else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id",required=True)
    parser.add_argument("--synthetic",action="store_true",help="Use the explicit synthetic namespace")
    parser.add_argument("--test-root",type=Path,help="Existing temporary directory, only with --synthetic")
    commands = parser.add_subparsers(dest="command",required=True)
    lock = commands.add_parser("lock",help="Commit the immutable study definition")
    lock.add_argument("--config",type=Path)
    lock.add_argument("--receipt",type=Path)
    for name in ("prepare","append"):
        future = commands.add_parser(name,help="Commit a chronological signed input packet")
        group = future.add_mutually_exclusive_group()
        group.add_argument("--input",type=Path)
        group.add_argument("--fixture-months",type=int,help="Generate synthetic packets without market data")
        if name=="append":
            group.add_argument("--pack",type=Path,help="Immutable verified monthly append pack")
            future.add_argument("--pack-manifest-sha256")
            future.add_argument("--fixture-period",type=int,help="Append this numbered synthetic holding interval")
    final = commands.add_parser("finalize",help="Adjudicate the registered end of the holding window")
    final.add_argument("--test-months",type=int)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",args.run_id):
        parser.error("Invalid run ID")
    if args.command == "append":
        if bool(args.pack) != bool(args.pack_manifest_sha256):
            parser.error("--pack requires --pack-manifest-sha256")
        if args.input and not args.synthetic:
            parser.error("Formal monthly append uses --pack and --pack-manifest-sha256")
    if args.synthetic != bool(args.test_root):
        parser.error("--test-root is required only in the --synthetic namespace")
    if args.test_root is not None:
        if not args.test_root.is_dir() or args.test_root.resolve().is_relative_to(ROOT):
            parser.error("Use an existing external temporary directory")
        parent = args.test_root.resolve()
    else:
        parent = OUT
        if OUT.is_symlink() or OUT.resolve()!=OUT:
            parser.error("Linked report output roots are refused")
    try:
        with forbid_http() as audit:
            store = RunStore(parent/args.run_id,synthetic=args.synthetic)
            if args.command=="lock":
                result = store.lock(load(args.config) or {},load(args.receipt))
            elif args.command=="finalize":
                verdict = store.finalize(test_months=args.test_months)
                result = {key:verdict[key] for key in ("status","formal","months","verdict","p0")}
            else:
                packet = load(args.input)
                if args.fixture_months is not None:
                    if not args.synthetic:
                        raise ValueError("Fixtures require --synthetic")
                    demo = synthetic_inputs(args.fixture_months)
                    if args.command=="prepare":
                        packet = demo["prepare"]
                    else:
                        period = args.fixture_period
                        if period is None:
                            packet = {"synthetic":True,
                                      "days":[day for interval in demo["append"] for day in interval["days"]]}
                        else:
                            if not 1<=period<=args.fixture_months:
                                raise ValueError("Select a valid synthetic holding interval with --fixture-period")
                            packet = demo["append"][period-1]
                elif getattr(args,"fixture_period",None) is not None:
                    raise ValueError("--fixture-period requires --fixture-months")
                if args.command == "append" and args.pack:
                    packet, _ = verify_pack(store, args.pack, args.pack_manifest_sha256)
                    result = store.append(packet, pack_sha256=args.pack_manifest_sha256.lower())
                    if result["status"] in {"APPENDED", "APPENDED_SYNTHETIC", "ALREADY_APPLIED"}:
                        _, verification = verify_pack(store, args.pack, args.pack_manifest_sha256, committed=True)
                        result |= {"pack_verification": verification}
                else:
                    result = getattr(store,args.command)(packet)
            if audit["market_http_requests"]:
                raise ValueError("The study attempted external market HTTP")
            print(json.dumps(result | {"run_id":args.run_id,"output":str(store.path),"market_http_requests":0},
                             ensure_ascii=False,allow_nan=False))
    except (ValueError,OSError,KeyError,TypeError,RuntimeError,subprocess.SubprocessError) as error:
        print(json.dumps(dict(status="ERROR",error=str(error),market_http_requests=audit["market_http_requests"]),
                         ensure_ascii=False))
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())

