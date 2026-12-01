"""Build the offline Phase 20 lake from verified local receipts."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.lake.offline import ROOT, capture, dump, forbid_http, validate_after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pit18b-dir", type=Path)
    parser.add_argument("--pit300-dir", type=Path)
    args = parser.parse_args()
    with forbid_http() as network:
        from research.lake.build import build_lake, resolve_sources
        from research.lake.schemas import lake_root

        before = capture()
        try:
            root = lake_root(ROOT)
            paths = resolve_sources(ROOT, args.pit18b_dir, args.pit300_dir)
            result = build_lake(ROOT, root, paths)
        finally:
            after = validate_after(before, network)
        dump(root / "build_audit.json", dict(result, market_http_requests=network["attempts"],
                                             protected_sha256=after, sources={k: str(v) for k, v in paths.items()}))
        print(f"Lake ready: {root}. PIT300/PIT800 parity passed; {network['attempts']} network attempts.")


if __name__ == "__main__":
    main()
