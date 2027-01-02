"""Immutable daily cross-sections. Missing rankings remain unknown.

A completed observation is identified by (trading day, publication time,
security ID). A later rerun is a new edition, never a revision in place.
"""
from contextlib import closing
from datetime import date, datetime, time
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import numpy as np

import security_master as ids
import screen_pool

NY = ZoneInfo("America/New_York")
SCHEMA = """
CREATE TABLE IF NOT EXISTS editions(
 id INTEGER PRIMARY KEY, day TEXT NOT NULL, available INTEGER NOT NULL,
 signature TEXT NOT NULL, directory_day TEXT NOT NULL, action_day TEXT NOT NULL,
 size INTEGER NOT NULL, eligible INTEGER NOT NULL, digest TEXT NOT NULL,
 UNIQUE(day,signature,digest));
CREATE INDEX IF NOT EXISTS edition_day ON editions(day,available);
CREATE TABLE IF NOT EXISTS cap_universes(
 edition INTEGER PRIMARY KEY REFERENCES editions(id), minimum INTEGER NOT NULL,
 years INTEGER NOT NULL, amounts TEXT NOT NULL, starts TEXT NOT NULL, proof TEXT NOT NULL);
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
MEMBER_FIELDS = ("edition", "sid", "symbol", "name", "status", "volume", "close",
                 "r50", "r120", "r250", "stamp", "source", "reason")
# An explicitly declared external universe is usable for historical observations
# without being passed off as an independently checked exchange directory.
OBSERVABLE = "(directory_day=day OR (directory_day='' AND signature LIKE 'import:external:%'))"


def path(root):
    return root / "point_in_time.sqlite3"


def read(root):
    return sqlite3.connect(path(root).resolve().as_uri() + "?mode=ro", uri=True)


def end_of(day):
    return int(datetime.combine(date.fromisoformat(day), time.max, NY).timestamp())


def _scope(db, minimum):
    """Old full-market editions stay replayable but cannot supply capped ranks."""
    if minimum is None:
        return "", ()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cap_universes'").fetchone():
        return " AND 0", ()
    return (" AND id IN (SELECT edition FROM cap_universes WHERE minimum=? AND years=?)",
            (minimum, screen_pool.MIN_LISTING_YEARS))


def signature(root, day, *, minimum=None):
    """Only earlier inputs affect today's computation. Exclude its own publication."""
    if not path(root).is_file():
        return 0
    with closing(read(root)) as db:
        condition, args = _scope(db, minimum)
        return db.execute("""SELECT coalesce(max(id),0) FROM editions
                             WHERE day<? AND available<=?""" + condition, (day, end_of(day), *args)).fetchone()[0]


def sid_of(item):
    return item.get("securityId") or ids.issue_id(item["id"], item.get("name", ""),
        item.get("category", ""), item.get("exchange", ""), item.get("issueStart", "0001-01-01"))


def _absences(snapshot, day, root, *, verify=False):
    """Separate legacy receipts from those sufficient to archive a pre-trade listing."""
    if not snapshot.dbfile.is_file():
        return set(), set()
    import daily_store as store
    import market_cap
    import session_evidence
    with store.connect(snapshot.dbfile) as db:
        db.execute("BEGIN")
        empty, halted = session_evidence.no_trade(db, day, snapshot.issues, root=root)
        bound = set()
        if verify and empty:
            receipts = session_evidence.empty_receipts(db, day)
            bound.update(k for k in empty if receipts.get(k) and receipts[k] == snapshot.issues[k].sid)
        if verify and halted:
            bound.update(session_evidence.confirmed(db, day, snapshot.issues, strict=True))
    # A validated positive print can arrive after the last updater pass.
    # It vetoes an absence but never manufactures the missing daily bar.
    confirmed = (empty | halted) - market_cap.screen_closes(snapshot, day).keys()
    return confirmed, confirmed & bound


def membership_gaps(snapshot, day, pool, *, pending=(), root=None):
    """Return precisely the symbols that still need a daily bar for this pool."""
    if not getattr(snapshot, "directory_day", ""):
        return []
    if snapshot.directory_day != day:
        raise ValueError("不能用其他日期的证券目录确认股票池")
    missing = ["s:" + symbol for symbol in pending]
    for symbol, item in pool.items():
        key = item["id"]
        observed = snapshot.issues.get(key)
        if not observed or observed.sid != sid_of(item) or observed.status == ids.ABSENT:
            raise ValueError(symbol + " 当日股票池的身份不匹配")
        if not observed.status and item["last"] != day:
            missing.append(key)
    if not missing:
        return []
    confirmed, _ = _absences(snapshot, day, root)
    return sorted(k[2:] for k in set(missing) - confirmed)


def check_membership(snapshot, day, pool, *, preview=False, pending=(), root=None, expected=None):
    """Unresolved gaps may appear in a preview, never in an official ranking."""
    gaps = membership_gaps(snapshot, day, pool, pending=pending, root=root)
    if gaps and not preview:
        raise ValueError(f"尚有 {len(gaps)} 只股票缺少当日日线且未确认无成交，暂停发布排名，"
                         + "、".join(gaps[:5]))
    if expected is not None and gaps != expected:
        raise ValueError("选股池待补日线明细已变化，请重新选股")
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
    return sorted(stocks(SimpleNamespace(items=pending, issues=snapshot.issues,
                                        directory_day=getattr(snapshot, "directory_day", "")), root))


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


def _legacy(db):
    fields = tuple(r[1] for r in db.execute("PRAGMA table_info(members)"))
    if fields == MEMBER_FIELDS:
        return False
    if len(fields) != 14 or fields[:5] + fields[6:] != MEMBER_FIELDS:
        raise ValueError("无法识别历史行情的表结构")
    return True


def ensure_current(root):
    """Run under the existing writer lock, before even a preview reads historical ranks."""
    target = path(root)
    if not target.is_file():
        return
    try:
        with closing(read(root)) as source:
            if not _legacy(source):
                return
            # SQLite backup includes committed WAL pages. Preserve the exact
            # pre-migration database before any schema or record is changed.
            with TemporaryDirectory(dir=root, prefix=".history-") as tmp:
                backup = Path(tmp) / target.name
                with closing(sqlite3.connect(backup)) as dest:
                    source.backup(dest)
                with backup.open("rb") as f:
                    digest = hashlib.file_digest(f, "sha256").hexdigest()
                backup.replace(target.with_name(f"{target.stem}.legacy-{digest}.sqlite3"))
        with closing(sqlite3.connect(target, timeout=10)) as db:
            initialize(db)
    except (OSError, sqlite3.OperationalError) as error:
        raise ValueError("旧历史档案升级受阻，请关闭占用程序，在可写目录运行 screener.py --offline") from error


def initialize(db):
    """Migrate legacy signals into observations, preserving dated prices and ranks.

    Verify each old edition first. A damaged archive must cause a rollback,
    never a new digest certifying the damaged observations.
    """
    db.executescript(SCHEMA + MEMBERS)
    if not _legacy(db):
        return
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


def _pool_criteria(db, index, digest, size, day):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cap_universes'").fetchone():
        return None, None, None, None
    record = db.execute("SELECT minimum,years,amounts,starts,proof FROM cap_universes WHERE edition=?",
                        (index,)).fetchone()
    if not record:
        return None, None, None, None
    minimum, years, amounts, starts, proof = record
    amounts, starts = json.loads(amounts), json.loads(starts)
    if (not isinstance(amounts, list) or not isinstance(starts, list) or len(amounts) != size or len(starts) != size
            or type(minimum) is not int or minimum <= 0 or type(years) is not int or years <= 0
            or any(type(v) is not int or not minimum <= v <= screen_pool.MAX_USD for v in amounts)
            or any(not screen_pool.seasoned(start, day, years) for start in starts)
            or checksum([index, digest, day, minimum, years, amounts, starts]) != proof):
        raise ValueError("历史股票池的市值或上市年限与归档不一致")
    return minimum, years, amounts, starts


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
            if report.get("meta", {}).get("capUniverse"):
                criteria = _pool_criteria(db, meta["edition"], meta["digest"], len(members), report["day"])
                if criteria != (report["meta"]["minMarketCap"], report["meta"]["minListingYears"],
                                [by_symbol[m[2]]["marketCap"] for m in members],
                                [by_symbol[m[2]]["first"] for m in members]):
                    return False
            carried = set(meta.get("priorCloseOnly", ()))
            for member in members:
                r = by_symbol[member[2]]
                today = r["last"] == report["day"]
                close = r["close"] if today and member[2] not in carried else None
                if (member[1] != r["securityId"] or member[4:10] != (
                        r["status"], r["volume"] if today else None, close,
                        *pack_ranks(r)) or member[12] != " / ".join(r["issues"])):
                    return False
        except (KeyError, IndexError, TypeError, ValueError):
            return False
        return True


def _membership(signature, confirmed):
    if signature.startswith("import:external:"):
        return "external"
    if signature.startswith("import:") and not signature.startswith("import:directory:"):
        return "legacy-import"
    return "directory" if confirmed else "unverified"


def stage_release(db, index, report):
    """Record generation and verification before sealing the first publication."""
    generated, verified = report["generated"], report["verifiedAt"]
    if verified < generated:
        raise ValueError("终核完成时间早于计算时间")
    db.execute("""CREATE TABLE IF NOT EXISTS release_times(
        edition INTEGER PRIMARY KEY REFERENCES editions(id),
        generated INTEGER NOT NULL, verified INTEGER NOT NULL)""")
    db.execute("INSERT INTO release_times VALUES (?,?,?)", (index, generated, verified))


def stamp_release(db, index, report, clock):
    """Take the final timestamp after file replacement and signal verification."""
    visible = max(report["verifiedAt"], math.ceil(clock()))
    db.execute("UPDATE editions SET available=? WHERE id=?", (visible, index))
    return visible


def publish(root, snapshot, pool, quotes, payload, *, before_commit=None, seal=None):
    """Persist the complete decision universe including rejected constituents."""
    day, available = payload["day"], payload["generated"]
    evidence = payload.get("history") or {}
    if evidence.get("missingDaily"):
        raise ValueError("仍有待补日线，不能归档为正式选股")
    carried = set(evidence.get("priorCloseOnly", ()))
    edition = getattr(snapshot, "directory_day", "")
    meta = payload.get("meta", {})
    minimum = meta["minMarketCap"] if meta.get("capUniverse") else None
    # A listing without a first daily print cannot supply a verified closing
    # cap. Its receipts remain in the market archive outside this universe.
    pending = unrepresented(snapshot, root) if minimum is None else []
    if pending and edition == day:
        # A pre-trade listing has no price, rank or row to archive. Only
        # re-enable the other members' ranks with each absence bound to a SID.
        confirmed, bound = _absences(snapshot, day, root, verify=True)
        keys = {"s:" + symbol for symbol in pending}
        if pending != evidence.get("pendingListings") or not keys <= confirmed:
            raise ValueError("未有首根日线的证券或其无成交凭据已变化")
        if not keys <= bound:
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
        # An earlier sale remains in the immutable source, never as this
        # day's price or rank in a historical cross-section.
        if day in item.get("priorCloseDays", ()) and s not in carried:
            raise ValueError("归档缺少 CTA 仅有前收的核验记录")
        ranks = pack_ranks(r)
        if s in carried and (r["status"] != "review" or not r["issues"] or
                             any(value is not None for value in ranks)):
            raise ValueError("CTA 仅有前收的证券不得参加当日排名")
        eligible += int(valid)
        records.append((sid, s, item["name"], r["status"],
                        float(r["volume"]) if r["last"] == day else None,
                        float(r["close"]) if r["last"] == day and r["close"] is not None and s not in carried else None,
                        *ranks, quote.get("time"),
                        quote.get("source"), " / ".join(r["issues"])))
    if len(records) != len(pool) or len({r[0] for r in records}) != len(pool):
        raise ValueError("股票池缺失或重复")
    records.sort(key=lambda r: r[1])
    digest = checksum(records)
    if minimum is not None:
        years = meta.get("minListingYears")
        ordered = sorted(payload["rows"], key=lambda r: r["symbol"])
        amounts = [r.get("marketCap") for r in ordered]
        starts = [screen_pool.history_start(pool[r["symbol"]]) for r in ordered]
        if (type(minimum) is not int or minimum <= 0 or years != screen_pool.MIN_LISTING_YEARS
                or any(type(v) is not int or not minimum <= v <= screen_pool.MAX_USD for v in amounts)
                or any(not screen_pool.seasoned(s, day, years) or s != r["first"] for s, r in zip(starts, ordered))):
            raise ValueError("不能归档市值或上市年限不符合条件的股票池")
    target = path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    ensure_current(root)
    with closing(sqlite3.connect(target, timeout=10)) as db:
        initialize(db)
        with db:
            # Acquire the rollback-journal commit lock before choosing a local
            # publication time. A concurrent reader must not backdate a release
            # by making the commit wait after its timestamp was sampled.
            db.execute("BEGIN EXCLUSIVE" if seal else "BEGIN IMMEDIATE")
            cur = db.execute("""INSERT OR IGNORE INTO editions
                    (day,available,signature,directory_day,action_day,size,eligible,digest)
                    VALUES (?,?,?,?,?,?,?,?)""", (day, available, payload["signature"], edition,
                    payload["eventsThrough"], len(records), eligible, digest))
            created = bool(cur.rowcount)
            if created:
                index = cur.lastrowid
                db.executemany("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               ((index, *r) for r in records))
            else:
                index = db.execute("""SELECT id FROM editions WHERE day=? AND signature=? AND digest=?""",
                                   (day, payload["signature"], digest)).fetchone()[0]
            verified_members(db, index, len(records), digest)
            if minimum is not None:
                if created:
                    proof = checksum([index, digest, day, minimum, years, amounts, starts])
                    db.execute("INSERT INTO cap_universes VALUES (?,?,?,?,?,?)",
                               (index, minimum, years, json.dumps(amounts), json.dumps(starts), proof))
                if _pool_criteria(db, index, digest, len(records), day) != (minimum, years, amounts, starts):
                    raise ValueError("同一版历史排名的股票池依据不一致")
            result = dict(edition=index, directoryDay=getattr(snapshot, "directory_day", ""),
                          traded=eligible, membershipVerified=day == edition,
                          membershipSource=_membership(payload["signature"], day == edition),
                          pendingListings=pending, digest=digest)
            if before_commit:
                before_commit(result, db)
            if seal:
                seal(db, index, created)
        return result


def replay(root, day, *, known_at=None, minimum=None):
    """Select only a recorded edition knowable at the requested decision timestamp."""
    if not path(root).is_file():
        return None
    cutoff = end_of(day) if known_at is None else known_at
    with closing(read(root)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        condition, args = _scope(db, minimum)
        edition = db.execute(f"""SELECT * FROM editions WHERE day=? AND {OBSERVABLE}
              AND action_day>=day AND available<=? {condition} ORDER BY available DESC,id DESC LIMIT 1""",
                             (day, cutoff, *args)).fetchone()
        if edition is None:
            return None
        timing = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='release_times'").fetchone():
            timing = db.execute("SELECT generated,verified FROM release_times WHERE edition=?",
                                (edition["id"],)).fetchone()
        if timing and not timing["generated"] <= timing["verified"] <= edition["available"]:
            raise ValueError("历史快照的计算、终核和发布时间不一致")
        members = verified_members(db, edition["id"], edition["size"], edition["digest"])
        floor, years, amounts, starts = _pool_criteria(db, edition["id"], edition["digest"], edition["size"], day)
        rows = []
        for i, member in enumerate(members):
            if len(member) != 13:
                raise ValueError("旧历史档案请先在可写目录运行 screener.py --offline 升级")
            r = dict(member)
            if amounts is not None:
                r["marketCap"] = amounts[i]
                r["first"] = starts[i]
            for n in PERIODS:
                v = r.pop("r"+str(n))
                r["rps"+str(n)] = None if v is None else v / 10.
            rows.append(r)
        origin = _membership(edition["signature"], edition["directory_day"] == day)
        basis = "publication" if timing else "source" if edition["signature"].startswith("import:") else "legacy-generated"
        return dict(edition, rows=rows, minMarketCap=floor, minListingYears=years,
                    membershipVerified=origin == "directory", membershipSource=origin,
                    availabilityBasis=basis, generatedAt=timing["generated"] if timing else None,
                    verifiedAt=timing["verified"] if timing else None)


def history_span(dates, available):
    """Missing pre-archive sessions are not failed jobs or reconstructed constituents."""
    prior = list(dates[:-1])
    recorded = set(available)
    gaps = [d for d in prior if available and d >= available[0] and d not in recorded]
    return dict(priorDays=len(available), possiblePrior=len(prior),
                firstPrior=available[0] if available else None, lastPrior=available[-1] if available else None,
                gapsSinceFirst=len(gaps), lastGap=gaps[-1] if gaps else None)


def load_inputs(root, pool, rows, dates, t, cuts, x, ranks, *, minimum=None):
    """Use only historical ranks from the same security and comparable traded volume."""
    day = dates[-1]
    mapping = {sid_of(a): j for j, a in enumerate(pool.values())}
    days = []
    if not path(root).is_file():
        return history_span(dates, days)
    positions = {d: i for i, d in enumerate(dates)}
    with closing(read(root)) as db:
        condition, args = _scope(db, minimum)
        archived = [r[0] for r in db.execute(f"""SELECT DISTINCT day FROM editions
               WHERE day>=? AND day<? AND {OBSERVABLE} AND available<=? {condition} ORDER BY day""",
               (dates[0], day, end_of(day), *args))]
    for d in archived:
        if d not in positions:
            continue
        section = replay(root, d, known_at=end_of(day), minimum=minimum)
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
