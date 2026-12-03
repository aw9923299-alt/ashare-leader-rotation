"""Locate and verify the Phase 14 inputs for exact historical L3 baselines."""

from pathlib import Path

from research.lake.build import CN300_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST, find_source, verify_directory
from research.lake.offline import digest, load
from research.pit.pit_backtest_engine import read_rows


def signed_inputs(repo):
    repo = Path(repo)
    owner = repo.with_name("ashare-leader-rotation")
    phase14 = repo / "reports/phase14_three_pillar"
    signed = load(phase14 / "phase14_manifest.json")
    anchors = phase14 / "phase14_pillar_summary.csv"
    if (digest(anchors) != signed["report_sha256"][anchors.name]
            or digest(repo / "data/index.csv") != signed["before"]["data/index.csv"]):
        raise ValueError("Signed Phase 14 anchor or index digest differs")
    paths = {}
    for tag, folder, manifest in (("PIT300", "pit_csi300", CN300_MANIFEST),
                                  ("ETF5", "pit_etf", ETF5_MANIFEST),
                                  ("ETF9", "pit_phase14", ETF9_MANIFEST)):
        relative = Path("data") / folder / "compiled"
        directory = find_source((repo / relative, owner / relative), manifest)
        expected = (signed["data_manifest_sha256"] if tag == "ETF9"
                    else signed["before"][(relative / manifest).as_posix()])
        if digest(directory / manifest) != expected:
            raise ValueError("Signed Phase 14 compiled manifest digest differs")
        verify_directory(directory, manifest)
        paths[tag] = directory
    return paths, [row["date"] for row in read_rows(repo / "data/index.csv")]


def rebuild_signed_baselines(repo):
    from research.v2.phase20_satellite import baselines

    paths, days = signed_inputs(repo)
    return days, baselines(repo, paths, days)
