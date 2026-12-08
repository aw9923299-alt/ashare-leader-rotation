"""Advance the cloud shadow ledger in verified trading-session order."""

import json
from contextlib import closing
from datetime import datetime

from research.pit import forward_session as fs
from scripts.run_phase7a_shadow import BRIDGE, DB_NAME, open_readonly, output_root


def latest_session(out):
    path = out / DB_NAME
    if not path.is_file():
        return None, []
    with closing(open_readonly(path)) as db:
        row = db.execute("SELECT day, parts FROM sessions ORDER BY day DESC LIMIT 1").fetchone()
    if row is None:
        return None, []
    return row[0], json.loads(row[1])["calendar"]["sessions"]


def catch_up(out, through, run):
    """Reuse complete packets and commit each session before collecting the next."""
    fs.iso(through)

    def ingest(day):
        return run("run_phase7a_shadow.py", ["--ingest-ready", "--through", day])

    def summary(state, latest, days, **fields):
        print(json.dumps(dict(state=state, through=through, latest_session=latest,
                              updated_sessions=days, **fields), ensure_ascii=False), flush=True)

    previous, calendar = latest_session(out)
    if previous is None:
        if through < BRIDGE[-1]:
            raise ValueError("自动补账截止日早于签发桥接账本")
        if code := ingest(BRIDGE[-1]):
            return code
        previous, calendar = latest_session(out)
        fs.require(previous == BRIDGE[-1], "签发桥接未入账")
    try:
        exported = fs.load(out / "shadow_status.json").get("latest_session")
    except (FileNotFoundError, json.JSONDecodeError):
        exported = None
    if exported != previous and (code := ingest(previous)):
        return code

    updated = []
    while previous < through:
        index = calendar.index(previous) + 1
        fs.require(index < len(calendar), f"{previous} 后缺少可验证的交易日历")
        day = calendar[index]
        fs.require(day > previous, "交易日历顺序无效")
        if day > through:
            break
        packet = out / "daypacks" / day / "session.json"
        reused = packet.is_file()
        if not reused:
            code = run("collect_forward_session.py", ["--profile", "v7a", "--date", day])
            if code:
                state = "pending_upstream_publication" if code == 10 else "collection_error"
                summary(state, previous, updated, blocked_day=day, exit_code=code)
                return code
            fs.require(packet.is_file(), f"{day} 采集未生成日包")
        if code := ingest(day):
            summary("ingest_error", previous, updated, blocked_day=day, exit_code=code)
            return code
        previous, calendar = latest_session(out)
        fs.require(previous == day, f"{day} 入账后账本日期不符")
        updated.append(day)
        if reused:
            # Keep the original day's collection receipt. The latest attempt reused it offline.
            fs.write(out / "last_collection_status.json", dict(
                day=day, state="already_collected", packet=str(packet),
                provenance_mode=fs.load(packet)["provenance_mode"], http_requests=0,
                updated_at=datetime.now(fs.CN).isoformat(),
            ))

    summary("updated" if updated else "up_to_date", previous, updated)
    return 0
