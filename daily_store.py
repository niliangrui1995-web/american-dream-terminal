"""Append-only US daily bars. Daily refreshes keep base Parquet files immutable."""

from contextlib import contextmanager, closing
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
from math import isfinite
from pathlib import Path
import os
import sqlite3
import time
import closing_proof
from listing_history import valid_identity
from market_sessions import session_close
import security_master as identities

from market_paths import DB, ROOT as ROOT


class _ChangedFile(Exception):
    """A cache miss opened a different file generation."""


@lru_cache(maxsize=4096)
def _file_hash(path, identity):
    with path.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
        # A rename between the initial lookup and this open must not associate
        # another file's bytes with the old key, even if the path is restored.
        if _identity(os.fstat(source.fileno()), source) != identity:
            raise _ChangedFile
        return digest


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt

    # FILE_BASIC_INFO.ChangeTime tracks changes that restoring LastWriteTime
    # cannot conceal. Python's Windows st_ctime is the creation timestamp.
    class _BasicInfo(ctypes.Structure):
        _fields_ = [("creation", ctypes.c_int64), ("access", ctypes.c_int64),
                    ("write", ctypes.c_int64), ("change", ctypes.c_int64),
                    ("attributes", wintypes.DWORD)]

    _read_info = ctypes.WinDLL("kernel32").GetFileInformationByHandleEx
    _read_info.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD)
    _read_info.restype = wintypes.BOOL


def _identity(info, source):
    if os.name == "nt":
        basic = _BasicInfo()
        handle = msvcrt.get_osfhandle(source.fileno())
        if (not _read_info(handle, 0, ctypes.byref(basic), ctypes.sizeof(basic))
                or not basic.change or not info.st_ino):
            return None
        # FILETIME is in 100 ns ticks since 1601, not Unix epoch ns.
        changed = (basic.change - 116444736000000000) * 100
    else:
        changed = info.st_ctime_ns
        if not changed or not info.st_ino:
            return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed


def file_identity(path):
    """Return a local file version with a change clock, or None if unavailable."""
    if os.name == "nt":
        with path.open("rb") as source:
            return _identity(os.fstat(source.fileno()), source)
    return _identity(path.stat(), None)


def file_hash(path):
    """Reuse digests for unchanged files, with a fresh read on ambiguous versions."""
    identity = file_identity(path)
    # Several writes can share the same filesystem clock tick. Never enter
    # a digest into the long-lived cache while the file is still that fresh.
    if identity is not None and time.time_ns() - identity[-1] >= 1_000_000_000:
        try:
            return _file_hash(path, identity)
        except _ChangedFile:
            pass
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def index_evidence(db, start, end):
    """Fingerprint the exact SQLite candles a portable index snapshot omits."""
    result = {}
    for ticker, day, o, h, low, c, source in db.execute("""
            SELECT ticker,day,open,high,low,close,source FROM bars
            WHERE ticker LIKE 'i:%' AND day BETWEEN ? AND ? ORDER BY ticker,day""", (start, end)):
        key = ticker[2:], day
        if (key in result or not source or not all(x is not None and isfinite(x) for x in (o, h, low, c))
                or not low <= min(o, c) <= max(o, c) <= h):
            raise ValueError(f"{ticker} {day} 指数增量无法核实")
        values = [float(x).hex() for x in (o, h, low, c)]
        raw = json.dumps([ticker, day, source, *values], separators=(",", ":")).encode()
        result[key] = [source, hashlib.sha256(raw).hexdigest()]
    return result


SCHEMA = """
CREATE TABLE IF NOT EXISTS bars(
  seq INTEGER PRIMARY KEY,
  ticker TEXT NOT NULL, day TEXT NOT NULL,
  open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
  volume REAL, source TEXT NOT NULL,
  UNIQUE(ticker,day),
  CHECK (low<=open AND low<=close AND open<=high AND close<=high),
  CHECK ((substr(ticker,1,2)='s:' AND volume IS NOT NULL AND volume>=0 AND low>0)
     OR (substr(ticker,1,2)='i:' AND volume IS NULL))
);
CREATE INDEX IF NOT EXISTS bars_by_day ON bars(day,ticker);
CREATE TABLE IF NOT EXISTS volume_proofs(
  revision INTEGER PRIMARY KEY,
  seq INTEGER NOT NULL UNIQUE,
  ticker TEXT NOT NULL, day TEXT NOT NULL, sid TEXT NOT NULL,
  price REAL NOT NULL, original INTEGER NOT NULL,
  confirmed INTEGER NOT NULL, reference INTEGER NOT NULL,
  checked INTEGER NOT NULL, proof TEXT NOT NULL,
  UNIQUE(day,ticker),
  CHECK (original>0 AND confirmed>original AND confirmed=reference
         AND confirmed<9007199254740992 AND typeof(confirmed)='integer')
);
CREATE TABLE IF NOT EXISTS runs(
  day TEXT PRIMARY KEY, attempts INTEGER NOT NULL, checked INTEGER NOT NULL,
  retry INTEGER, message TEXT NOT NULL, added INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS checked(
  day TEXT NOT NULL, ticker TEXT NOT NULL, source TEXT NOT NULL, result TEXT NOT NULL,
  retry INTEGER NOT NULL, PRIMARY KEY(day,ticker,source)
);
CREATE TABLE IF NOT EXISTS metadata(name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS listings(
  ticker TEXT PRIMARY KEY, first_seen TEXT NOT NULL, name TEXT NOT NULL,
  category TEXT NOT NULL, exchange_code TEXT NOT NULL
);
"""


def bar_number(value):
    """A finite SQLite REAL or bindable INTEGER, without coercing bad data."""
    # REAL affinity can retain text or blobs from an older writer. Booleans
    # bind as 0/1, and oversized Python integers fail at executemany time.
    return (type(value) is float and isfinite(value)
            or type(value) is int and -(2**63) <= value < 2**63)


@dataclass(frozen=True, slots=True)
class DailyBar:
    ticker: str
    day: str
    open: float
    high: float
    low: float
    close: float
    volume: float | None
    source: str

    def valid(self):
        if (not isinstance(self.source, str) or not self.source or not isinstance(self.ticker, str)
                or not self.ticker.startswith(("s:", "i:"))):
            return False
        if not all(bar_number(x) for x in (self.open, self.high, self.low, self.close)):
            return False
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            return False
        if self.low <= 0 and not self.ticker.startswith("i:COR"):
            return False
        if self.ticker.startswith("i:"):
            return self.volume is None
        return bar_number(self.volume) and self.volume >= 0


@contextmanager
def writer_lock(dbfile=DB):
    """Release the native one-byte lock even if an updating process crashes."""
    dbfile.parent.mkdir(parents=True, exist_ok=True)
    with dbfile.with_suffix(".lock").open("a+b") as f:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f, fcntl.LOCK_UN)


@contextmanager
def connect(path=DB, *, write=False):
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
    uri = path.resolve().as_uri() + ("?mode=rwc" if write else "?mode=ro")
    with closing(sqlite3.connect(uri, timeout=10, uri=True)) as db:
        db.row_factory = sqlite3.Row
        if write:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        yield db


def volume_version(db):
    """A later closing proof does not append another bar or change its sequence."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='volume_proofs'").fetchone():
        return 0
    return db.execute("SELECT coalesce(max(revision),0) FROM volume_proofs").fetchone()[0]


def volume_cutoff(path):
    if not path.is_file():
        return 0
    with connect(path) as db:
        return volume_version(db)


def observed_bars(db, book, cutoff=None):
    """SQL source for a frozen, identity-bound view. Never overwrite a raw print."""
    if cutoff is None:
        cutoff = volume_version(db)
    if not cutoff or not book:
        return "bars"
    if type(cutoff) is not int or not 0 < cutoff <= volume_version(db):
        raise ValueError("成交量复核版本不一致")

    def matches(key, day, sid):
        issue = book.get(key)
        return bool(issue and issue.sid == sid and not issue.status and issue.start <= day)

    filename = db.execute("PRAGMA database_list").fetchone()[2]

    def market_at(key, day, sid):
        # A reviewed exchange transfer keeps its SID. Only a venue mismatch
        # requires the point lookup. A pending or reissued ticker cannot use it.
        if filename and (path := identities.path_for(filename)).is_file():
            with connect(path) as master:
                row = master.execute("""SELECT observed_exchange FROM observations
                                        WHERE day=? AND ticker=? AND sid=? AND status=''""",
                                     (day, key, sid)).fetchone()
                return row[0] if row else None

    def range_matches(proof, seq, key, day, o, h, low, c, volume, confirmed):
        return closing_proof.valid_range(proof, seq, key, day, book.get(key), [o, h, low, c, volume],
                                         confirmed, market_at=market_at)

    db.create_function("volume_issue", 3, matches, deterministic=True)
    db.create_function("range_matches", 10, range_matches, deterministic=True)
    # Legacy ohlc contains the reference provider's prices, which can differ by
    # a cent. Only the separately bound range receipt can change a high or low.
    return f"""(SELECT b.seq,b.ticker,b.day,b.open,
                coalesce(json_extract(v.proof,'$.range.late[1]'),b.high) AS high,
                coalesce(json_extract(v.proof,'$.range.late[2]'),b.low) AS low,b.close,
                coalesce(v.confirmed,b.volume) AS volume,b.source
                FROM bars b LEFT JOIN volume_proofs v
                  ON v.seq=b.seq AND v.revision<={cutoff}
                  AND v.ticker=b.ticker AND v.day=b.day AND v.price=b.close
                  AND b.source='tencent_close' AND v.original=b.volume
                  AND v.confirmed=v.reference AND v.confirmed>v.original
                  AND volume_issue(b.ticker,b.day,v.sid)
                  AND CASE WHEN NOT json_valid(v.proof) THEN 0
                    WHEN json_type(v.proof,'$.range') IS NULL THEN json_type(v.proof,'$.ohlc')='array'
                    ELSE range_matches(v.proof,b.seq,b.ticker,b.day,b.open,b.high,b.low,b.close,
                                       b.volume,v.confirmed) END)"""


def snapshot_bars(db, snapshot):
    return observed_bars(db, getattr(snapshot, "issues", {}), getattr(snapshot, "volume_revision", 0))


def replacements(db, version=None):
    """Only evidence-backed replacements may mask immutable zero placeholders."""
    row = db.execute("SELECT value FROM metadata WHERE name='zero_replacements'").fetchone()
    records = json.loads(row[0]) if row else {}
    return {(key, rec["day"]): rec for key, rec in records.items()
            if version is None or rec["seq"] <= version}


def replacement_keys(path, version, book, *, base=None):
    if not path.is_file() or version == 0:
        return frozenset()
    with connect(path) as db:
        masked = set()
        digest = None
        for (key, day), evidence in replacements(db, version).items():
            issue = book.get(key)
            if issue and issue.start > day:
                continue
            if not issue or issue.sid != evidence["securityId"]:
                raise ValueError(f"{key} 零成交订正与证券身份不一致")
            if base is not None:
                digest = digest or file_hash(Path(base))
                if evidence.get("baseSHA256") != digest:
                    raise ValueError(f"{key} 零成交订正对应的基础行情已变化")
            bar = db.execute("SELECT ticker,day,open,high,low,close,volume,source FROM bars WHERE seq=?",
                             (evidence["seq"],)).fetchone()
            if (not bar or list(bar) != evidence["bar"] or (bar[0], bar[1]) != (key, day)
                    or not DailyBar(*bar).valid() or bar[6] <= 0):
                raise ValueError(f"{key} 零成交订正缺少对应日线")
            validate_replacement(DailyBar(*bar), evidence)
            masked.add((key, day))
    return frozenset(masked)


def base_view(db, path, masked=()):
    """A correction takes the place of exactly one zero slot, never a traded bar."""
    db.read_parquet(str(path)).create_view("raw_base", replace=True)
    if not masked:
        db.execute("CREATE OR REPLACE TEMP VIEW daily_base AS SELECT * FROM raw_base")
        return
    pairs = sorted(masked)
    db.execute("""CREATE OR REPLACE TEMP TABLE replaced AS
                  SELECT unnest(?) AS symbol, unnest(?)::DATE AS date_et, 0::DOUBLE AS volume""",
               [[key[2:] for key, _ in pairs], [day for _, day in pairs]])
    db.execute("""CREATE OR REPLACE TEMP VIEW daily_base AS
                  SELECT * FROM raw_base ANTI JOIN replaced USING(symbol,date_et,volume)""")


def validate_replacement(bar, evidence):
    price, volume = evidence["nasdaq"]
    old = DailyBar(bar.ticker, bar.day, *evidence["original"])
    if (not bar.ticker.startswith("s:") or bar.ticker != evidence["ticker"]
            or not valid_identity(bar.ticker, bar.day) or not evidence["securityId"]
            or bar.day != evidence["day"] or not old.valid() or old.volume != 0
            or not bar.valid() or bar.source == old.source or not bar.volume
            or not isfinite(price) or price <= 0 or type(volume) is not int or volume != bar.volume
            or max(abs(price - bar.close), abs(old.close - bar.close)) > .0101):
        raise ValueError("零成交订正缺少相符的证券、日期或价量证据")


def repair_zeroes(db, candidates):
    """Commit the new bars, sequence cutoffs and independent evidence together."""
    if not candidates:
        return 0
    ledger = {k: value for (k, _), value in replacements(db).items()}
    with db:
        for bar, evidence in candidates:
            validate_replacement(bar, evidence)
            digest = evidence.get("baseSHA256")
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(ch not in "0123456789abcdef" for ch in digest)):
                raise ValueError("零成交订正缺少基础行情摘要")
            if bar.ticker in ledger:
                raise ValueError("零成交订正重复")
            session_close(bar.day)
            values = [bar.ticker, bar.day, bar.open, bar.high, bar.low, bar.close, bar.volume, bar.source]
            cursor = db.execute("""INSERT INTO bars(ticker,day,open,high,low,close,volume,source)
                                   VALUES(?,?,?,?,?,?,?,?)""", values)
            ledger[bar.ticker] = dict(evidence, seq=cursor.lastrowid, bar=values)
            ledger[bar.ticker].pop("retry", None)
            db.execute("DELETE FROM checked WHERE ticker=? AND day=?", (bar.ticker, bar.day))
        db.execute("INSERT OR REPLACE INTO metadata VALUES('zero_replacements',?)",
                   (json.dumps(ledger, ensure_ascii=False, allow_nan=False, sort_keys=True),))
    return len(candidates)


def append(db, target, candidates, missing, *, book=None, before_commit=None):
    """Accept only planned keys, for exactly this session. Commit before marking success."""
    session_close(target)
    if book is None:
        location = db.execute("PRAGMA database_list").fetchone()[2]
        book = identities.directory(Path(location))[1] if location else {}
    clean = {}
    duplicates = set()
    for bar in candidates:
        if (
            bar.ticker not in missing
            or bar.day != target
            or not valid_identity(bar.ticker, target)
            or identities.blocked(book, bar.ticker, target)
            or not bar.valid()
        ):
            continue
        if bar.ticker in clean and bar != clean[bar.ticker]:
            duplicates.add(bar.ticker)
        clean[bar.ticker] = bar
    for key in duplicates:
        clean.pop(key)
    with db:
        result = db.executemany(
            """
            INSERT INTO bars(ticker,day,open,high,low,close,volume,source) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(ticker,day) DO NOTHING
        """,
            [
                (b.ticker, b.day, b.open, b.high, b.low, b.close, b.volume, b.source)
                for b in clean.values()
            ],
        )
        count = result.rowcount
        if before_commit is not None:
            # Re-read the latest objections while holding the write lock.
            # The evidence, bar and retirement of gap receipts commit together.
            before_commit(db, count)
        db.executemany("DELETE FROM checked WHERE day=? AND ticker=?", [(target, key) for key in clean])
    missing.difference_update(clean)
    return count


def read_rows(key, *, path=DB, version=None, start="0001-01-01", end="9999-12-31", book=None,
              volume_revision=None):
    """Version bounds make the catalog, sparks and chart one consistent snapshot."""
    if version == 0 or not path.is_file():
        return []
    if key.startswith("s:"):
        if book is None:
            book = identities.directory(path)[1]
        start = max(str(start), identities.effective_start(key, book))
    with connect(path) as db:
        return [
            tuple(r)
            for r in db.execute(
                f"""
            SELECT day, open, high, low, close, volume, source
            FROM {observed_bars(db, book, volume_revision)}
            WHERE ticker=? AND day BETWEEN ? AND ? AND seq<=? ORDER BY day
        """,
                (key, str(start), str(end), version if version is not None else 2**63 - 1),
            )
        ]


def bar_versions(path):
    """Freeze append and correction cutoffs in the same SQLite read transaction."""
    if not path.is_file():
        return 0, 0
    with connect(path) as db:
        db.execute("BEGIN")
        seq = db.execute("SELECT coalesce(max(seq),0) FROM bars").fetchone()[0]
        return seq, volume_version(db)


def new_closes(path, version=0, *, book=None, through=None):
    """Only load changed closes and the 21 newest values per instrument on initial load."""
    if through == 0 or not path.is_file():
        return 0, {}
    with connect(path) as db:
        seq = through
        if seq is None:
            seq = db.execute("SELECT coalesce(max(seq),0) FROM bars").fetchone()[0]
        values = {}
        if seq > version:
            if book is None:
                book = identities.directory(path)[1]
            db.create_function("valid_listing", 2, lambda key, day: key.startswith("i:") or
                               day >= identities.effective_start(key, book), deterministic=True)
            for key, day, price, total, first in db.execute(
                """
                SELECT ticker,day,close,n,first_day FROM (
                    SELECT ticker,day,close, count(*) OVER (PARTITION BY ticker) n,
                           min(day) OVER (PARTITION BY ticker) first_day,
                           row_number() OVER (PARTITION BY ticker ORDER BY day DESC) rn
                    FROM bars WHERE seq>? AND seq<=? AND valid_listing(ticker,day)
                ) WHERE rn<=21 ORDER BY ticker,day
            """,
                (version, seq),
            ):
                values.setdefault(key, (total, [], first))[1].append((day, price))
        return seq, values


def traded_closes(path, version, book, *, keys=None):
    """Seek the last two actual prints for the affected issues, including late fills."""
    result = {}
    if not version or not path.is_file():
        return result
    with connect(path) as db:
        db.execute("BEGIN")
        db.create_function("bar_number", 1, bar_number, deterministic=True)
        if keys is None:
            keys = (r[0] for r in db.execute("SELECT DISTINCT ticker FROM bars WHERE seq<=?", (version,)))
        for key in keys:
            if not key.startswith("s:"):
                continue
            # UNIQUE(ticker,day) serves this backwards scan. Re-read the
            # whole two-print tail, not just rows appended after the last UI refresh.
            # SQLite sorts text and blobs above numbers, so volume>0 alone
            # would let a nonnumeric placeholder certify a prior trade.
            rows = db.execute("""SELECT day,close,open FROM bars
                  WHERE ticker=? AND day>=? AND seq<=? AND volume>0
                    AND bar_number(volume) AND bar_number(close) AND bar_number(open)
                  ORDER BY day DESC LIMIT 2""", (key, identities.effective_start(key, book), version)).fetchall()
            if rows:
                result[key] = [tuple(r) for r in reversed(rows)]
    return result


def listings(path):
    if not path.is_file():
        return {}
    with connect(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='listings'").fetchone():
            return {}
        return {r["ticker"]: dict(r) for r in db.execute("SELECT * FROM listings")}
