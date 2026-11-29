"""Refresh the local Phase 15 journal or verify a signed historical slice offline."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app.config import Settings
from core.integrity import require_runtime_guard
from research.pit import forward_session as fs
from research.v2 import phase15_three_pillar_observer as observer
from research.v2.audit import digest, write_json
from research.v2.phase14_study import Study
from research.v2.study import CAPITALS
from research.v2.unified_book import ETF
from scripts.run_phase5a_multi_shadow import forbid_http

OUT = ROOT / "reports/phase15_three_pillar_observer"
MANIFEST = OUT / "phase15_manifest.json"
SIGNED = "reports/phase14_three_pillar/phase14_manifest.json"


def protection():
    recorded = fs.load(MANIFEST)
    groups = recorded["groups"]
    signed_hashes = fs.load(ROOT / SIGNED)["after"]
    assert set(groups["phase14_manifest_list"]) == set(signed_hashes) and len(signed_hashes) == 404
    assert groups["phase14_manifest"] == [SIGNED]
    for group, count in (("pit_phase9b", 5), ("pit_phase14", 4)):
        directory = ROOT / "data" / group / "compiled"
        assert len(groups[group]) == count and set(groups[group]) == {
            path.relative_to(ROOT).as_posix() for path in directory.rglob("*") if path.is_file()}
    paths = set().union(*map(set, groups.values()))
    after = {p: digest(ROOT / p) for p in sorted(paths)}
    assert len(after) == 414 and after == recorded["before"]
    assert all(after[path] == sha for path, sha in signed_hashes.items())
    return recorded, after


def verify_offline():
    with forbid_http() as network, TemporaryDirectory() as temporary:
        study = Study()
        span = observer.VERIFY_SPAN
        study.prepare(span)
        signed = {}
        for capital in CAPITALS:
            signed[observer.MACRO, capital] = study.book(observer.MACRO, span, capital)
            for route, weight in observer.MIXES.items():
                signed[route, capital] = study.combination(observer.BASE, observer.MACRO, weight, span, capital)
        books = observer.simulate(study.market, span, study.prior.study.defense[True],
                                  study.prior.study.attack[True], study.industries)
        folder = Path(temporary)
        path = observer.journal_path(folder, folder / "shadow_v7a.sqlite3")
        state = dict(mode="signed_historical_slice", market_http_requests=0, friction=observer.FRICTION)
        observer.persist(path, study.days, books, state)
        first_sha = digest(path)
        observer.persist(path, study.days, books, state)
        rows, all_costs = [], {}
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
            for (route, capital), (book, legs) in books.items():
                reference = signed[route, capital]
                daily = db.execute("SELECT day,nav_cents,cash_cents,daily_gross_cents FROM daily "
                                   "WHERE route=? AND capital=? ORDER BY day", (route, capital)).fetchall()
                days = study.days[reference["first"]:reference["end"]]
                assert len(daily) == len(days) == 73 and (days[0], days[-1]) == span
                max_diff = 0
                for (day, nav, cash, gross), d, n, c, g in zip(daily, days, reference["nav"], reference["cash"],
                                                             reference["daily_gross"], strict=True):
                    assert day == d and 0 <= cash <= nav and gross == g
                    max_diff = max(max_diff, abs(nav - int(n)), abs(cash - int(c)))
                assert max_diff == 0
                for name, leg in legs.items():
                    journal = db.execute("SELECT payload FROM fills WHERE route=? AND capital=? AND leg=? ORDER BY seq",
                                         (route, capital, name)).fetchall()
                    assert [json.loads(r[0]) for r in journal] == leg["fills"]
                    assert sum(f["gross_cents"] for f in leg["fills"]) == leg["gross"]
                macro = legs[observer.MACRO]
                assert all(fill["sleeve"] == ETF for fill in macro["fills"])
                assert all(position["asset"] == "etf" for position in macro["closing_positions"])
                taxes = ("stamp_cents", "transfer_fee_cents", "dividend_tax_cents")
                assert all(macro["costs"].get(key, 0) == 0 for key in taxes)
                macro_costs = {key: macro["costs"].get(key, 0) for key in (
                    *taxes, "commission_cents", "slippage_cents", "extra_tick_cents", "liquidity_cap_hits")}
                rows.append(dict(route=route, capital_rmb=capital, sessions=len(daily),
                                 max_diff_cents=max_diff, daily_cash_conservation=True,
                                 fills=sum(len(leg["fills"]) for leg in legs.values()),
                                 macro_stock_positions=0, macro_costs=macro_costs))
            all_costs = db.execute("SELECT COUNT(*) FROM costs").fetchone()[0]
            assert db.execute("SELECT COUNT(*) FROM daily").fetchone() == (438,)
        assert digest(path) == first_sha, "重启重放改变了账本"
        assert network["attempts"] == 0
        return dict(status="verified", first=span[0], last=span[1], sessions=73, rows=rows,
                    daily_rows=438, cost_rows=all_costs, max_diff_cents=0, journal_mode="wal",
                    restart_idempotent=True, market_http_requests=0, friction=observer.FRICTION,
                    stock_issues=study.coverage.get("stock_issues"), etf_issues=study.coverage.get("etf_issues"),
                    etf_coverage=study.coverage["etf_coverage"], production_replay="not_run")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify-offline", action="store_true")
    mode.add_argument("--seal-manifest", action="store_true")
    args = parser.parse_args()
    require_runtime_guard()
    if args.seal_manifest:
        before, after = protection()
        files = {p.name: digest(p) for p in sorted(OUT.iterdir()) if p.is_file() and p != MANIFEST}
        write_json(MANIFEST, before | dict(after=after, protected_paths=405, verified_paths=len(after),
                                           changed_paths=[], report_sha256=files))
        print(f"405 个受保护路径，含额外编译文件共 {len(after)} 个，SHA-256 全部一致")
        return
    if args.verify_offline:
        result = verify_offline()
        OUT.mkdir(exist_ok=True, parents=True)
        write_json(OUT / "phase15_offline_verification.json", result)
    else:
        result = observer.refresh(Settings.from_env())
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
