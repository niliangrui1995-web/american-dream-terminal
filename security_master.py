"""Point-in-time security identities, separate from immutable price files.

Each edition records the exact directory date. A name or exchange change is
evidence to investigate, never permission to join two price series. Only
dated listing evidence can release a known identity change automatically.
"""
from contextlib import closing
import csv
from dataclasses import dataclass, replace
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

import listing_continuity
from listing_history import LISTINGS, first_trade

SOURCE = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
SEC = "https://www.sec.gov/files/company_tickers_exchange.json"
EXCHANGES = {"Q": "Nasdaq", "N": "NYSE", "A": "NYSE American", "P": "NYSE Arca",
             "Z": "Cboe BZX", "F": "TXSE"}
DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS editions (
 day TEXT PRIMARY KEY, source TEXT NOT NULL, digest TEXT NOT NULL, count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS firms (
 sid TEXT PRIMARY KEY, ticker TEXT NOT NULL, name TEXT NOT NULL, category TEXT NOT NULL,
 exchange_code TEXT NOT NULL, cik INTEGER, start TEXT NOT NULL, evidence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
 day TEXT NOT NULL, ticker TEXT NOT NULL, sid TEXT NOT NULL REFERENCES firms(sid),
 status TEXT NOT NULL, observed_name TEXT, observed_exchange TEXT, observed_category TEXT,
 observed_cik INTEGER, PRIMARY KEY(day,ticker)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS issue_history ON observations(ticker,day);
CREATE TABLE IF NOT EXISTS decisions(
 day TEXT NOT NULL, ticker TEXT NOT NULL, previous_id TEXT NOT NULL,
 new_id TEXT NOT NULL, effective TEXT NOT NULL, evidence TEXT NOT NULL,
 recorded TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(day,ticker)
);
"""
ABSENT = "当期交易所目录未列出"
RETURNED = "代码重新出现，证券身份待核实"
DIFFERENT = "同代码的证券名称、股类或交易所变更，待核实"
CATALOG_CONFLICT = "增量证券身份与已核实目录不一致，请核对同一版本的证券主档"
CIK_CHANGE = "同代码的发行人 CIK 改变，待核实"
UNRESOLVED = "交易所目录未就绪，暂停合并新日线"


def path_for(dbfile):
    return Path(dbfile).with_suffix(".securities.sqlite3")


def stamp(dbfile):
    path = path_for(dbfile)
    if not path.is_file():
        return 0
    return path.stat().st_mtime_ns


def clean(s):
    return " ".join(unicodedata.normalize("NFKC", s).casefold().split())


def same_listing(left, right):
    return (clean(left["name"]) == clean(right["name"])
            and left["category"] == right["category"] and left["exchange_code"] == right["exchange_code"])


def listing_conflict(listing, directory_day, issue, previous):
    """An older restored master cannot authenticate a later, different issue."""
    if not listing:
        return False
    if issue:
        # Earlier names may have been explicitly confirmed by a later edition.
        return listing["first_seen"] >= directory_day and not issue.matches(listing)
    return previous is not None and not same_listing(listing, previous)


def trading_category(issue):
    """Resolve display and eligibility without re-keying historical prices."""
    # The directory says "Pfd 3 Ordinary Shares". The issuer's 40-F identifies
    # NYSE:BNS as Common Shares. Keep the original record for identity matching.
    # https://www.sec.gov/Archives/edgar/data/9631/000119312526484375/d168818d40f.htm
    if (issue.category == "preferred" and issue.ticker == "s:BNS" and issue.exchange_code == "N"
            and issue.cik == 9631 and not issue.status
            and clean(issue.name) == "bank nova scotia halifax pfd 3 ordinary shares"):
        return "equity_candidate"
    return issue.category


def issue_id(ticker, name, category, exchange, start):
    # A CIK may cover multiple classes, securities of different types, and even
    # canceled and reissued shares. A rolling history's first bar is not an IPO.
    key = json.dumps([ticker, clean(name), category, exchange, start], ensure_ascii=False)
    return "US-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def verified_ads(key, issue, day):
    """A dated correction to the issue description, never a ticker-only exclusion."""
    # The issuer's Form 20-F cover (section 12(b)) identifies both NYSE lines
    # as American Depositary Shares. The exchange calls both "Common Stock".
    # https://www.sec.gov/Archives/edgar/data/925261/000110465926038506/akoa-20251231x20f.htm
    # Apply from the reviewed edition. Don't reinterpret earlier archived pools.
    if (key not in ("s:AKO.A", "s:AKO.B") or not issue or not day or day < "2026-12-29"
            or issue.ticker != key or issue.status or issue.cik != 925261 or issue.exchange_code != "N"
            or issue.start != "0001-01-01" or issue.category != "equity_candidate"
            or clean(issue.name) != "embotelladora andina s.a. common stock"):
        return False
    return issue.sid == issue_id(key, issue.name, issue.category, issue.exchange_code, issue.start)


def parse_sec(blob):
    try:
        data = json.loads(blob)
    except RecursionError:
        raise ValueError("SEC 发行人目录层级异常") from None
    if (not isinstance(data, dict) or data.get("fields") != ["cik", "name", "ticker", "exchange"]
            or not isinstance(data.get("data"), list)):
        raise ValueError("SEC 发行人目录格式变化")
    matches = {}
    for row in data["data"]:
        if not isinstance(row, list) or len(row) != 4:
            raise ValueError("SEC 发行人目录缺少字段")
        cik, _, symbol, exchange = row
        if not symbol or not exchange:
            continue
        if (not isinstance(symbol, str) or not isinstance(exchange, str)
                or type(cik) is not int or not 0 < cik < 10**10):
            raise ValueError("SEC 发行人目录字段异常")
        matches.setdefault((symbol, exchange), set()).add(cik)
    return {k: next(iter(v)) for k, v in matches.items() if len(v) == 1}


def cik_for(ticker, row, refs):
    code = ticker[2:]
    venue = EXCHANGES.get(row["exchange_code"])
    if "$" in code or code.endswith((".W", ".R", ".U")):
        return None
    return refs.get((code.replace(".", "-"), venue))


@dataclass(frozen=True, slots=True)
class Security:
    ticker: str
    sid: str
    name: str
    category: str
    exchange_code: str
    cik: int | None
    start: str
    evidence: str
    status: str = ""
    # Read-time metadata only. An alias never changes the directory or SID.
    quote_alias: str = ""
    market_transfer: listing_continuity.Change | None = None

    def matches(self, row):
        return (clean(self.name) == clean(row["name"]) and self.category == row["category"]
                and self.exchange_code == row["exchange_code"])


def listing_at(issue, day):
    """Project only an approved transfer back to its original quoting venue."""
    change = getattr(issue, "market_transfer", None)
    if (not change or day >= change.effective or issue.status or issue.ticker != change.ticker
            or change.venue not in EXCHANGES or change.destination not in EXCHANGES
            or change.venue == change.destination or not issue.start <= day
            or issue.exchange_code != change.destination or issue.name != change.after
            or issue.cik != change.cik or issue.category != "equity_candidate"
            or issue.sid != issue_id(issue.ticker, change.before, issue.category, change.venue, issue.start)):
        return issue
    return replace(issue, name=change.before, exchange_code=change.venue, market_transfer=None)


def same_market(earlier, current, day):
    """A historical comparison needs the market on that date, not just today's symbol."""
    if (getattr(earlier, "exchange_code", None) not in EXCHANGES
            or getattr(current, "exchange_code", None) not in EXCHANGES):
        return False
    expected = listing_at(current, day)
    if expected is current:
        transfer = getattr(current, "market_transfer", None)
        if transfer and (day < transfer.effective or current.exchange_code != transfer.destination):
            return False
        return earlier.exchange_code == current.exchange_code
    return (not earlier.status and earlier.ticker == expected.ticker and earlier.sid == expected.sid
            and earlier.name == expected.name and earlier.category == expected.category
            and earlier.start == expected.start <= day and earlier.cik in (None, expected.cik)
            and earlier.exchange_code == expected.exchange_code)


def _manual_transfers(db, day, book):
    """Honor an explicit same-issue review on its effective edition only.

    A decision with a broken automatic proof must not fall back to this path.
    Match the prior edition, the day of transfer and the requested edition.
    """
    for key, sid, effective, evidence, name, market, cik in db.execute("""
            SELECT d.ticker,d.new_id,d.effective,d.evidence,f.name,f.exchange_code,f.cik
            FROM decisions d JOIN firms f ON f.sid=d.new_id AND f.ticker=d.ticker
            WHERE d.new_id=d.previous_id AND d.day=d.effective AND d.day<=?
              AND NOT EXISTS (SELECT 1 FROM decisions x WHERE x.ticker=d.ticker
                              AND x.day!=d.day AND x.day<=?)""", (day, day)):
        issue = book.get(key)
        if (not issue or issue.status or issue.market_transfer or issue.sid != sid
                or issue.category != "equity_candidate" or issue.start >= effective
                or market not in EXCHANGES or issue.exchange_code not in EXCHANGES
                or issue.exchange_code == market or not cik or issue.cik != cik
                or not re.fullmatch(r"https://[^\s]+", evidence)
                or sid != issue_id(key, name, issue.category, market, issue.start)
                or any(rule.ticker == key and rule.effective == effective
                       for rule in listing_continuity.CHANGES)):
            continue
        observations = db.execute("""
            SELECT o.day,o.observed_name,o.observed_exchange,o.observed_cik
            FROM observations o JOIN editions e ON e.day=o.day
            WHERE (o.day=(SELECT max(day) FROM editions WHERE day<?) OR o.day=?)
              AND o.ticker=? AND o.sid=? AND o.status='' AND o.observed_category=?
              AND e.source=? ORDER BY o.day""", (effective, effective, key, sid, issue.category, SOURCE)).fetchall()
        if (len(observations) != 2 or observations[0][1:] != (name, market, cik)
                or observations[1] != (effective, issue.name, issue.exchange_code, cik)):
            continue
        change = listing_continuity.Change(key, market, name, issue.name, cik, cik, effective,
                                           effective, evidence, effective, issue.exchange_code)
        book[key] = replace(issue, market_transfer=change)


def make_issue(ticker, row, cik=None, *, start=None, evidence=SOURCE):
    code = ticker[2:]
    if start is None:
        start = first_trade(code)
        if code in LISTINGS:
            evidence = LISTINGS[code][2]
    name = row["name"].strip()
    cat, venue = row["category"], row["exchange_code"]
    if not (name and cat and venue and re.fullmatch(r"s:[A-Z0-9][A-Z0-9.$-]{0,19}", ticker)):
        raise ValueError("证券身份字段不完整")
    sid = issue_id(ticker, name, cat, venue, start)
    return Security(ticker, sid, name, cat, venue, cik, start, evidence)


def _has_decisions(db):
    # Early read-only seed catalogs predate the decisions table. The normal
    # observation writer adds it on the next edition, never during a read.
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()


def _lookup(db, asof=None, exact=False, *, exchange_names=False):
    op = "=" if exact else "<="
    day = db.execute("SELECT max(day) FROM editions WHERE day " + op + " ?",
                     (asof or "9999-12-31",)).fetchone()[0]
    rows = {}
    if day:
        for r in db.execute("""SELECT o.ticker,o.sid,
                                      CASE WHEN o.status='' THEN o.observed_name ELSE f.name END,
                                      CASE WHEN o.status='' THEN o.observed_category ELSE f.category END,
                                      CASE WHEN o.status='' THEN o.observed_exchange ELSE f.exchange_code END,
                                      CASE WHEN o.status='' THEN o.observed_cik ELSE f.cik END,
                                      f.start,f.evidence,o.status FROM observations o
                               JOIN firms f USING(sid) WHERE o.day=?""", (day,)):
            rows[r[0]] = Security(*r)
        if _has_decisions(db):
            listing_continuity.project(db, day, rows, exchange_names=exchange_names,
                                       source=SOURCE, issue_id=issue_id)
            _manual_transfers(db, day, rows)
    return day or "", rows


def directory(dbfile, asof=None, *, exact=False):
    path = path_for(dbfile)
    if not path.is_file():
        return "", {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return _lookup(db, asof, exact)


def _continuity_days(db, day, *, release):
    latest = db.execute("SELECT max(day) FROM editions").fetchone()[0]
    if not latest or (release and latest > day) or not _has_decisions(db):
        return {}
    changed = {}
    for rule in listing_continuity.CHANGES:
        reason = CIK_CHANGE if rule.old_cik != rule.cik else DIFFERENT
        records = listing_continuity.decisions(db, rule, latest, SOURCE, issue_id,
                                               pending_reason=reason if release else "")
        for record in records:
            observed, key, sid = record[:3]
            if release:
                db.execute("""INSERT INTO decisions(day,ticker,previous_id,new_id,effective,evidence)
                              VALUES(?,?,?,?,?,?)""", record)
                db.execute("UPDATE observations SET status='' WHERE day=? AND ticker=? AND sid=?",
                           (observed, key, sid))
            if observed <= day:
                changed.setdefault(observed, []).append(key)
    return {d: tuple(sorted(keys)) for d, keys in sorted(changed.items())}


def _review_continuity(db, day):
    """Called only inside the directory writer's transaction."""
    return _continuity_days(db, day, release=True)


def review_continuity(dbfile, day):
    """Release only historically documented holds. Return sessions needing a bar retry."""
    path = path_for(dbfile)
    if not path.is_file() or not day or day < listing_continuity.FIRST:
        return {}
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return _review_continuity(db, day)


def reviewed_continuity(dbfile, day):
    """Recover approved retry dates if the updater stopped before recording its receipt."""
    path = path_for(dbfile)
    if not path.is_file() or not day or day < listing_continuity.FIRST:
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        return _continuity_days(db, day, release=False)


def _decide(ticker, row, old, day, cik, previous):
    if row is None:
        return replace(old, status=ABSENT)
    bound = first_trade(ticker[2:])
    # A later, documented security can take over the symbol. The older issue
    # and every observation stay addressable under the original ID.
    if old and old.start < bound <= day and bound > previous:
        return make_issue(ticker, row, cik)
    if not old:
        return make_issue(ticker, row, cik, start=None if not previous else max(day, bound))
    if old.status in (ABSENT, RETURNED):
        return replace(old, status=RETURNED)
    if old.cik and cik and old.cik != cik:
        return replace(old, status=CIK_CHANGE)
    if not old.matches(row):
        return replace(old, status=DIFFERENT)
    if old.status and old.status != ABSENT:
        return old
    return replace(old, cik=old.cik or cik)


def observe(dbfile, day, items, refs=None, source=SOURCE, *, installed=None):
    """Commit a whole dated Nasdaq directory or none of it. Never backdate."""
    if date.fromisoformat(day).isoformat() != day or not items or not source:
        raise ValueError("缺少目录日期、证券或来源")
    path = path_for(dbfile)
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(json.dumps(
        sorted((k, a["name"], a["category"], a["exchange_code"]) for k, a in items.items()),
        ensure_ascii=False).encode()).hexdigest()
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.executescript(DB_SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT digest FROM editions WHERE day=?", (day,)).fetchone()
            if existing:
                if existing[0] != digest:
                    raise ValueError("同日目录出现不同版本，必须先核对")
                same = _lookup(db, day, True)[1]
                for key, row in items.items():
                    cik = cik_for(key, row, refs or {})
                    if (cik and not same[key].status and same[key].cik and same[key].cik != cik):
                        raise ValueError("同日 SEC 发行人标识冲突，必须先核对")
                    if cik and same[key].status:
                        prior = db.execute("SELECT observed_cik FROM observations WHERE ticker=? AND day=?",
                                           (key, day)).fetchone()[0]
                        if prior and prior != cik:
                            raise ValueError("同日 SEC 发行人标识冲突，必须先核对")
                if _review_continuity(db, day):
                    return _lookup(db, day, True)[1]
                return same
            previous, before = _lookup(db, exchange_names=True)
            if previous and previous > day:
                raise ValueError("不允许用较早目录覆盖当前身份")
            if not previous and installed:
                # A legacy, undated catalog is useful for detecting a change
                # but cannot establish membership on a past trading date.
                before = {key: make_issue(key, row, evidence="installed-catalog")
                          for key, row in installed.items() if key.startswith("s:")}
            active = sum(not r.status for r in before.values())
            if active and len(items) < active * .85:
                raise ValueError("交易所目录覆盖骤降，暂停更新")
            issues, records = {}, []
            for key in sorted(before.keys() | items.keys()):
                row = items.get(key)
                cik = cik_for(key, row, refs or {}) if row else None
                item = _decide(key, row, before.get(key), day, cik, previous or (day if before else ""))
                issues[item.sid] = (item.sid, key, item.name, item.category, item.exchange_code,
                                    item.cik, item.start, item.evidence)
                seen = row or {}
                records.append((day, key, item.sid, item.status, seen.get("name"),
                                seen.get("exchange_code"), seen.get("category"),
                                cik if item.status else (cik or item.cik)))
            db.executemany("""INSERT INTO firms VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(sid)
                              DO UPDATE SET cik=coalesce(firms.cik,excluded.cik)""", issues.values())
            db.executemany("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)", records)
            db.execute("INSERT INTO editions VALUES(?,?,?,?)", (day, source, digest, len(items)))
            _review_continuity(db, day)
            # Use the same observed spelling and effective share class that a
            # reader will see after commit, including case-only name changes.
            return _lookup(db, day, True)[1]


def resolve(dbfile, ticker, *, expected_id, expected_name, effective, new_issue, evidence):
    """Release a quarantined change with explicit evidence, retaining prior editions."""
    path = path_for(dbfile)
    if (type(new_issue) is not bool or not path.is_file() or not re.fullmatch(r"https://[^\s]+", evidence)
            or date.fromisoformat(effective).isoformat() != effective):
        raise ValueError("复核须有交易日期及原始依据链接")
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.executescript(DB_SCHEMA)
        with db:
            db.execute("BEGIN IMMEDIATE")
            day, all_items = _lookup(db)
            item = all_items.get(ticker)
            if (not item or item.sid != expected_id or item.status in ("", ABSENT)
                    or effective > day or effective < item.start):
                raise ValueError("待核身份已变更，或生效日与当前档案不符")
            name, exchange, category, cik = db.execute(
                """SELECT observed_name,observed_exchange,observed_category,observed_cik
                   FROM observations WHERE day=? AND ticker=?""", (day, ticker)).fetchone()
            if not name or clean(name) != clean(expected_name):
                raise ValueError("交易所名称与复核对象不符")
            if new_issue:
                from market_sessions import session_close
                session_close(effective)
                last = db.execute("""SELECT max(day) FROM observations
                                   WHERE ticker=? AND sid=? AND status=''""", (ticker, item.sid)).fetchone()[0]
                if last and effective <= last:
                    raise ValueError("新证券不能与已确认的上一证券重叠")
                row = dict(name=name, category=category, exchange_code=exchange)
                confirmed = make_issue(ticker, row, cik, start=effective, evidence=evidence)
                db.execute("INSERT INTO firms VALUES(?,?,?,?,?,?,?,?)",
                           (confirmed.sid, ticker, name, category, exchange, cik, effective, evidence))
                result = confirmed.sid
            else:
                if category != item.category or (item.cik and cik and cik != item.cik):
                    raise ValueError("发行人或股类冲突，不能作为简单更名")
                result = item.sid
            db.execute("""INSERT INTO decisions(day,ticker,previous_id,new_id,effective,evidence)
                          VALUES(?,?,?,?,?,?)""", (day, ticker, item.sid, result, effective, evidence))
            # A rename does not discard the known issuer when today's SEC
            # directory is missing. A reissue must never inherit that issuer.
            db.execute("UPDATE observations SET sid=?,status='',observed_cik=? WHERE day=? AND ticker=?",
                       (result, cik if new_issue else (cik or item.cik), day, ticker))
            return result


def _listing_rows(lines):
    # A truncated row must not turn a listed security into an apparent
    # deletion. Reject this edition, keeping the last dated book intact.
    required = {"Symbol", "Security Name", "Listing Exchange", "ETF", "Test Issue"}
    try:
        rows = csv.DictReader(lines, delimiter="|", strict=True)
        columns = rows.fieldnames or []
        if not required.issubset(columns) or any(columns.count(k) != 1 for k in required):
            raise ValueError("交易所目录表头不符")
        for row in rows:
            if (None in row or any(not (row[k] or "").strip() for k in required)
                    or row["Test Issue"] not in ("Y", "N") or row["ETF"] not in ("Y", "N")):
                raise ValueError("交易所目录行字段不完整")
            yield row
    except csv.Error:
        raise ValueError("交易所目录行格式异常") from None


def parse_listings(data):
    from universe import security_class

    lines = data.decode("utf-8-sig").splitlines()
    if not lines or not lines[-1].startswith("File Creation Time: "):
        raise ValueError("缺少目录发布日期")
    dt = datetime.strptime(lines[-1].split("|")[0].split(": ", 1)[1], "%m%d%Y%H:%M")
    result = {}
    for r in _listing_rows(lines[:-1]):
        symbol = r["Symbol"]
        name = r["Security Name"].strip()
        if r["Test Issue"] != "N" or r["ETF"] != "N":
            continue
        if not name or not re.fullmatch(r"[A-Z0-9][A-Z0-9.$-]{0,19}", symbol):
            continue
        if "s:" + symbol in result:
            raise ValueError("交易所目录存在重复证券代码")
        result["s:" + symbol] = dict(
            symbol=symbol,
            name=name,
            exchange_code=r["Listing Exchange"],
            category=security_class(symbol, name, "N"),
        )
    if len(result) < 3000:
        raise ValueError("交易所目录数量异常")
    return dt.date().isoformat(), result


def seed(dbfile, root, refs=None):
    """Only seed from a dated raw directory that agrees with the installed catalog."""
    raw = root / "raw" / "nasdaqtraded.txt"
    report = root / "reports" / "stocks.csv"
    if not raw.is_file() or not report.is_file():
        return "", {}
    day, items = parse_listings(raw.read_bytes())
    with report.open(encoding="utf-8-sig", newline="") as f:
        rows = {"s:" + r["symbol"]: r for r in csv.DictReader(f)}
    if (rows.keys() != items.keys() or any(
            rows[k][v] != row[v] for k, row in items.items()
            for v in ("name", "category", "exchange_code"))):
        raise ValueError("证券目录与基础证券表不一致，不能自动建立身份档案")
    return day, observe(dbfile, day, items, refs)


def install_windows(db, book):
    # Overlay confirmed issue boundaries on the static listing evidence.
    values = [(k[2:], r.start, r.name, r.evidence) for k, r in book.items() if r.start > "0001-01-01"]
    if values:
        db.executemany("""INSERT INTO listing_dates VALUES(?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
                          start_et=greatest(listing_dates.start_et, excluded.start_et),
                          issuer=excluded.issuer,evidence=excluded.evidence""", values)


def identify(items, book, *, day=""):
    from universe import US_DEPOSITARY

    for key, row in list(items.items()):
        if not key.startswith("s:"):
            continue
        issue = book.get(key)
        if issue:
            items[key] = dict(row, name=issue.name, exchange=EXCHANGES.get(issue.exchange_code, ""),
                              category=trading_category(issue), securityId=issue.sid, issuerCik=issue.cik,
                              identityIssue=issue.status, issueStart=issue.start)
        else:
            start = first_trade(key[2:])
            venue = next((k for k, v in EXCHANGES.items() if v == row.get("exchange")), "")
            items[key] = dict(row, securityId=issue_id(key, row.get("name", ""), row["category"],
                                                     venue, start),
                              issuerCik=None, issueStart=start, identityIssue=UNRESOLVED if book else "")
        # Derive this on each edition, after a verified rename or reissue.
        items[key]["depositary"] = (bool(US_DEPOSITARY.search(items[key].get("name") or ""))
                                    or verified_ads(key, issue, day))


def blocked(book, key, day):
    if not key.startswith("s:"):
        return False
    row = book.get(key)
    return bool(book) and (not row or bool(row.status) or day < row.start)


def effective_start(key, book):
    rec = book.get(key)
    return max(first_trade(key[2:]), rec.start if rec else "0001-01-01")


def main():
    import argparse
    from market_paths import DB, ROOT
    parser = argparse.ArgumentParser(description="按原始交易所目录建立证券档案并核对 SEC 发行人")
    parser.add_argument("--sec", type=Path, help="SEC company_tickers_exchange.json")
    parser.add_argument("--review", type=Path, help="按已复核的 JSON 记录解除一项身份隔离")
    parser.add_argument("--holds", action="store_true", help="列出当前待核的证券")
    args = parser.parse_args()
    if args.holds:
        day, rows = directory(DB)
        for k, issue in rows.items():
            if issue.status:
                print(day, k, issue.sid, issue.name, issue.status)
        return
    if args.review:
        record = json.loads(args.review.read_bytes())
        if type(record.get("new_issue")) is not bool:
            raise SystemExit("new_issue 必须明确指定 true 或 false")
        print(resolve(DB, **record))
        return
    refs = parse_sec(args.sec.read_bytes()) if args.sec else {}
    day, rows = seed(DB, ROOT / "data", refs)
    if not day:
        raise SystemExit("未找到带发布日期的交易所原始目录")
    print(day, "证券", len(rows), "唯一证券 ID", len({i.sid for i in rows.values()}),
          "SEC 发行人匹配", sum(bool(i.cik) for i in rows.values()))


if __name__ == "__main__":
    main()
