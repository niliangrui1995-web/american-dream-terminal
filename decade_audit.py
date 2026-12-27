"""Read-only acceptance checks for a staged US equity snapshot.

Price units are reconciled only where an explicit ledger supplies the factors.
A discrepancy is a review candidate. This tool never infers a replacement
issuer, removes trading days, or writes to the source files.
"""
import argparse
import csv
from datetime import date, timedelta
from hashlib import file_digest
import json
from math import isfinite
from pathlib import Path

import duckdb
import exchange_calendars as xc

from listing_history import install_boundaries

ROOT = Path(__file__).resolve().parent / "data" / "ten_year"
START, END = date(2016, 12, 25), date(2026, 12, 24)


def records(folder, name):
    """Each exception must be attributable to an individual security and source."""
    path = folder / f"{name}.csv"
    if path.is_file():
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if not all((row.get(k) or "").strip() for k in ("symbol", "evidence")):
                    raise ValueError(f"Missing symbol or evidence in {path.name}:{reader.line_num}")
                yield row


def positive(value):
    x = float(value)
    if not isfinite(x) or x <= 0:
        raise ValueError("Expected a finite positive adjustment ratio")
    return x


def intervals(folder):
    """Inclusive price segments. A split applies strictly before its effective day."""
    segments = []
    for row in records(folder, "price_segments"):
        a, b = (date.fromisoformat(row[k]) for k in ("start_et", "end_et"))
        p, v = (positive(row[k]) for k in ("price_ratio", "volume_ratio"))
        if b < a:
            raise ValueError(f"Reversed interval for {row['symbol']}")
        segments.append((row["symbol"], a, b, p, v, "segment"))
    overrides = {}
    symbols = {r[0] for r in segments}
    for row in records(folder, "split_overrides"):
        if row.get("adjusted") == "1":
            # A display-only event already reflected in the quote units.
            continue
        sym = row["symbol"]
        when = date.fromisoformat(row["day"])
        if sym in symbols or when in overrides.setdefault(sym, {}):
            raise ValueError(f"Overlapping split or segment for {sym}")
        overrides[sym][when] = positive(row["price_ratio"])
    for sym, events in overrides.items():
        dates = sorted(events)
        p = 1.0
        for i in reversed(range(len(dates))):
            p = positive(p * events[dates[i]])
            lo = dates[i - 1] if i else date.min
            segments.append((sym, lo, dates[i] - timedelta(days=1), p, positive(1/p), "split"))
    segments.sort()
    for left, right in zip(segments, segments[1:]):
        if left[0] == right[0] and left[2] >= right[1]:
            raise ValueError(f"Overlapping intervals for {left[0]}")
    return segments


def setup(db, folder, start, end):
    if start >= end:
        raise ValueError("Expected a multi-day audit interval")
    calendar = xc.get_calendar("XNYS", start=str(start), end=str(end)).sessions
    db.execute("""CREATE TEMP TABLE sessions AS SELECT d::DATE AS date_et, i AS idx
                  FROM unnest(?::VARCHAR[]) WITH ORDINALITY t(d,i)""",
               [calendar.strftime("%Y-%m-%d").tolist()])
    install_boundaries(db)
    db.execute("""CREATE TEMP TABLE factors(
        symbol VARCHAR, lo DATE, hi DATE, pf DOUBLE, vf DOUBLE, kind VARCHAR)""")
    rows = intervals(folder)
    if rows:
        db.executemany("INSERT INTO factors VALUES (?,?,?,?,?,?)", rows)
    db.execute("""CREATE TEMP TABLE approved(
        symbol VARCHAR, date_et DATE, PRIMARY KEY(symbol, date_et))""")
    for row in records(folder, "approved_jumps"):
        db.execute("INSERT OR IGNORE INTO approved VALUES (?,?)",
                   [row["symbol"], date.fromisoformat(row["day"])])
    db.execute("""CREATE TEMP TABLE cautions(
        symbol VARCHAR, event_day DATE, first_safe DATE, severity VARCHAR)""")
    for row in records(folder, "review"):
        day = date.fromisoformat(row["day"])
        safe = date.fromisoformat(row["first_safe_date"]) if row.get("first_safe_date") else None
        if row["severity"] not in ("warn", "hold") or (safe and safe < day):
            raise ValueError(f"Invalid review period for {row['symbol']}")
        db.execute("INSERT INTO cautions VALUES (?,?,?,?)",
                   [row["symbol"], day, safe, row["severity"]])


def write_csv(db, out, name, sql):
    dest = out / f"{name}.csv"
    tmp = dest.with_suffix(".writing")
    db.execute(f"COPY ({sql}) TO ? (FORMAT CSV, HEADER)", [str(tmp)])
    tmp.replace(dest)


def sha256(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def audit(prices, ledger, output, start=START, end=END):
    prices, ledger, output = map(Path, (prices, ledger, output))
    if not prices.is_file() or not ledger.is_dir():
        raise FileNotFoundError("Supply the stock parquet and the audit ledger directory")
    output.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(config={"threads": 3, "memory_limit": "2GB"}) as db:
        db.execute("SET temp_directory=?", [str(output / "spill")])
        setup(db, ledger, start, end)
        db.execute("SET VARIABLE snapshot=?", [str(prices)])
        db.execute("""CREATE TEMP VIEW bars AS SELECT symbol, date_et,
              open, high, low, close, volume FROM read_parquet(getvariable('snapshot'))""")
        summary = {"snapshot_sha256": sha256(prices), "ledger_sha256": {
            name: sha256(ledger / name) for name in
            ("split_overrides.csv", "price_segments.csv", "approved_jumps.csv", "review.csv")
            if (ledger / name).is_file()
        }}
        summary["rows"], summary["symbols"], summary["first"], summary["last"] = db.execute("""
            SELECT count(*), count(DISTINCT symbol), min(date_et), max(date_et) FROM bars
        """).fetchone()
        if not summary["rows"]:
            raise ValueError("Empty stock snapshot")
        # Calendar coverage is a separate measure. A thinly traded security or
        # a filtered snapshot can legitimately contain fewer than all sessions.
        db.execute("""CREATE TEMP TABLE missing_sessions AS SELECT s.date_et
            FROM sessions s ANTI JOIN (SELECT DISTINCT date_et FROM bars) b USING(date_et)""")
        write_csv(db, output, "missing_sessions", "SELECT * FROM missing_sessions ORDER BY date_et")
        summary["expected_sessions"], summary["missing_sessions"] = db.execute("""
            SELECT (SELECT count(*) FROM sessions), (SELECT count(*) FROM missing_sessions)
        """).fetchone()
        summary["sessions_seen"] = summary["expected_sessions"] - summary["missing_sessions"]
        db.execute("""CREATE TEMP TABLE errors AS
            WITH seq AS (
                SELECT *, lag(symbol) OVER () AS prev, lag(date_et) OVER () AS last_day FROM bars
            ), checked AS (
                SELECT p.symbol, p.date_et,
                    coalesce(p.symbol > prev OR (p.symbol = prev AND date_et > last_day),
                             prev IS NULL) AS in_order,
                    s.idx IS NOT NULL AS is_session,
                    coalesce(p.date_et >= l.start_et, true) AS valid_issue,
                    coalesce(trim(p.symbol) <> '' AND isfinite(open) AND isfinite(high)
                        AND isfinite(low) AND isfinite(close) AND isfinite(volume)
                        AND low > 0 AND low <= least(open,close)
                        AND high >= greatest(open,close) AND volume >= 0, false) AS valid_bar
                FROM seq p LEFT JOIN sessions s USING(date_et)
                LEFT JOIN listing_dates l ON p.symbol=l.symbol
            ) SELECT * FROM checked
              WHERE NOT (in_order AND is_session AND valid_issue AND valid_bar)""")
        write_csv(db, output, "invalid_bars", "SELECT * FROM errors ORDER BY symbol,date_et")
        summary["invalid_rows"] = db.execute("SELECT count(*) FROM errors").fetchone()[0]
        db.execute("""CREATE TEMP TABLE usages AS
            SELECT f.*, count(b.date_et) AS applied_rows, min(b.date_et) AS first_applied,
                max(b.date_et) AS last_applied,
                countif(NOT isfinite(b.high*f.pf) OR NOT isfinite(b.volume*f.vf)
                        OR b.low*f.pf<=0) AS bad_scaled_rows
            FROM factors f LEFT JOIN bars b ON f.symbol=b.symbol
                AND b.date_et BETWEEN f.lo AND f.hi GROUP BY ALL""")
        write_csv(db, output, "coverage", "SELECT * FROM usages ORDER BY symbol,lo")
        summary["unused_intervals"], summary["scaled_rows"], summary["bad_scaled_rows"] = db.execute("""
            SELECT countif(applied_rows=0), coalesce(sum(applied_rows),0),
                   coalesce(sum(bad_scaled_rows),0) FROM usages
        """).fetchone()
        diagnostics(db, output, summary)
        summary["structural_pass"] = not any(summary[k] for k in
            ("invalid_rows", "unused_intervals", "bad_scaled_rows"))
        payload = json.loads(json.dumps(summary, default=str))
        temp = output / "summary.writing"
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(output / "summary.json")
        return payload


def diagnostics(db, output, summary):
    # Record all large raw moves even if the manual factors resolve them.
    # Exclude no rows from subsequent comparisons except structurally bad prices.
    db.execute("""CREATE TEMP TABLE discontinuities AS
        WITH scaled AS (
            SELECT b.symbol,b.date_et,b.open,b.close,b.volume,
                coalesce(f.pf,1.) AS factor, s.idx
            FROM bars b JOIN sessions s USING(date_et)
            LEFT JOIN factors f ON b.symbol=f.symbol AND b.date_et BETWEEN f.lo AND f.hi
            WHERE b.close>0 AND b.open>0 AND isfinite(b.close) AND isfinite(b.open)
        ), changes AS (
            SELECT symbol,date_et,volume,open,close,factor,
                lag(date_et) OVER w AS previous_day, lag(close) OVER w AS previous_close,
                lag(factor) OVER w AS previous_factor, idx-lag(idx) OVER w-1 AS missing
            FROM scaled WINDOW w AS (PARTITION BY symbol ORDER BY date_et)
        ), ratios AS (
            SELECT *, open/previous_close AS raw_gap, close/previous_close AS raw_change,
                raw_gap*factor/previous_factor AS adjusted_gap,
                raw_change*factor/previous_factor AS adjusted_change
            FROM changes WHERE previous_day IS NOT NULL
        ), flags AS (
            SELECT *,
                greatest(raw_gap,raw_change,1/raw_gap,1/raw_change)>4 AS large_raw,
                greatest(adjusted_gap,adjusted_change,1/adjusted_gap,1/adjusted_change)>4 AS large_scaled
            FROM ratios
        )
        SELECT p.*, a.symbol IS NOT NULL AS approved,
            EXISTS (SELECT 1 FROM cautions c WHERE c.symbol=p.symbol AND c.severity='hold'
                AND p.date_et>=c.event_day AND (c.first_safe IS NULL
                    OR p.previous_day<c.first_safe)) AS held
        FROM flags p LEFT JOIN approved a USING(symbol,date_et)
        WHERE large_raw OR large_scaled OR missing>=20 OR factor<>previous_factor""")
    write_csv(db, output, "discontinuities", """
        SELECT * FROM discontinuities ORDER BY symbol,date_et""")
    write_csv(db, output, "unresolved", """
        SELECT * FROM discontinuities WHERE large_scaled AND NOT approved AND NOT held
        ORDER BY greatest(adjusted_gap,adjusted_change,1/adjusted_gap,1/adjusted_change)
            DESC,symbol,date_et""")
    keys = ("raw_moves", "scaled_moves", "approved_moves", "held_moves",
            "unresolved_moves", "long_gaps", "unit_boundaries")
    values = db.execute("""SELECT countif(large_raw), countif(large_scaled),
        countif(large_scaled AND approved), countif(large_scaled AND NOT approved AND held),
        countif(large_scaled AND NOT approved AND NOT held), countif(missing>=20),
        countif(factor<>previous_factor) FROM discontinuities""").fetchone()
    summary.update(zip(keys, values))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prices", type=Path, default=ROOT / "stocks" / "美股日线.parquet")
    parser.add_argument("--ledger", type=Path, default=ROOT / "audit")
    parser.add_argument("--output", type=Path, default=ROOT / "audit" / "checks")
    parser.add_argument("--start", type=date.fromisoformat, default=START)
    parser.add_argument("--end", type=date.fromisoformat, default=END)
    args = parser.parse_args()
    result = audit(args.prices, args.ledger, args.output, args.start, args.end)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["structural_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
