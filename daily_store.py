"""Append-only US daily bars. Daily refreshes keep base Parquet files immutable."""

from contextlib import contextmanager, closing
from dataclasses import dataclass
from functools import lru_cache
import hashlib
from math import isfinite
from pathlib import Path
import os
import sqlite3
from listing_history import valid_identity
from market_sessions import session_close
import security_master as identities

ROOT = Path(__file__).resolve().parent
UPDATES = ROOT / "data" / "updates"
DB = UPDATES / "daily.sqlite3"


@lru_cache(maxsize=48)
def _file_hash(path, identity):
    # identity is the cache key, never part of the digest sent across machines.
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def file_hash(path):
    """Cache immutable base files and feeds replaced atomically by the importer."""
    info = path.stat()
    return _file_hash(path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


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
        if not self.source or not self.ticker.startswith(("s:", "i:")):
            return False
        if not all(isfinite(x) for x in (self.open, self.high, self.low, self.close)):
            return False
        if not (self.low <= self.open <= self.high and self.low <= self.close <= self.high):
            return False
        if self.low <= 0 and not self.ticker.startswith("i:COR"):
            return False
        if self.ticker.startswith("i:"):
            return self.volume is None
        return self.volume is not None and isfinite(self.volume) and self.volume >= 0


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


def append(db, target, candidates, missing, *, book=None):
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
        db.executemany("DELETE FROM checked WHERE day=? AND ticker=?", [(target, key) for key in clean])
    missing.difference_update(clean)
    return count


def read_rows(key, *, path=DB, version=None, start="0001-01-01", end="9999-12-31", book=None):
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
                """
            SELECT day, open, high, low, close, volume, source
            FROM bars WHERE ticker=? AND day BETWEEN ? AND ? AND seq<=? ORDER BY day
        """,
                (key, str(start), str(end), version if version is not None else 2**63 - 1),
            )
        ]


def new_closes(path, version=0, *, book=None):
    """Only load changed closes and the 21 newest values per instrument on initial load."""
    if not path.is_file():
        return 0, {}
    with connect(path) as db:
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


def traded_closes(path, version, book):
    """Latest two actual transactions per issue, including late gap fills."""
    result = {}
    if not version or not path.is_file():
        return result
    with connect(path) as db:
        for key, day, price, opening in db.execute("""
            SELECT ticker,day,close,open FROM (
              SELECT ticker,day,close,open,row_number() OVER (PARTITION BY ticker ORDER BY day DESC) rn
              FROM bars WHERE seq<=? AND volume>0 AND ticker LIKE 's:%'
            ) WHERE rn<=2 ORDER BY ticker,day""", (version,)):
            if day >= identities.effective_start(key, book):
                result.setdefault(key, []).append((day, price, opening))
    return result


def listings(path):
    if not path.is_file():
        return {}
    with connect(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='listings'").fetchone():
            return {}
        return {r["ticker"]: dict(r) for r in db.execute("SELECT * FROM listings")}
