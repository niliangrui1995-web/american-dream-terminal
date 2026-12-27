"""Convert the AYUSHKHAIRE daily ZIP to validated, per-symbol daily bars.

Input is read locally. Each symbol's CSV can have a different column order.
The raw archive remains unchanged. Dates are inclusive New York trading dates.
"""

import argparse
import csv
import datetime as dt
import re
import tempfile
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath

import duckdb


BASE = Path(__file__).resolve().parent
INPUT = BASE / "data/raw/extra/daily.zip"
FIELDS = {"open", "high", "low", "close", "volume", "timestamp"}
DEFAULT_START = dt.date(2021, 12, 25)
DEFAULT_END = dt.date(2026, 12, 24)


def partition(archive, tmp, stats):
    """Stage numeric rows by header order. Never extract untrusted filenames."""
    groups = {}
    symbols = set()
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            name = PurePosixPath(info.filename)
            if info.is_dir() or name.suffix.lower() != ".csv":
                continue
            symbol = name.stem.upper()
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9.^_+ $=-]*", symbol) or symbol in symbols:
                raise ValueError(f"Unexpected or duplicate CSV name: {info.filename}")
            symbols.add(symbol)
            if info.file_size > 100_000_000:
                raise ValueError(f"Unexpected CSV size: {info.filename}")
            raw = z.read(info)
            head, _, rows = raw.partition(b"\n")
            rows = rows.strip(b"\r\n")
            if not rows:
                stats["empty_files"] += 1
                continue
            header = tuple(s.strip().lower() for s in next(csv.reader([head.decode("utf-8-sig")])))
            if set(header) != FIELDS or len(header) != len(FIELDS):
                raise ValueError(f"Unexpected columns: {name} {header}")
            file = groups.setdefault(header, tmp / f"group_{len(groups):03}.csv")
            prefix = symbol.encode("ascii") + b","
            with file.open("ab") as out:
                out.write(prefix)
                out.write(rows.replace(b"\r\n", b"\n").replace(b"\n", b"\n" + prefix))
                out.write(b"\n")
            stats["source_rows"] += rows.count(b"\n") + 1
    if not groups:
        raise ValueError("No daily CSV data found")
    stats["source_files"] = len(symbols)
    stats["header_orders"] = len(groups)
    return groups


def convert(archive=INPUT, start=DEFAULT_START, end=DEFAULT_END, data=BASE / "data"):
    if end < start:
        raise ValueError("--end must be on or after --start")
    if not archive.is_file():
        raise FileNotFoundError(archive)
    out, reports = data / "normalized", data / "reports"
    out.mkdir(exist_ok=True, parents=True)
    reports.mkdir(exist_ok=True, parents=True)
    stats = Counter()
    with tempfile.TemporaryDirectory(prefix="ayush_", dir=out) as folder, duckdb.connect() as db:
        tmp = Path(folder)
        db.execute("SET temp_directory = ?", [str(tmp / "spill")])
        db.execute("SET threads = 4")
        db.execute("SET memory_limit = '2GB'")
        parts = partition(archive, tmp, stats)
        print(f"Daily input: {stats['source_files']:,} files, {stats['source_rows']:,} rows", flush=True)
        db.execute("""CREATE TEMP TABLE bars (
            symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE, low DOUBLE,
            close DOUBLE, volume DOUBLE)""")
        db.execute("SET VARIABLE start_day = ?", [start])
        db.execute("SET VARIABLE end_day = ?", [end])
        for header, file in parts.items():
            # Header names come only from the allowlist in partition().
            cols = str(dict.fromkeys(("symbol", *header), "VARCHAR"))
            db.execute(
                f"""
                CREATE OR REPLACE TEMP TABLE parsed AS
                WITH raw AS (
                    SELECT symbol, try_cast(trim(timestamp) AS BIGINT) AS ts,
                           try_cast(trim(open) AS DOUBLE) AS open, try_cast(trim(high) AS DOUBLE) AS high,
                           try_cast(trim(low) AS DOUBLE) AS low, try_cast(trim(close) AS DOUBLE) AS close,
                           try_cast(trim(volume) AS DOUBLE) AS volume
                    FROM read_csv(?, header=false, auto_detect=false, delim=',',
                                  columns={cols}, null_padding=true)
                ), dates AS (
                    SELECT ts, CASE
                        WHEN ts NOT BETWEEN 0 AND 4102444799 THEN NULL
                        WHEN ts % 86400 = 0 THEN DATE '1970-01-01' + (ts // 86400)::INT
                        ELSE (to_timestamp(ts) AT TIME ZONE 'America/New_York')::DATE
                    END AS date_et
                    FROM (SELECT DISTINCT ts FROM raw)
                )
                SELECT *, CASE
                    WHEN date_et IS NULL THEN 'invalid_timestamp'
                    WHEN date_et NOT BETWEEN getvariable('start_day') AND getvariable('end_day')
                        THEN 'outside_window'
                    WHEN isodow(date_et) > 5 THEN 'weekend'
                    WHEN NOT coalesce(isfinite(open) AND isfinite(high) AND isfinite(low)
                            AND isfinite(close) AND low > 0 AND high >= greatest(open, close)
                            AND low <= least(open, close), false) THEN 'invalid_ohlc'
                    WHEN NOT coalesce(isfinite(volume) AND volume >= 0, false) THEN 'invalid_volume'
                    ELSE 'valid' END AS status
                FROM raw LEFT JOIN dates USING (ts)
            """,
                [str(file)],
            )
            for status, n in db.execute("SELECT status, count(*) FROM parsed GROUP BY status").fetchall():
                stats[status] += n
            # A ticker has a single source file and therefore belongs to only one part.
            # Prefer the latest valid observation if the source revises a trading day.
            db.execute("""
                INSERT INTO bars
                SELECT symbol, date_et, open, high, low, close, volume FROM parsed
                WHERE status = 'valid'
                QUALIFY row_number() OVER (PARTITION BY symbol, date_et
                    ORDER BY ts DESC, volume DESC, close DESC, open DESC, high DESC, low DESC) = 1
            """)
            midnight, market_open, other = db.execute("""
                SELECT countif(ts % 86400 = 0),
                       countif(ts % 86400 IN (48600, 52200)),
                       countif(ts % 86400 NOT IN (0, 48600, 52200))
                FROM parsed WHERE status='valid'
            """).fetchone()
            for k, v in zip(
                ("utc_midnight", "utc_1330_or_1430", "other_time"),
                (midnight, market_open, other),
                strict=True,
            ):
                stats[k] += v or 0
            file.unlink()
        count, symbols, first, last = db.execute(
            "SELECT count(*), count(DISTINCT symbol), min(date_et), max(date_et) FROM bars"
        ).fetchone()
        stats.update(saved_rows=count, saved_symbols=symbols, duplicate_rows=stats["valid"] - count)
        reasons = (
            "invalid_timestamp",
            "outside_window",
            "weekend",
            "invalid_ohlc",
            "invalid_volume",
            "valid",
        )
        if not count or stats["source_rows"] != sum(stats[r] for r in reasons):
            raise ValueError(f"Row reconciliation failed: {stats}")
        parquet = tmp / "ayush_1d.parquet"
        db.execute(
            """
            COPY (SELECT *, 'ayush' AS source, 'security' AS asset_type, 'unknown' AS adjustment
                  FROM bars ORDER BY symbol, date_et)
            TO ? (FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 32768)
        """,
            [str(parquet)],
        )
        if db.execute("SELECT count(*) FROM read_parquet(?)", [str(parquet)]).fetchone()[0] != count:
            raise ValueError("Parquet row count mismatch")
        coverage = tmp / "ayush_symbols.csv"
        db.execute(
            """
            COPY (SELECT symbol, min(date_et) AS first_day, max(date_et) AS last_day,
                         count(*) AS bars, countif(volume = 0) AS zero_volume
                  FROM bars GROUP BY symbol ORDER BY symbol)
            TO ? (FORMAT CSV, HEADER true)
        """,
            [str(coverage)],
        )
        audit = tmp / "ayush_audit.csv"
        with audit.open("w", encoding="utf-8", newline="") as f:
            row = dict(start=start, end=end, first_day=first, last_day=last, **stats)
            for key in reasons:
                row.setdefault(key, 0)
            writer = csv.DictWriter(f, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
        parquet.replace(out / parquet.name)
        coverage.replace(reports / coverage.name)
        audit.replace(reports / audit.name)
        print(row, flush=True)
        return row


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--start", type=dt.date.fromisoformat, default=DEFAULT_START)
    cli.add_argument("--end", type=dt.date.fromisoformat, default=DEFAULT_END)
    args = cli.parse_args()
    convert(start=args.start, end=args.end)
