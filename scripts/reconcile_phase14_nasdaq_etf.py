"""Use Phase 9B raw quotes and independently archive the issuer's split announcements."""

import gzip
import json
import re
import sys
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np

from research.v2.audit import digest
from research.v2.phase13_artifacts import read, utc_now, write, write_bytes, write_csv
from research.v2.phase14_artifacts import ACTIONS, AUDIT, COMPILED, DATA, DATA_MANIFEST, PANEL, capture
from scripts.fetch_phase9b_macro_xasset import ACTIONS_NAME, INPUT_MANIFEST, PANEL_NAME
from scripts import fetch_phase9b_macro_xasset as signed
from tushare_client import NoRedirect

CODE = "513100.SH"
SUSPEND = "20220113"
SPLIT = "20220114"
RECORD = "20220112"
ANNOUNCED = "2022-01-04"
EVIDENCE = DATA / "evidence"
SOURCES = {
    "513100_split_announcement.pdf": "https://www.sse.com.cn/disclosure/fund/announcement/c/new/2022-01-04/513100_20220104_1_0U96WMU8.pdf",
    "513100_split_confirmation.pdf": "https://static.cninfo.com.cn/finalpage/2022-01-14/1212179309.PDF",
}


def archived_rows(manifest):
    frames = {}
    for key, sha in manifest["receipt_sha256"].items():
        if f"/{CODE}/" not in key:
            continue
        path = signed.DATA / key
        assert digest(path) == sha
        receipt = read(path)
        assert receipt["request"]["params"]["ts_code"] == CODE
        if receipt["result"] != "accepted":
            continue
        compressed = path.with_name(path.name.replace(".receipt.json", ".json.gz"))
        assert digest(compressed) == receipt["gzip_sha256"]
        import hashlib
        raw = gzip.decompress(compressed.read_bytes())
        assert hashlib.sha256(raw).hexdigest() == receipt["stored_body_sha256"]
        frame = json.loads(raw)
        assert frame["code"] == 0
        api = receipt["request"]["api"]
        fields = frame["data"]["fields"]
        rows = [dict(zip(fields, row, strict=True)) for row in frame["data"]["items"]]
        assert len(rows) == receipt["rows"]
        frames.setdefault(api, []).extend(rows)
    assert set(frames) == {"fund_basic", "fund_adj", "fund_div", "fund_daily"}
    return frames


def evidence_pdf(name, url):
    file = EVIDENCE / name
    receipt_path = EVIDENCE / (name + ".receipt.json")
    if file.is_file() and receipt_path.is_file():
        receipt = read(receipt_path)
        assert receipt["url"] == url and receipt["sha256"] == digest(file)
        return file
    attempt = EVIDENCE / (name + ".dispatch.json")
    if attempt.is_file():
        raise OSError(f"公告 HTTP 派发回执已存在但缺少完整底稿 {name}")
    if len(list(EVIDENCE.glob("*.dispatch.json"))) >= 10:
        raise OSError("公告 HTTP 预算已用尽")
    # Fixed public URLs, no credentials, redirects, retries or market endpoints.
    write(attempt, dict(url=url, requested_at=utc_now()))
    client = build_opener(NoRedirect())
    with client.open(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as response:
        raw = response.read(5_000_001)
        content_type = response.headers.get_content_type()
    if not raw.startswith(b"%PDF") or len(raw) > 5_000_000:
        raise ValueError(f"公告源未返回有效 PDF {name}")
    write_bytes(file, raw)
    write(receipt_path, dict(url=url, received_at=utc_now(), sha256=digest(file), media_type=content_type,
                             bytes=len(raw), redacted_metadata=True))
    return file


def split_from_evidence():
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    files = {name: evidence_pdf(name, url) for name, url in SOURCES.items()}

    def contents(path):
        return re.sub(r"\s+", "", "".join(page.extract_text() for page in PdfReader(path).pages))

    try:
        notice = contents(files["513100_split_announcement.pdf"])
        result = contents(files["513100_split_confirmation.pdf"])
    except PdfReadError as exc:
        raise ValueError("公告 PDF 无法核读") from exc
    assert all(word in notice for word in ("国泰基金管理有限公司", CODE[:6], "2022年1月12日", "2022年1月13日",
                                           "2022年1月14日", "停牌", "复牌", "每1份基金份额拆成5份"))
    assert all(word in result for word in ("国泰基金管理有限公司", CODE[:6], "2022年1月13日", "2022年1月14日", "恢复交易"))
    pdf = files["513100_split_announcement.pdf"]
    return dict(ts_code=CODE, type="split", ann_date=ANNOUNCED, record_date="2022-01-12",
                ex_date="2022-01-14", suspend_dates=["2022-01-13"], ratio_numerator=5, ratio_denominator=1,
                announcement_file=pdf.relative_to(DATA).as_posix(), announcement_sha256=digest(pdf),
                confirmation_file=files["513100_split_confirmation.pdf"].relative_to(DATA).as_posix(),
                confirmation_sha256=digest(files["513100_split_confirmation.pdf"]))


def reconcile(dates, frames, split):
    assert split["ann_date"] < split["record_date"] < split["suspend_dates"][0] < split["ex_date"]
    assert (split["ratio_numerator"], split["ratio_denominator"]) == (5, 1)
    days_open = [day for day in dates if day != SUSPEND]
    prices = signed.quotes(frames["fund_daily"], days_open, CODE)
    factors = signed.legacy.by_date(frames["fund_adj"], CODE)
    assert len(factors) == len(frames["fund_adj"]) and set(factors) == set(dates)
    assert factors[SUSPEND]["adj_factor"] == factors[RECORD]["adj_factor"]
    dividends = signed.legacy.implemented(frames["fund_div"], dates, dates[0], dates[-1])
    assert not ({SUSPEND, SPLIT} & dividends.keys())
    panel = {f: np.full(len(dates), np.nan) for f in signed.ETF_FIELDS}
    panel["is_open"] = np.zeros(len(dates), dtype=bool)
    official = Decimal(1)
    previous = None
    audit = []
    for i, day in enumerate(dates):
        if day == SUSPEND:
            audit.append(dict(ts_code=CODE, trade_date=day, is_open=False, kind="official_suspension"))
            continue
        quote = {k: signed.legacy.number(prices[day][k]) for k in signed.ETF_FIELDS if k != "adj_factor"}
        factor = signed.legacy.number(factors[day]["adj_factor"])
        delta = Decimal(0)
        ratio = expected = Decimal(1)
        prior_reference = quote["pre_close"]
        reference_drift = False
        gap = adjusted_return = None
        if previous is not None:
            prior_day, close, prev_factor = previous
            if day == SPLIT:
                assert prior_day == RECORD
                expected = Decimal(5)
                prior_reference = close / expected
            elif day in dividends:
                prior_reference = close - signed.legacy.number(dividends[day]["div_cash"])
                expected = close / prior_reference
            else:
                prior_reference = close
            ratio = factor / prev_factor
            delta = (ratio / expected - 1) * 10000
            assert abs(delta) <= (10 if day == SPLIT else 1), (day, delta)
            if day in dividends:
                assert abs(prior_reference - quote["pre_close"]) <= Decimal(".001"), day
            reference_drift = abs(prior_reference - quote["pre_close"]) > Decimal(".001")
            gap = quote["open"] * expected / close - 1
            adjusted_return = quote["close"] * expected / close - 1
            assert abs(gap) <= Decimal(".22") and abs(adjusted_return) <= Decimal(".22"), day
            official *= expected
        for key, value in quote.items():
            panel[key][i] = float(value)
        panel["adj_factor"][i] = float(official)
        panel["is_open"][i] = True
        audit.append(dict(ts_code=CODE, trade_date=day, is_open=True,
                          kind="official_split_qdii_reference" if day == SPLIT else "cash" if day in dividends
                          else "vendor_reference_difference_no_factor_change" if reference_drift else "regular",
                          provider_factor_ratio=str(ratio), official_ratio=str(expected), factor_difference_bp=str(delta),
                          official_mark_reference=str(prior_reference), provider_pre_close=str(quote["pre_close"]),
                          reference_delta_bp=str((quote["pre_close"] / prior_reference - 1) * 10000),
                          official_open_gap_bp=str(10000 * gap) if gap is not None else None,
                          official_close_return_bp=str(10000 * adjusted_return) if adjusted_return is not None else None,
                          official_adj_factor=str(official)))
        previous = day, quote["close"], factor
    assert panel["is_open"].sum() == 2886
    events = [event for _, event in sorted((dividends | {SPLIT: split}).items())]
    return panel, events, audit


def main():
    capture()
    previous = read(signed.COMPILED / INPUT_MANIFEST)
    assert all(digest(signed.COMPILED / name) == sha for name, sha in previous["compiled_sha256"].items())
    before = set(EVIDENCE.glob("*.dispatch.json"))
    with np.load(signed.COMPILED / PANEL_NAME, allow_pickle=False) as archive:
        panel = dict(archive.items())
    actions = read(signed.COMPILED / ACTIONS_NAME)
    codes, dates = tuple(map(str, panel["codes"])), list(map(str, panel["dates"]))
    assert len(codes) == 9 and len(dates) == 2887 and CODE not in actions
    frames = archived_rows(previous)
    status, reason, events, audit = "pending_offline_evidence", None, [], []
    try:
        event = split_from_evidence()
    except (OSError, URLError, ValueError, AssertionError, ImportError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
    else:
        verified, events, audit = reconcile(dates, frames, event)
        col = codes.index(CODE)
        for key, values in verified.items():
            panel[key][:, col] = values
        actions[CODE] = events
        write(DATA / "verified_splits.json", dict(events=[event]))
        status = "verified"
    dispatches = set(EVIDENCE.glob("*.dispatch.json"))
    assert len(dispatches) <= 10
    panel["official_adj_factor"] = panel["adj_factor"].copy()
    buf = BytesIO()
    np.savez_compressed(buf, **panel)
    write_bytes(COMPILED / PANEL, buf.getvalue())
    write(COMPILED / ACTIONS, actions)
    write_csv(COMPILED / AUDIT, audit, ("ts_code", "trade_date", "is_open", "kind", "provider_factor_ratio",
                                       "official_ratio", "factor_difference_bp"))
    info = dict(nasdaq_status=status, reason=reason, tushare_http_requests=0,
                announcement_http_requests=len(dispatches - before), announcement_http_requests_total=len(dispatches),
                announcement_evidence_sha256={p.name: digest(p) for p in EVIDENCE.glob("*.pdf")},
                raw_daily_rows=len(frames["fund_daily"]), raw_suspension_days=sorted(set(dates) - {
                    r["trade_date"] for r in frames["fund_daily"]}), eligible_etfs=[code for code in codes if code in actions],
                sessions=len(dates), first=dates[0], last=dates[-1],
                split_audit=next((row for row in audit if row["trade_date"] == SPLIT), None),
                compiled_sha256={name: digest(COMPILED / name) for name in (PANEL, ACTIONS, AUDIT)})
    write(COMPILED / DATA_MANIFEST, info)
    capture()
    print(f"Phase 14 Stage 1 {status} | new public HTTP {len(dispatches - before)} | Tushare HTTP 0", flush=True)
    if reason:
        print(reason, flush=True)


if __name__ == "__main__":
    main()
