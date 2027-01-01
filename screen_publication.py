"""Commit a verified edition and its legacy exports under the screen writer lock."""
from contextlib import closing
import shutil
import time
from uuid import uuid4

import point_in_time as history
import screen_review
from screen_data import atomic, read_json, save_json

FILES = ("rps.parquet", "screen.csv", "review.csv", "selected.csv",
         "price_review.csv", "audit/results.json", "latest.json")
CSV_BASE = ["美东日期", "代码", "结果", "路径", "收盘价", "成交股数",
            "RPS50", "RPS120", "RPS250", "首根日线", "末日", "日线数", "参与计算的成交日",
            "待核查", "历史提示", "证券 ID", "市值（美元）", "最低市值（美元）"]
CSV_RUN = ["策略版本", "回撤模式", "核验状态", "生成时间（UTC）", "批次"]


def csv_header(meta):
    """Variable names may coincide with fixed columns such as RPS50."""
    fixed = {*CSV_BASE, *CSV_RUN, "技术公式输出", "市值日期依据"}
    names = [("公式 · "+r["name"] if r["name"] in fixed else r["name"] or "技术公式输出")
             for r in meta["rules"]]
    return [*CSV_BASE, *names, "市值日期依据", *CSV_RUN]


def journal(root):
    return root / "pending_final" / "installing.json"


def result_digest(report):
    """Cover the displayed fields as well as the inputs used by fingerprint()."""
    return history.checksum({k: v for k, v in report.items() if k != "resultDigest"})


def save_report(folder, report):
    report["resultDigest"] = result_digest(report)
    save_json(folder / "latest.json", report)


def verified(report):
    """An offline calculation without a close review is useful only as a preview."""
    day = report["day"]
    audit = report.get("audit") or {}
    edition = report.get("history") or {}
    # A listing with no first trade can be cleared by the quote feed but
    # cannot participate in historical cross-sections without a closing bar.
    return (report.get("preliminary") is False and report.get("step") == 4
            and not report.get("waitingFor") and not report.get("pendingActions")
            and not edition.get("missingDaily")
            and edition.get("directoryDay") == day and bool(edition.get("edition"))
            and (edition.get("membershipVerified") or bool(edition.get("pendingListings")))
            and audit.get("day") == day and audit.get("signature") == report["signature"]
            and audit.get("symbols") == report["total"] and audit.get("ranked") == report["samples"]
            and audit.get("checked") == len(history.PERIODS) * report["total"]
            and audit.get("selected") == report["counts"].get("pass", 0))


def recover(root):
    """Resume after a crash. SQLite decides whether the last replacement committed."""
    marker = journal(root)
    if not marker.is_file():
        return
    stage = marker.parent
    state = read_json(marker)
    latest = read_json(root / "latest.json") if not (stage / "latest.json").exists() else None
    committed = (latest and latest.get("history", {}).get("edition") == state["edition"]
                 and latest.get("signature") == state["signature"] and history.archived(root, latest))
    if committed and "handoff" in state:
        # Reruns share an edition. Its existence alone cannot prove the most
        # recent file replacement committed. Older journals lack this marker.
        with closing(history.read(root)) as db:
            committed = (db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='screen_handoff'").fetchone()
                         and db.execute("SELECT token FROM screen_handoff").fetchone() == (state["handoff"],))
    if not committed:
        # A missing source means replace() succeeded. Do not write to an
        # untouched file, which may still be open in a spreadsheet application.
        for name in reversed(FILES):
            if (stage / name).exists():
                continue
            if name in state["prior"]:
                atomic(root / name, (stage / "previous" / name).read_bytes())
            else:
                (root / name).unlink(missing_ok=True)
    marker.unlink()


def install(root, snapshot, pool, quotes, report, *, clock=time.time):
    """Replace the JSON pointer last and leave the edition uncommitted until then."""
    marker = journal(root)
    stage, prior = marker.parent, []
    if marker.exists():
        raise ValueError("上次选股发布仍需恢复")
    handoff = uuid4().hex
    for name in FILES:
        if (root / name).is_file():
            target = stage / "previous" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, target)
            prior.append(name)

    def replace_exports(edition, _db):
        report["history"].update(edition)
        if not verified(report):
            raise ValueError("缺少当日终核凭据")
        save_report(stage, report)
        save_json(marker, dict(edition=edition["edition"], signature=report["signature"], prior=prior,
                               handoff=handoff))
        for name in FILES:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (stage / name).replace(root / name)

    def seal(db, index, created):
        db.execute("CREATE TABLE IF NOT EXISTS screen_handoff(id INTEGER PRIMARY KEY, token TEXT NOT NULL)")
        db.execute("INSERT OR REPLACE INTO screen_handoff VALUES (1,?)", (handoff,))
        if created:
            history.stage_release(db, index, report)
        signal = screen_review.record(db, report)
        # A slow verification or write must not move the replay window back.
        # Retries keep the original edition, timestamp and signal proof.
        if created:
            available = history.stamp_release(db, index, report, clock)
            screen_review.bind_availability(db, report, signal, available)

    try:
        history.publish(root, snapshot, pool, quotes, report, before_commit=replace_exports, seal=seal)
    except BaseException:
        recover(root)
        raise
    marker.unlink()
