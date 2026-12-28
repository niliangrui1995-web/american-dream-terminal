"""Commit a verified edition and its legacy exports under the screen writer lock."""
import shutil

import point_in_time as history
import screen_review
from screen_data import atomic, read_json, save_json

FILES = ("rps.parquet", "screen.csv", "review.csv", "selected.csv",
         "price_review.csv", "audit/results.json", "latest.json")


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


def install(root, snapshot, pool, quotes, report):
    """Replace the JSON pointer last and leave the edition uncommitted until then."""
    marker = journal(root)
    stage, prior = marker.parent, []
    if marker.exists():
        raise ValueError("上次选股发布仍需恢复")
    for name in FILES:
        if (root / name).is_file():
            target = stage / "previous" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, target)
            prior.append(name)

    def replace_exports(edition, db):
        report["history"].update(edition)
        if not verified(report):
            raise ValueError("缺少当日终核凭据")
        screen_review.record(db, report)
        save_report(stage, report)
        save_json(marker, dict(edition=edition["edition"], signature=report["signature"], prior=prior))
        for name in FILES:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (stage / name).replace(root / name)

    try:
        history.publish(root, snapshot, pool, quotes, report, before_commit=replace_exports)
    except BaseException:
        recover(root)
        raise
    marker.unlink()
