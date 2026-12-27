"""Immutable daily cross-sections. Missing float or ranks remain unknown.

A completed observation is identified by (trading day, publication time,
security ID). A later rerun is a new edition, never a revision in place.
"""
from collections import defaultdict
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
CREATE TABLE IF NOT EXISTS members(
 edition INTEGER NOT NULL REFERENCES editions(id), sid TEXT NOT NULL, symbol TEXT NOT NULL,
 name TEXT NOT NULL, status TEXT NOT NULL, shares INTEGER, volume REAL, close REAL,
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


def guard_classes(day, pool, quotes):
    """Check share units only. Different classes always retain their own prices and rankings."""
    checked = quotes.copy()
    totals = defaultdict(list)
    for symbol, item in pool.items():
        record = quotes.get(symbol)
        if not record or record.get("asof") != day or record.get("note"):
            continue
        shares, total = record.get("shares"), record.get("total")
        if (type(shares) is not int or type(total) is not int or
                not 0 < shares <= total < 2**63):
            checked[symbol] = dict(record, shares=None, note="流通股数或总股数单位无效")
            continue
        cik = item.get("issuerCik")
        if (cik and not item.get("identityIssue") and
                record.get("securityId", sid_of(item)) == sid_of(item)):
            totals[cik, record.get("source"), total].append(symbol)
    for (_, _, total), symbols in totals.items():
        if len(symbols) > 1 and sum(quotes[s]["shares"] for s in symbols) > total:
            # Only compare classes whose provider reports the very same total.
            # When an independently disqualified class is already out, do not
            # let it disqualify a different, otherwise consistent class.
            for symbol in symbols:
                checked[symbol] = dict(quotes[symbol], shares=None,
                                       note="同一发行人多股类的流通股数合计超过共同总股数，待核实")
    return checked


def check_membership(snapshot, day, pool):
    """Do not release partial rankings while eligible quotes are still arriving."""
    if not getattr(snapshot, "directory_day", ""):
        return
    if snapshot.directory_day != day:
        raise ValueError("不能用其他日期的证券目录确认股票池")
    import daily_store as store
    missing = []
    for symbol, item in pool.items():
        key = item["id"]
        observed = snapshot.issues.get(key)
        if not observed or observed.sid != sid_of(item) or observed.status == ids.ABSENT:
            raise ValueError(symbol + " 当日股票池的身份不匹配")
        if not observed.status and item["last"] != day:
            missing.append(key)
    if not missing:
        return
    confirmed = set()
    if snapshot.dbfile.is_file():
        with store.connect(snapshot.dbfile) as db:
            confirmed = {r[0] for r in db.execute(
                "SELECT ticker FROM checked WHERE day=? AND source='quote' AND result='empty'", (day,))}
    gaps = sorted(set(missing) - confirmed)
    if gaps:
        raise ValueError(f"尚有 {len(gaps)} 只股票缺少当日日线且未确认无成交，暂停发布排名，"
                         + "、".join(k[2:] for k in gaps[:5]))


def unrepresented(snapshot, root):
    """An IPO may be in today's exchange file before it prints its very first bar."""
    pending = {k: dict(id=k, symbol=k[2:], name=issue.name, category=issue.category)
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


def publish(root, snapshot, pool, quotes, payload):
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
                 and item.get("issueStart", "") <= day and r["shares"] is not None)
        if valid and (quote.get("asof") != day or quote.get("shares") != r["shares"] or
                      quote.get("securityId", sid) != sid or not 0 < r["shares"] <= quote["total"]):
            raise ValueError("流通股数的日期、股类或上限不符")
        if valid and quote.get("source") == "tencent_us":
            seen = datetime.strptime(quote.get("time", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=NY)
            if seen.date().isoformat() != day or seen.timestamp() > available:
                raise ValueError("流通股数的采样日期或可用时间与当期档案冲突")
        if r["status"] == "pass" and (not valid or r["issues"]):
            raise ValueError("不可验证的证券不能发布入选记录")
        eligible += int(valid)
        records.append((sid, s, item["name"], r["status"], int(r["shares"]) if valid else None,
                        float(r["volume"]) if r["last"] == day else None,
                        float(r["close"]) if r["last"] == day and r["close"] is not None else None,
                        *pack_ranks(r), quote.get("time"), quote.get("source"), " / ".join(r["issues"])))
    if len(records) != len(pool) or len({r[0] for r in records}) != len(pool):
        raise ValueError("股票池缺失或重复")
    records.sort(key=lambda r: r[1])
    digest = hashlib.sha256(json.dumps(records, allow_nan=False, ensure_ascii=False).encode()).hexdigest()
    target = path(root)
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(target, timeout=10)) as db:
        db.executescript(SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("""INSERT OR IGNORE INTO editions
                    (day,available,signature,directory_day,action_day,size,eligible,digest)
                    VALUES (?,?,?,?,?,?,?,?)""", (day, available, payload["signature"], edition,
                    payload["eventsThrough"], len(records), eligible, digest))
            if cur.rowcount:
                index = cur.lastrowid
                db.executemany("INSERT INTO members VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               ((index, *r) for r in records))
            else:
                index = db.execute("""SELECT id FROM editions WHERE day=? AND signature=? AND digest=?""",
                                   (day, payload["signature"], digest)).fetchone()[0]
        return dict(edition=index, directoryDay=getattr(snapshot, "directory_day", ""),
                    datedFloat=eligible, membershipVerified=day == edition,
                    pendingListings=pending, digest=digest)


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
        members = db.execute("SELECT * FROM members WHERE edition=? ORDER BY symbol",
                            (edition["id"],)).fetchall()
        if len(members) != edition["size"]:
            raise ValueError("历史快照缺少证券")
        raw = [tuple(r)[1:] for r in members]
        digest = hashlib.sha256(json.dumps(raw, allow_nan=False, ensure_ascii=False).encode()).hexdigest()
        if digest != edition["digest"]:
            raise ValueError("历史快照内容与记录不一致")
        rows = []
        for member in members:
            r = dict(member)
            for n in PERIODS:
                v = r.pop("r"+str(n))
                r["rps"+str(n)] = None if v is None else v / 10.
            r["turnover"] = r["volume"] * 100 / r["shares"] if r["shares"] else None
            rows.append(r)
        return {**dict(edition), "rows": rows}


def load_inputs(root, pool, rows, dates, t, cuts, x, ranks):
    """Restore actual historical denominators and exact historical cross-sectional ranks.

    Historical volumes in the current chart use today's share unit. Convert a
    prior float by the actual split ratio, including when the price feed already
    reflected that split. Never use adjusted prices to infer a share count.
    """
    day = dates[-1]
    mapping = {sid_of(a): j for j, a in enumerate(pool.values())}
    saved = 0
    days = 0
    floating = np.full(len(t), np.nan)
    for j, r in enumerate(rows):
        if r["last"] == day and r["shares"] and r["volume"] > 0:
            floating[cuts[j+1]-1] = r["shares"]
    x["capital"] = floating
    if not path(root).is_file():
        return dict(priorDays=0, priorFloats=0)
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
        days += 1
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
            # A later revision of the historical volume is not an excuse to
            # divide by an unrelated share count. Only rounding is tolerated.
            if not r["volume"] or not math.isclose(r["volume"] * multiplier, x["v"][i],
                                                  abs_tol=1., rel_tol=1e-6):
                continue
            if r["shares"]:
                floating[i] = r["shares"] * multiplier
                saved += 1
            for n in PERIODS:
                v = r["rps"+str(n)]
                if v is not None:
                    ranks[n][when, j] = round(v*10)
    return dict(priorDays=days, priorFloats=saved)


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
    from daily_store import ROOT
    parser = argparse.ArgumentParser(description="回看各日已经留存的股票池、股本和排名")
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
