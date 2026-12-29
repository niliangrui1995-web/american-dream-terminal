"""Immutable daily cross-sections. Missing rankings remain unknown.

A completed observation is identified by (trading day, publication time,
security ID). A later rerun is a new edition, never a revision in place.
"""
from contextlib import closing
from datetime import date, datetime, time
import hashlib
import json
import math
import sqlite3
from zoneinfo import ZoneInfo

import numpy as np

import security_master as ids

NY = ZoneInfo("America/New_York")
SCHEMA = """
CREATE TABLE IF NOT EXISTS editions(
 id INTEGER PRIMARY KEY, day TEXT NOT NULL, available INTEGER NOT NULL,
 signature TEXT NOT NULL, directory_day TEXT NOT NULL, action_day TEXT NOT NULL,
 size INTEGER NOT NULL, eligible INTEGER NOT NULL, digest TEXT NOT NULL,
 UNIQUE(day,signature,digest));
CREATE INDEX IF NOT EXISTS edition_day ON editions(day,available);
"""
MEMBERS = """
CREATE TABLE IF NOT EXISTS members(
 edition INTEGER NOT NULL REFERENCES editions(id), sid TEXT NOT NULL, symbol TEXT NOT NULL,
 name TEXT NOT NULL, status TEXT NOT NULL, volume REAL, close REAL,
 r50 INTEGER, r120 INTEGER, r250 INTEGER, stamp TEXT, source TEXT, reason TEXT,
 PRIMARY KEY(edition,sid), UNIQUE(edition,symbol)
) WITHOUT ROWID;
"""
PERIODS = (50, 120, 250)


def path(root):
    return root / "point_in_time.sqlite3"


def read(root):
    return sqlite3.connect(path(root).resolve().as_uri() + "?mode=ro", uri=True)


def end_of(day):
    return int(datetime.combine(date.fromisoformat(day), time.max, NY).timestamp())


def signature(root, day):
    """Only earlier inputs affect today's computation. Exclude its own publication."""
    if not path(root).is_file():
        return 0
    with closing(read(root)) as db:
        return db.execute("""SELECT coalesce(max(id),0) FROM editions
                             WHERE day<? AND available<=?""", (day, end_of(day))).fetchone()[0]


def sid_of(item):
    return item.get("securityId") or ids.issue_id(item["id"], item.get("name", ""),
        item.get("category", ""), item.get("exchange", ""), item.get("issueStart", "0001-01-01"))


def check_membership(snapshot, day, pool, *, preview=False, pending=()):
    """Unresolved gaps may appear in a preview, never in an official ranking."""
    if not getattr(snapshot, "directory_day", ""):
        return 0
    if snapshot.directory_day != day:
        raise ValueError("不能用其他日期的证券目录确认股票池")
    import daily_store as store
    missing = ["s:" + symbol for symbol in pending]
    for symbol, item in pool.items():
        key = item["id"]
        observed = snapshot.issues.get(key)
        if not observed or observed.sid != sid_of(item) or observed.status == ids.ABSENT:
            raise ValueError(symbol + " 当日股票池的身份不匹配")
        if not observed.status and item["last"] != day:
            missing.append(key)
    if not missing:
        return 0
    confirmed = set()
    if snapshot.dbfile.is_file():
        import session_evidence
        with store.connect(snapshot.dbfile) as db:
            confirmed = {r[0] for r in db.execute(
                "SELECT ticker FROM checked WHERE day=? AND source='quote' AND result='empty'", (day,))}
            confirmed.update(session_evidence.confirmed(db, day, snapshot.issues))
    gaps = sorted(set(missing) - confirmed)
    if gaps and not preview:
        raise ValueError(f"尚有 {len(gaps)} 只股票缺少当日日线且未确认无成交，暂停发布排名，"
                         + "、".join(k[2:] for k in gaps[:5]))
    return len(gaps)


def unrepresented(snapshot, root):
    """An IPO may be in today's exchange file before it prints its very first bar."""
    pending = {k: dict(id=k, symbol=k[2:], name=issue.name, category=ids.trading_category(issue))
               for k, issue in getattr(snapshot, "issues", {}).items()
               if not issue.status and k not in snapshot.items}
    if not pending:
        return []
    from types import SimpleNamespace
    from screen_data import stocks
    return sorted(stocks(SimpleNamespace(items=pending), root))


def pack_ranks(row):
    out = []
    for n in PERIODS:
        value = row["rps"+str(n)]
        if value is not None and not 0 <= value <= 100:
            raise ValueError("历史强度值越界")
        out.append(round(value*10) if value is not None else None)
    return out


def checksum(records):
    return hashlib.sha256(json.dumps(records, allow_nan=False, ensure_ascii=False).encode()).hexdigest()


def initialize(db):
    """Migrate legacy signals into observations, preserving dated prices and ranks.

    Verify each old edition first. A damaged archive must cause a rollback,
    never a new digest certifying the damaged observations.
    """
    db.executescript(SCHEMA + MEMBERS)
    fields = tuple(r[1] for r in db.execute("PRAGMA table_info(members)"))
    current = ("edition", "sid", "symbol", "name", "status", "volume", "close",
               "r50", "r120", "r250", "stamp", "source", "reason")
    if fields == current:
        return
    if len(fields) != 14 or fields[:5] + fields[6:] != current:
        raise ValueError("无法识别历史行情的表结构")
    db.execute("PRAGMA secure_delete=ON")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("ALTER TABLE members RENAME TO old_members")
        db.execute(MEMBERS)
        for index, size, digest in db.execute("SELECT id,size,digest FROM editions").fetchall():
            records = db.execute("SELECT * FROM old_members WHERE edition=? ORDER BY symbol",
                                 (index,)).fetchall()
            if len(records) != size or checksum([r[1:] for r in records]) != digest:
                raise ValueError("旧版历史快照内容与记录不一致")
            new = [(*r[1:4], "observed", *r[6:11], None, None, "") for r in records]
            traded = sum(bool(r[4] and r[4] > 0) for r in new)
            db.executemany("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           ((index, *r) for r in new))
            db.execute("UPDATE editions SET eligible=?, digest=? WHERE id=?", (traded, checksum(new), index))
        db.execute("DROP TABLE old_members")


def verified_members(db, index, size, digest):
    """Check the exact edition, including changes that leave its count intact."""
    members = db.execute("SELECT * FROM members WHERE edition=? ORDER BY symbol", (index,)).fetchall()
    if len(members) != size:
        raise ValueError("历史快照缺少证券")
    if checksum([tuple(r)[1:] for r in members]) != digest:
        raise ValueError("历史快照内容与记录不一致")
    return members


def archived(root, report):
    """Validate a committed screen even when a newer edition exists for the day."""
    meta = report.get("history") or {}
    if not meta.get("edition") or not path(root).is_file():
        return False
    with closing(read(root)) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT day,signature,digest,size FROM editions WHERE id=?",
                         (meta["edition"],)).fetchone()
        if row != (report["day"], report["signature"], meta.get("digest"), report["total"]):
            return False
        try:
            members = verified_members(db, meta["edition"], report["total"], meta["digest"])
            # The edition may be intact but latest.json may be from another run.
            by_symbol = {r["symbol"]: r for r in report["rows"]}
            if len(by_symbol) != len(members) or len(by_symbol) != len(report["rows"]):
                return False
            for member in members:
                r = by_symbol[member[2]]
                today = r["last"] == report["day"]
                if (member[1] != r["securityId"] or member[4:10] != (
                        r["status"], r["volume"] if today else None, r["close"] if today else None,
                        *pack_ranks(r)) or member[12] != " / ".join(r["issues"])):
                    return False
        except (KeyError, IndexError, TypeError, ValueError):
            return False
        return True


def publish(root, snapshot, pool, quotes, payload, *, before_commit=None):
    """Persist the full universe including rejected and nontrading constituents."""
    day, available = payload["day"], payload["generated"]
    edition = getattr(snapshot, "directory_day", "")
    pending = unrepresented(snapshot, root)
    if pending:
        edition = ""
    records = []
    eligible = 0
    for r in payload["rows"]:
        s = r["symbol"]
        item, quote = pool[s], quotes.get(s, {})
        sid = sid_of(item)
        if r.get("securityId") != sid:
            raise ValueError("选股与档案的证券身份不一致")
        valid = (r["last"] == day and r["volume"] > 0 and not item.get("identityIssue")
                 and not r.get("identityIssue") and item.get("issueStart", "") <= day)
        if quote and (quote.get("asof") != day or quote.get("securityId") != sid):
            if valid:
                raise ValueError("对照行情日期或证券身份与当期档案冲突")
            quote = {}
        if quote.get("source") == "tencent_us":
            seen = datetime.strptime(quote.get("time", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=NY)
            if seen.date().isoformat() != day or seen.timestamp() > available:
                raise ValueError("收盘行情的采样日期或可用时间与当期档案冲突")
        if r["status"] == "pass" and (not valid or r["issues"]):
            raise ValueError("不可验证的证券不能发布入选记录")
        eligible += int(valid)
        records.append((sid, s, item["name"], r["status"],
                        float(r["volume"]) if r["last"] == day else None,
                        float(r["close"]) if r["last"] == day and r["close"] is not None else None,
                        *pack_ranks(r), quote.get("time"),
                        quote.get("source"), " / ".join(r["issues"])))
    if len(records) != len(pool) or len({r[0] for r in records}) != len(pool):
        raise ValueError("股票池缺失或重复")
    records.sort(key=lambda r: r[1])
    digest = checksum(records)
    target = path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target, timeout=10)) as db:
        initialize(db)
        with db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("""INSERT OR IGNORE INTO editions
                    (day,available,signature,directory_day,action_day,size,eligible,digest)
                    VALUES (?,?,?,?,?,?,?,?)""", (day, available, payload["signature"], edition,
                    payload["eventsThrough"], len(records), eligible, digest))
            if cur.rowcount:
                index = cur.lastrowid
                db.executemany("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               ((index, *r) for r in records))
            else:
                index = db.execute("""SELECT id FROM editions WHERE day=? AND signature=? AND digest=?""",
                                   (day, payload["signature"], digest)).fetchone()[0]
            verified_members(db, index, len(records), digest)
            result = dict(edition=index, directoryDay=getattr(snapshot, "directory_day", ""),
                          traded=eligible, membershipVerified=day == edition,
                          pendingListings=pending, digest=digest)
            if before_commit:
                before_commit(result, db)
        return result


def replay(root, day, *, known_at=None):
    """Select only a recorded edition knowable at the requested decision timestamp."""
    if not path(root).is_file():
        return None
    cutoff = end_of(day) if known_at is None else known_at
    with closing(read(root)) as db:
        db.row_factory = sqlite3.Row
        edition = db.execute("""SELECT * FROM editions WHERE day=? AND directory_day=day
              AND action_day>=day AND available<=? ORDER BY available DESC,id DESC LIMIT 1""",
                             (day, cutoff)).fetchone()
        if edition is None:
            return None
        members = verified_members(db, edition["id"], edition["size"], edition["digest"])
        rows = []
        for member in members:
            if len(member) != 13:
                raise ValueError("请先运行一次最新选股以升级历史档案")
            r = dict(member)
            for n in PERIODS:
                v = r.pop("r"+str(n))
                r["rps"+str(n)] = None if v is None else v / 10.
            rows.append(r)
        return {**dict(edition), "rows": rows}


def history_span(dates, available):
    """Missing pre-archive sessions are not failed jobs or reconstructed constituents."""
    prior = list(dates[:-1])
    recorded = set(available)
    gaps = [d for d in prior if available and d >= available[0] and d not in recorded]
    return dict(priorDays=len(available), possiblePrior=len(prior),
                firstPrior=available[0] if available else None, lastPrior=available[-1] if available else None,
                gapsSinceFirst=len(gaps), lastGap=gaps[-1] if gaps else None)


def load_inputs(root, pool, rows, dates, t, cuts, x, ranks):
    """Use only historical ranks from the same security and comparable traded volume."""
    day = dates[-1]
    mapping = {sid_of(a): j for j, a in enumerate(pool.values())}
    days = []
    if not path(root).is_file():
        return history_span(dates, days)
    positions = {d: i for i, d in enumerate(dates)}
    with closing(read(root)) as db:
        archived = [r[0] for r in db.execute("""SELECT DISTINCT day FROM editions
               WHERE day>=? AND day<? AND directory_day=day AND available<=? ORDER BY day""",
               (dates[0], day, end_of(day)))]
    for d in archived:
        if d not in positions:
            continue
        section = replay(root, d, known_at=end_of(day))
        if not section:
            continue
        days.append(d)
        when = positions[d]
        for r in section["rows"]:
            j = mapping.get(r["sid"])
            if j is None:
                continue
            start, stop = cuts[j:j+2]
            i = start + np.searchsorted(t[start:stop], when)
            if i == stop or t[i] != when or not x["v"][i] > 0:
                continue
            current = rows[j]
            if current.get("continuityFrom", "") > d:
                continue
            splits = current.get("shareSteps", ())
            multiplier = math.prod(1./ratio for ex, ratio in splits if d < ex <= day)
            # Revisions beyond split rounding invalidate the old observation.
            if not r["volume"] or not math.isclose(r["volume"] * multiplier, x["v"][i],
                                                  abs_tol=1., rel_tol=1e-6):
                continue
            for n in PERIODS:
                v = r["rps"+str(n)]
                if v is not None:
                    ranks[n][when, j] = round(v*10)
    return history_span(dates, days)


def coverage(root):
    if not path(root).is_file():
        return []
    with closing(read(root)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("""SELECT day,available,size,eligible,directory_day,
              action_day FROM editions WHERE id IN (SELECT max(id) FROM editions GROUP BY day)
              ORDER BY day DESC""")]


def main():
    import argparse
    from market_paths import ROOT
    parser = argparse.ArgumentParser(description="回看各日已经留存的股票池、日线和排名")
    parser.add_argument("--day", type=date.fromisoformat, help="美东交易日期 YYYY-MM-DD")
    parser.add_argument("--known-at", type=datetime.fromisoformat, help="决策时间，带时区的 ISO 8601")
    parser.add_argument("--symbol", help="只显示该代码在指定日期的记录")
    args = parser.parse_args()
    root = ROOT / "data" / "screening"
    if not args.day:
        print(json.dumps(coverage(root), ensure_ascii=False, indent=2))
        return
    if args.known_at and args.known_at.tzinfo is None:
        parser.error("必须指定决策时间的时区")
    when = int(args.known_at.timestamp()) if args.known_at else None
    result = replay(root, args.day.isoformat(), known_at=when)
    if not result:
        raise SystemExit("当时没有已留存并可核验的完整快照，无法回放")
    if args.symbol:
        result["rows"] = [r for r in result["rows"] if r["symbol"] == args.symbol.strip().upper()]
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
