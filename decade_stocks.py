"""Extend an existing five-year stock snapshot in a private staging directory.

The newest five years remain the baseline. Earlier bars come from the same
archive version and vendor. When evidence warrants switching a vendor, switch
the entire series and archive every replaced row for audit. Re-used symbols
are clipped using listing_history before the coverage checks. Quarantine
split-related zero-volume placeholders. Individually reviewed corrections
retain the source data and are checked against independent quote files.
This script neither installs a snapshot nor touches the live incremental database.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import io
import json
from math import isfinite, prod
from pathlib import Path
import re
import shutil

import duckdb
import exchange_calendars as xc

from build import RULE, output
from daily import convert
from get_daily import BASE, CHUNK, fetch_range, sha256
from listing_history import install_boundaries

DATA = BASE / "data"
WORK = DATA / "ten_year" / "stocks"
START = date(2016, 12, 25)
CUT = date(2021, 12, 25)
END = date(2026, 12, 24)
HF = "https://huggingface.co/datasets/defeatbeta/yahoo-finance-data/resolve/main/data/"
KAGGLE = "https://api.kaggle.com/v1/datasets/download/ayushkhaire/all-stock-market-data-daily-updates"

# These are whole-series corrections for the pinned data versions only.
# Ticker reuse for SUPN and STRR mixed old issuers into the DefeatBeta series.
# The corresponding Ayush prices track the surviving INDV and HSON histories.
# BHST had a missing consolidation plus a spurious 0.001 close in DefeatBeta.
# MIND's 2023 consolidation appeared twice, producing a 10x price discontinuity.
SOURCE_CHANGES = (
    ("SUPN", "defeatbeta", "ayush", "2026-11-03", "INDV to SUPN",
     "https://www.nasdaqtrader.com/TraderNews.aspx?id=DTN2026-25"),
    ("STRR", "defeatbeta", "ayush", "2025-09-05", "HSON to STRR",
     "https://www.sec.gov/Archives/edgar/data/1210708/000121070825000081/pressreleaseofhudsonglobal.htm"),
    ("BHST", "defeatbeta", "ayush", "2024-06-03", "1-for-35 consolidation",
     "https://bioharvest.com/bioharvest-sciences-inc-announces-completion-of-consolidation/"),
    ("MIND", "defeatbeta", "ayush", "2023-10-16", "single 1-for-10 reverse split",
     "https://nasdaqtrader.com/TraderNews.aspx?id=ECA2023-589"),
)

# Explicit exceptions are keyed by exchange symbol AND day. Never discard a
# reported trade if a vendor revises a previously empty day.
ZERO_SESSIONS = (
    ("MGN", "2026-09-08", "postponed_split_zero",
     "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-635"),
    ("PBM", "2026-01-20", "trading_halt_zero",
     "https://classic.nasdaqtrader.com/TraderNews.aspx?id=eca2026-25"),
    ("SEZL", "2023-09-13", "trading_halt_zero",
     "https://www.nasdaqtrader.com/MicroNews.aspx?id=ERA2023-8"),
    ("MIND", "2023-10-13", "pre_split_flat_zero",
     "https://nasdaqtrader.com/TraderNews.aspx?id=ECA2023-589"),
    ("MFP", "2026-06-26", "opening_range_without_volume",
     "https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-426"),
    ("FACT", "2024-12-20", "opening_range_without_volume",
     "https://www.sec.gov/Archives/edgar/data/2028935/000121390024108628/ea022472801ex99-1_fact2acq.htm"),
    # Adjacent tiny trades carried the same unscaled quote. Those trades make
    # the automatic two-sided test inconclusive for these reviewed zero bars.
    *(("DUKR", day, "unscaled_zero_before_1_for_25",
       "https://www.sec.gov/Archives/edgar/data/1638911/000121390026026927/ea0279194-10k_duke.htm")
      for day in ("2022-08-09", "2023-04-13", "2023-04-14", "2024-08-15",
                  "2024-08-20", "2024-08-21", "2024-08-22", "2024-08-23")),
)


def archives():
    """Pin the exact price and corporate action versions from the original download."""
    original = json.loads((DATA / "raw/extra/daily.json").read_bytes())
    spec = json.loads((DATA / "raw/spec.json").read_bytes())
    key = "US/stock_prices.parquet"
    splits = "US/stock_split_events.parquet"
    return {
        "daily.zip": (KAGGLE, original["size"], original["sha256"]),
        "backup.parquet": (HF + key, spec["footer_index"][key]["file_size"], spec["hashes"][key]),
        "stock_split_events.parquet": (
            HF + splits, spec["footer_index"][splits]["file_size"], spec["hashes"][splits]
        ),
    }


def validated_archive(name, spec, folder, download):
    url, size, digest = spec
    if not (len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)):
        raise ValueError("Invalid SHA-256 manifest")
    for path in (folder / name, DATA / "raw/extra" / name, DATA / "screening/sources" / name):
        if path.is_file() and path.stat().st_size == size and sha256(path) == digest:
            return path
    if not download:
        raise FileNotFoundError(f"Missing verified source {name}. Use --download to fetch it.")
    parts = folder / digest[:12]
    parts.mkdir(exist_ok=True, parents=True)
    chunks = [parts / f"{i:010d}.chunk" for i in range(0, size, CHUNK)]
    with ThreadPoolExecutor(4) as pool:
        tasks = [
            pool.submit(fetch_range, url, p, i * CHUNK, min((i + 1) * CHUNK, size), size)
            for i, p in enumerate(chunks)
        ]
        for task in tasks:
            task.result()
    dest = folder / name
    temp = dest.with_suffix(".joining")
    with temp.open("wb") as out:
        for p in chunks:
            with p.open("rb") as stream:
                shutil.copyfileobj(stream, out, 1 << 20)
    if sha256(temp) != digest:
        raise ValueError(f"Upstream version mismatch for {name}. Do not combine different price vintages.")
    temp.replace(dest)
    for p in chunks:
        p.unlink()
    parts.rmdir()
    return dest


def sessions(db):
    calendar = xc.get_calendar("XNYS", start=START.isoformat(), end=END.isoformat()).sessions
    dates = calendar.strftime("%Y-%m-%d").tolist()
    db.execute(
        """CREATE TEMP TABLE sessions AS SELECT d::DATE AS date_et, i::INTEGER AS idx
           FROM unnest(?::VARCHAR[]) WITH ORDINALITY t(d,i)""",
        [dates],
    )
    return len(dates)


def setup(db, baseline, listing):
    """The live catalogue, not a ticker inferred from a file name, controls identity."""
    db.execute("SET VARIABLE baseline=?", [str(baseline)])
    db.execute(
        """CREATE TEMP TABLE listed AS
            SELECT symbol, source_symbol, category, name, exchange_code
            FROM read_csv(?, all_varchar=true) WHERE etf='N'""",
        [str(listing)],
    )
    db.execute(
        """CREATE TEMP VIEW base AS SELECT * FROM read_parquet(getvariable('baseline'))
            WHERE date_et BETWEEN getvariable('cut_date') AND getvariable('end_date')"""
    )
    db.execute(
        """CREATE TEMP TABLE selected AS
            SELECT symbol, min(source) AS source, min(date_et) AS first_day,
                arg_min(open,date_et) AS first_open, count(DISTINCT source) AS vendors,
                count(DISTINCT asset_type) AS classifications, min(asset_type) AS asset_type,
                count(*) AS n FROM base GROUP BY symbol"""
    )
    bad = db.execute("""SELECT count(*) FROM selected s FULL JOIN listed l USING(symbol)
        WHERE s.vendors IS DISTINCT FROM 1 OR s.classifications<>1
           OR s.asset_type IS DISTINCT FROM l.category""").fetchone()[0]
    if bad:
        raise ValueError(f"Base snapshot and exchange directory disagree on {bad} securities")
    for field in ("symbol", "source_symbol"):
        if db.execute(f"SELECT count(*) - count(DISTINCT {field}) FROM listed").fetchone()[0]:
            raise ValueError("Ambiguous exchange symbol mapping")
    install_boundaries(db)


def normalize(db, ayush, backup, folder):
    """Cross-check both sources on the old interval before combining time spans."""
    out = folder / "sources.parquet"
    db.execute("SET VARIABLE vendor_a=?", [str(ayush)])
    db.execute("SET VARIABLE vendor_b=?", [str(backup)])
    db.execute(f"""CREATE TEMP VIEW inputs AS
        WITH b AS (
            SELECT l.symbol, try_cast(b.report_date AS DATE) AS date_et,
                b.open::DOUBLE AS open, b.high::DOUBLE AS high, b.low::DOUBLE AS low,
                b.close::DOUBLE AS close, b.volume::DOUBLE AS volume, 'defeatbeta' AS source
            FROM read_parquet(getvariable('vendor_b')) b JOIN listed l ON b.symbol=l.source_symbol
            WHERE try_cast(b.report_date AS DATE) BETWEEN getvariable('start_date') AND getvariable('end_date')
        )
        SELECT l.symbol, a.date_et, a.open, a.high, a.low, a.close, a.volume, a.source
        FROM read_parquet(getvariable('vendor_a')) a JOIN listed l ON a.symbol=l.source_symbol
        SEMI JOIN sessions USING(date_et)
        UNION ALL
        SELECT * FROM b SEMI JOIN sessions USING(date_et) WHERE {RULE}
        QUALIFY count(*) OVER (PARTITION BY symbol,date_et)=1""")
    output(db, "SELECT * FROM inputs ORDER BY source, symbol, date_et", out)
    return out


def source_checks(db, prices, folder):
    db.execute("SET VARIABLE prices=?", [str(prices)])
    db.execute("CREATE TEMP VIEW full_prices AS FROM read_parquet(getvariable('prices'))")
    db.execute("""CREATE TEMP VIEW original_prices AS
        SELECT p.* FROM full_prices p JOIN selected s USING(symbol,source)""")
    db.execute("""CREATE TEMP TABLE overlap AS
        SELECT symbol, count(*) AS matched, countif(
              (a.open,a.high,a.low,a.close,a.volume)
              IS DISTINCT FROM (b.open,b.high,b.low,b.close,b.volume)) AS mismatched
        FROM original_prices a JOIN base b USING(symbol,date_et,source)
        WHERE a.date_et >= getvariable('cut_date')
        GROUP BY symbol""")
    output(db, """SELECT s.symbol,s.source,s.n AS expected,coalesce(o.matched,0) AS matched,
                coalesce(o.mismatched,0) AS mismatched FROM selected s LEFT JOIN overlap o USING(symbol)
                WHERE s.source IN ('ayush','defeatbeta') ORDER BY s.symbol""",
           folder / "overlap.csv")
    bad = db.execute("""SELECT count(*) FROM selected s LEFT JOIN overlap o USING(symbol)
          WHERE s.source IN ('ayush','defeatbeta')
          AND (s.n IS DISTINCT FROM o.matched OR o.mismatched<>0)""").fetchone()[0]
    if bad:
        raise ValueError(f"Failed OHLCV overlap check for {bad} symbols")
    apply_source_changes(db, folder)
    output(db, """SELECT p.symbol,p.source,min(p.date_et) AS first_day,max(p.date_et) AS last_day,
        count(*) AS bars,countif(volume>0) AS traded_days,
        countif(date_et<getvariable('cut_date')) AS earlier, p.source=s.source AS chosen
        FROM full_prices p JOIN chosen_series s USING(symbol) GROUP BY ALL ORDER BY symbol,source""",
        folder / "vendor_coverage.csv")
    db.execute("""CREATE TEMP VIEW earlier_crosscheck AS
        SELECT a.symbol,a.date_et,a.close AS ayush,b.close AS defeatbeta,
               abs(a.close-b.close) AS diff,abs(a.close-b.close)/greatest(a.close,b.close) AS relative_diff,
               abs(a.volume-b.volume) AS volume_diff,
               greatest(abs(a.open-b.open),abs(a.high-b.high),abs(a.low-b.low),
                        abs(a.close-b.close)) AS ohlc_diff
        FROM full_prices a JOIN full_prices b USING(symbol,date_et)
        WHERE a.source='ayush' AND b.source='defeatbeta' AND a.date_et<getvariable('cut_date')""")
    output(db, """SELECT symbol,count(*) AS compared,
               countif(diff<=0.010001) AS within_cent,
               countif(diff>0.010001 AND relative_diff>0.005) AS over_half_percent,
               countif(ohlc_diff<=0.010001) AS all_prices_within_cent,
               countif(volume_diff=0) AS volume_matches,max(relative_diff) AS max_relative_diff
               FROM earlier_crosscheck GROUP BY symbol ORDER BY symbol""", folder / "crosscheck.csv")
    output(db, """SELECT * FROM earlier_crosscheck WHERE diff>0.010001 AND relative_diff>0.005
               ORDER BY symbol,date_et""", folder / "crosscheck_flags.parquet")


def apply_source_changes(db, folder):
    """Keep an audit trail for an explicit, evidence-backed complete series change."""
    db.execute("""CREATE TEMP TABLE overrides (
        symbol VARCHAR PRIMARY KEY, old_vendor VARCHAR, new_vendor VARCHAR,
        effective DATE, reason VARCHAR, evidence VARCHAR)""")
    db.executemany("INSERT INTO overrides VALUES (?,?,?,?,?,?)", SOURCE_CHANGES)
    db.execute("""CREATE TEMP TABLE changed AS
        SELECT o.* FROM overrides o JOIN selected s ON o.symbol=s.symbol AND o.old_vendor=s.source""")
    db.execute("""CREATE TEMP TABLE chosen_series AS
        SELECT s.* REPLACE (coalesce(c.new_vendor,s.source) AS source)
        FROM selected s LEFT JOIN changed c USING(symbol)""")
    db.execute("""CREATE TEMP VIEW primary_prices AS
        SELECT p.* FROM full_prices p JOIN chosen_series s USING(symbol,source)""")
    db.execute("""CREATE TEMP VIEW replacement AS
        SELECT p.symbol,p.date_et,p.open,p.high,p.low,p.close,p.volume,s.asset_type,
               p.source,'unknown' AS adjustment,p.volume=0 AS zero_volume
        FROM primary_prices p JOIN changed c USING(symbol) JOIN selected s USING(symbol)""")
    db.execute("""CREATE TEMP TABLE superseded AS
        SELECT p.symbol,p.date_et,p.open,p.high,p.low,p.close,p.volume,s.asset_type,
               p.source,'unknown' AS adjustment,p.volume=0 AS zero_volume
        FROM original_prices p JOIN changed c USING(symbol) JOIN selected s USING(symbol)
        WHERE p.date_et<getvariable('cut_date')
        UNION ALL SELECT b.* FROM base b JOIN changed c USING(symbol)""")
    if db.execute("""SELECT count(*) FROM superseded a FULL JOIN replacement b USING(symbol,date_et)
            WHERE a.symbol IS NULL OR b.symbol IS NULL""").fetchone()[0]:
        raise ValueError("A vendor replacement must cover exactly the same trading dates")
    output(db, """SELECT a.*,c.new_vendor,c.effective,c.reason,c.evidence
                  FROM superseded a JOIN changed c USING(symbol) ORDER BY symbol,date_et""",
           folder / "superseded.parquet")
    output(db, """SELECT c.symbol,c.old_vendor,c.new_vendor,c.effective,c.reason,c.evidence,
               count(*) AS replaced,countif(a.date_et>=getvariable('cut_date')) AS replaced_baseline,
               countif(abs(a.close-b.close)>0.010001) AS close_over_cent,
               countif(a.volume<>b.volume) AS volume_changes,
               countif(abs(a.close-b.close)>0.010001 AND abs(a.close-b.close)/greatest(a.close,b.close)>0.005)
                   AS close_over_half_percent
        FROM superseded a JOIN replacement b USING(symbol,date_et) JOIN changed c USING(symbol)
        GROUP BY ALL ORDER BY c.symbol""", folder / "source_changes.csv")
    db.execute("""CREATE TEMP VIEW current_base AS
        SELECT b.* FROM base b ANTI JOIN changed USING(symbol)
        UNION ALL SELECT * FROM replacement WHERE date_et>=getvariable('cut_date')""")


def candidate(db, folder):
    """Never pick a different source merely because it has an older first row."""
    db.execute("""CREATE TEMP VIEW raw_history AS
        SELECT p.symbol, p.date_et,p.open,p.high,p.low,p.close,p.volume,
            s.asset_type,p.source,'unknown' AS adjustment,p.volume=0 AS zero_volume
        FROM primary_prices p JOIN chosen_series s USING(symbol,source)
        WHERE date_et<getvariable('cut_date')
        UNION ALL SELECT * FROM current_base""")
    output(db, """SELECT r.*,d.start_et,d.issuer,d.evidence
               FROM raw_history r JOIN listing_dates d USING(symbol)
               WHERE date_et<start_et ORDER BY symbol,date_et""", folder / "pre_listing.parquet")
    dest = folder / "candidate.parquet"
    output(db, """SELECT r.* FROM raw_history r LEFT JOIN listing_dates d USING(symbol)
           WHERE start_et IS NULL OR date_et>=start_et ORDER BY symbol,date_et""", dest)
    db.execute("SET VARIABLE candidate=?", [str(dest)])
    db.execute("CREATE TEMP VIEW history AS FROM read_parquet(getvariable('candidate'))")
    db.execute("""CREATE TEMP TABLE seams AS
        WITH t AS (
            SELECT symbol,max(date_et) AS before_day,arg_max(close,date_et) AS before_close,
                   count(*) AS extended
            FROM history WHERE date_et<getvariable('cut_date') GROUP BY symbol
        )
        SELECT t.*,s.source,s.first_day,s.first_open, b.idx-a.idx-1 AS missing,
               s.first_open/t.before_close AS price_ratio
        FROM t JOIN (
            SELECT symbol,min(source) AS source,min(date_et) AS first_day,arg_min(open,date_et) AS first_open
            FROM current_base GROUP BY symbol
        ) s USING(symbol)
        JOIN sessions a ON t.before_day=a.date_et
        JOIN sessions b ON s.first_day=b.date_et""")
    output(db, "SELECT * FROM seams ORDER BY missing DESC, abs(ln(price_ratio)) DESC", folder / "seams.csv")
    output(db, """WITH ordered AS (
        SELECT symbol,date_et,source,open,close,volume,idx,
               lag(date_et) OVER w AS previous_day,lag(idx) OVER w AS previous_idx,
               lag(close) OVER w AS previous_close
        FROM history JOIN sessions USING(date_et)
        WINDOW w AS (PARTITION BY symbol ORDER BY date_et)
    ) SELECT symbol,source,previous_day,date_et,idx-previous_idx-1 AS missing,
        previous_close,open,close,volume,open/previous_close AS price_ratio
      FROM ordered
      WHERE idx-previous_idx>1 OR open/previous_close NOT BETWEEN 0.5 AND 2
      ORDER BY symbol,date_et""", folder / "gaps_and_jumps.csv")
    print("Candidate ready:", dest, flush=True)
    return dest


def zero_checks(db, folder, splits):
    """Preserve ordinary no-trade days. Quarantine flat bars only with split evidence."""
    db.execute("""CREATE TEMP TABLE split_data (
               symbol VARCHAR, report_date DATE, split_factor VARCHAR)""")
    if splits is not None:
        db.execute("""INSERT INTO split_data SELECT DISTINCT symbol,report_date::DATE,split_factor
            FROM read_parquet(?)""", [str(splits)])
    # A run must be all-zero volume at one constant price, with observed bars on
    # both sides for exclusion. No decisions are based solely on a price jump.
    db.execute("""CREATE TEMP TABLE flat_runs AS
        WITH z AS (
            SELECT q.symbol, q.date_et, q.close AS z_price,
                q.zero_volume AND q.high=q.low AS isflat,
                lag(q.close) OVER w AS pc, lead(q.open) OVER w AS next_open,
                lag(q.volume) OVER w AS pv, lead(q.volume) OVER w AS nv,
                lag(q.zero_volume AND q.high=q.low) OVER w AS pf,
                lead(q.zero_volume AND q.high=q.low) OVER w AS nf,
                lag(q.date_et) OVER w AS pd, lead(q.date_et) OVER w AS nd
            FROM eligible q SEMI JOIN (SELECT DISTINCT symbol FROM eligible WHERE zero_volume) t USING(symbol)
            WINDOW w AS (PARTITION BY q.symbol ORDER BY q.date_et)
        ), edges AS (
            SELECT *, pc IS DISTINCT FROM z_price OR pf IS DISTINCT FROM TRUE AS first_zero,
                next_open IS DISTINCT FROM z_price OR nf IS DISTINCT FROM TRUE AS last_zero
            FROM z WHERE isflat
        ), islands AS (
            SELECT *,sum(first_zero) OVER (PARTITION BY symbol ORDER BY date_et) AS run
            FROM edges
        ), grouped AS (
            SELECT symbol, min(date_et) AS start_day, max(date_et) AS last_day, count(*) AS n, z_price,
                min(pd) FILTER(first_zero) AS pd, min(pc) FILTER(first_zero) AS pc,
                min(pv) FILTER(first_zero) AS pv, max(nd) FILTER(last_zero) AS nd,
                max(next_open) FILTER(last_zero) AS next_open, max(nv) FILTER(last_zero) AS nv
            FROM islands GROUP BY symbol, z_price, run
        ) SELECT *, z_price/pc AS entering, next_open/z_price AS leaving, next_open/pc AS span
          FROM grouped""")
    # After a split, a stale unscaled close can survive on the feed for several
    # days. Before a split, require >=5 separate exact-scale reversals bracketed
    # by real trades to identify intermittently unscaled no-trade placeholders.
    db.execute("""CREATE TEMP TABLE zero_blocks AS
        WITH sp AS (
            SELECT l.symbol, b.report_date AS ex, b.split_factor,
                try_cast(split_part(b.split_factor,':',1) AS DOUBLE) /
                try_cast(split_part(b.split_factor,':',2) AS DOUBLE) AS f
            FROM split_data b JOIN listed l ON b.symbol=l.source_symbol
        ), matched AS (
            SELECT q.*, ex, split_factor, f,
                start_day-ex BETWEEN 0 AND 7 AND abs(entering/f-1)<=0.000001
                  AND ((f<=0.667 AND leaving>1.5) OR (f>=1.5 AND leaving<0.8)) AS event_match,
                ex>last_day AND pv>0 AND nv>0 AND span BETWEEN 1.0/3 AND 3
                  AND abs(entering/f-1)<=0.011 AND abs(z_price-pc*f)<=greatest(0.00051,pc*f*0.0001)
                  AND ((f<=0.1 AND leaving>=5) OR (f>=10 AND leaving<=0.2)) AS repeated
            FROM flat_runs q JOIN sp s USING(symbol)
            WHERE f>0 AND isfinite(f) AND ex<=getvariable('end_date')
        ), stats AS (
            SELECT *, countif(repeated) OVER (PARTITION BY symbol,f,ex) AS observations
            FROM matched
        ) SELECT * FROM stats WHERE event_match OR (repeated AND observations>=5)
          QUALIFY row_number() OVER (
              PARTITION BY symbol,start_day ORDER BY event_match DESC, abs(start_day-ex),split_factor)=1""")
    db.execute("""CREATE TEMP TABLE zero_events (
        symbol VARCHAR, date_et DATE, reason VARCHAR, evidence VARCHAR, PRIMARY KEY(symbol,date_et))""")
    db.executemany("INSERT INTO zero_events VALUES (?,?,?,?)", ZERO_SESSIONS)
    db.execute("""CREATE TEMP TABLE zero_issues AS
        WITH detected AS (
        SELECT h.symbol, h.date_et,
            CASE WHEN v.event_match THEN 'split_flat_zero' ELSE 'repeated_unit_error' END AS reason,
            concat('DefeatBeta ', v.ex, ' ', v.split_factor, ' | prior close=', round(v.pc,8),
                   ' | zero-volume price=', round(v.z_price,8), ' | next open=', round(v.next_open,8),
                   ' | pre-split blocks=', v.observations) AS evidence
        FROM eligible h JOIN zero_blocks v ON h.symbol=v.symbol AND h.date_et BETWEEN v.start_day AND v.last_day
        WHERE h.zero_volume AND h.high=h.low AND h.close=v.z_price
        ), reviewed AS (
            SELECT e.* FROM eligible h JOIN zero_events e USING(symbol,date_et)
            WHERE h.zero_volume AND (e.reason<>'opening_range_without_volume' OR h.high>h.low)
              AND (e.reason<>'unscaled_zero_before_1_for_25' OR
                   (h.high=h.low AND round(h.close,6) IN (0.22,0.096,0.065)))
        ) SELECT * FROM reviewed UNION ALL
          SELECT d.* FROM detected d ANTI JOIN reviewed USING(symbol,date_et)""")
    output(db, "SELECT * FROM zero_issues ORDER BY symbol,date_et", folder / "zero_anomalies.csv")
    output(db, """SELECT h.*,z.reason,z.evidence FROM eligible h JOIN zero_issues z USING(symbol,date_et)
                  ORDER BY h.symbol,h.date_et""", folder / "zero_anomalies.parquet")
    db.execute("""CREATE TEMP TABLE zero_review AS
        SELECT r.* FROM flat_runs r ANTI JOIN zero_issues z ON r.symbol=z.symbol AND r.start_day=z.date_et
        WHERE entering NOT BETWEEN 0.5 AND 2 OR leaving NOT BETWEEN 0.5 AND 2
           OR (pd IS NULL AND start_day>getvariable('start_date')+7)""")
    output(db, "SELECT * FROM zero_review ORDER BY symbol,start_day", folder / "zero_review.csv")


def _verified_response(path, digest, error):
    """Parse only the same response bytes whose digest the manifest pins."""
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != digest:
        raise ValueError(error)
    return body


def _sina_bar(body, day):
    """Read a single date from Sina's unadjusted JSON array without executing JSONP."""
    data = json.loads(body.decode("utf-8").split("usdaily=(", 1)[1].split(");", 1)[0])
    quotes = [tuple(float(q[k]) for k in ("o", "h", "l", "c", "v")) for q in data if q["d"] == day]
    if len(quotes) != 1:
        raise ValueError("Missing or duplicate secondary historical quote")
    return quotes[0]


class _ReviewManifest:
    """Pin each short review CSV together with the location of its evidence."""

    def __init__(self, path):
        self.parent = path.parent.resolve()
        self.body = path.read_bytes()

    def digest(self):
        return hashlib.sha256(self.body).hexdigest()


def _checked_rows(path, listed, *, reviewed_aliases=False):
    """Keep a validated observation and its review fields from the same CSV record."""
    suffix = {"Q": "OQ", "N": "N", "A": "AM", "F": "AM"}
    # The May 2021 source used the two companies' exchange tickers at that time.
    aliases = {("SHEL", "2021-05-05"): "RDS.A", ("WLY", "2021-05-05"): "JW.A"}
    manifest = path if isinstance(path, _ReviewManifest) else _ReviewManifest(path)
    folder = manifest.parent
    cache = {}
    with io.StringIO(manifest.body.decode("utf-8-sig"), newline="") as f:
        for row in csv.DictReader(f):
            symbol, day, source = row["symbol"], row["date_et"], row["source"]
            ticker, digest, response = row["ticker"], row["sha256"], row["path"]
            payload = (folder / response).resolve()
            if not payload.is_relative_to(folder):
                raise ValueError("A gap response must be stored with its manifest")
            if reviewed_aliases and source == "sina" and row["alias"] == symbol:
                if ticker != symbol or payload.name != symbol + "_sina.txt":
                    raise ValueError("Unverified full-history quote")
                body = _verified_response(payload, digest, "Unverified full-history quote")
                prices = _sina_bar(body, day)
                if prices != tuple(float(row[k]) for k in ("open", "high", "low", "close", "volume")):
                    raise ValueError("Full-history quote does not match the manifest")
                yield (symbol, date.fromisoformat(day), *prices, source, ticker, response, digest,
                       row["url"], row["note"]), row
                continue
            if reviewed_aliases:
                # Preferred shares may have moved from Nasdaq to NYSE. Do
                # not silently substitute common stock for a preferred class.
                keys = {symbol.replace("$", "-"), row["alias"]}
                allowed = {f"us{key}.{venue}" for key in keys for venue in suffix.values()}
            else:
                allowed = {f"us{aliases.get((symbol, day), symbol)}.{suffix[listed[symbol]]}"}
            if ticker not in allowed or source not in ("tencent", "tencent_otc"):
                raise ValueError(f"Wrong source or listing in gap manifest: {symbol} {day}")
            if payload.suffix != ".json":
                raise ValueError("A gap response must be stored with its manifest")
            if payload not in cache:
                content = payload.read_bytes()
                cache[payload] = hashlib.sha256(content).hexdigest(), json.loads(content)
            actual, raw = cache[payload]
            if digest != actual or raw.get("code") != 0:
                raise ValueError(f"Unverified quote response for {ticker}")
            daily = raw["data"][ticker].get("day", ())
            matches = [bar for bar in daily if bar[0] == day]
            if len(matches) != 1:
                raise ValueError(f"Expected exactly one unadjusted bar for {ticker} {day}")
            # Tencent day tuples use date, open, close, high, low, volume.
            prices = tuple(float(matches[0][i]) for i in (1,3,4,2,5))
            if prices != tuple(float(row[k]) for k in ("open", "high", "low", "close", "volume")):
                raise ValueError(f"Gap manifest disagrees with payload for {ticker} {day}")
            yield (symbol, date.fromisoformat(day), *prices, source, ticker, response, digest,
                   row["url"], row["note"]), row


def read_gap_manifest(path, listed, *, reviewed_aliases=False):
    """Yield just the bar columns expected by the additions table."""
    for bar, _ in _checked_rows(path, listed, reviewed_aliases=reviewed_aliases):
        yield bar


def gap_checks(db, folder, fills):
    """Reject duplication, pre-listing bars, flat placeholders and non-session dates."""
    db.execute("""CREATE TEMP TABLE additions (
        symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
        volume DOUBLE, source VARCHAR, ticker VARCHAR, path VARCHAR, sha256 VARCHAR,
        url VARCHAR, note VARCHAR, PRIMARY KEY(symbol,date_et))""")
    if fills is not None:
        listings = dict(db.execute("SELECT symbol,exchange_code FROM listed").fetchall())
        rows = list(read_gap_manifest(fills, listings))
        if rows:
            db.executemany("INSERT INTO additions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        if db.execute(f"""SELECT count(*) FROM additions g LEFT JOIN sessions s USING(date_et)
            LEFT JOIN listing_dates l USING(symbol)
            WHERE s.date_et IS NULL OR g.date_et<l.start_et OR NOT coalesce({RULE},false)
                OR g.volume<=0 OR g.volume<>floor(g.volume)""").fetchone()[0]:
            raise ValueError("A gap quote violates listing, calendar or price constraints")
        if db.execute("""SELECT count(*) FROM additions g SEMI JOIN history h USING(symbol,date_et)
                       """).fetchone()[0]:
            raise ValueError("Cannot overwrite an existing or quarantined daily bar")
        if db.execute("""WITH bounds AS (
                SELECT symbol,min(date_et) AS first_day,max(date_et) AS last_day
                FROM eligible GROUP BY symbol)
            SELECT count(*) FROM additions g LEFT JOIN bounds b USING(symbol)
            WHERE b.first_day IS NULL OR g.date_et NOT BETWEEN b.first_day AND b.last_day""").fetchone()[0]:
            raise ValueError("Supplementary bar is outside the observed history")
    db.execute("""CREATE TEMP VIEW gap_prices AS
        SELECT g.symbol,g.date_et,g.open,g.high,g.low,g.close,g.volume,l.category AS asset_type,
               g.source,'unadjusted' AS adjustment,false AS zero_volume
        FROM additions g JOIN listed l USING(symbol)""")
    output(db, """SELECT a.*,l.name FROM additions a JOIN listed l USING(symbol)
               ORDER BY a.symbol,a.date_et""", folder / "fills.csv")
    output(db, "SELECT * FROM gap_prices ORDER BY symbol,date_et", folder / "fills.parquet")


def revise_early_history(db, folder, corrections):
    """Only replace a reviewed older bar if both vendors give identical raw OHLCV."""
    db.execute("""CREATE TEMP TABLE checked_bars (
        symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
        volume DOUBLE, source VARCHAR, ticker VARCHAR, path VARCHAR, sha256 VARCHAR,
        url VARCHAR, note VARCHAR, second_path VARCHAR, second_sha256 VARCHAR, basis DOUBLE,
        old_open DOUBLE, old_high DOUBLE, old_low DOUBLE, old_close DOUBLE, old_volume DOUBLE,
        PRIMARY KEY(symbol,date_et))""")
    if corrections is not None:
        listings = dict(db.execute("SELECT symbol,exchange_code FROM listed").fetchall())
        root = corrections.parent.resolve()
        for bar, details in _checked_rows(corrections, listings):
            symbol, day = bar[:2]
            # The quote is always raw in the manifest. Only BCTX uses an existing
            # 10x vendor price basis here, independent of its separate 1:15 action.
            if symbol == "BCTX" and date(2021, 2, 24) <= day <= date(2021, 3, 5):
                prior, basis = "BCTX", 10.0
            elif symbol == "QUCY" and day == date(2021, 11, 5):
                prior, basis = "MYNZ", 1.0
            else:
                raise ValueError(f"Unsupported historical replacement {symbol} {day}")
            second_path = (root / details["second_path"]).resolve()
            if not second_path.is_relative_to(root) or second_path.name != prior + "_sina.txt":
                raise ValueError("Invalid secondary source for historical correction")
            body = _verified_response(second_path, details["second_sha256"],
                                      "Invalid secondary source for historical correction")
            if _sina_bar(body, day.isoformat()) != bar[2:7]:
                raise ValueError("Historical sources disagree on OHLCV")
            old = [float(details["old_" + k]) for k in ("open", "high", "low", "close", "volume")]
            db.execute("INSERT INTO checked_bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [*bar, details["second_path"], details["second_sha256"], basis, *old])
    if db.execute("""SELECT count(*) FROM checked_bars c LEFT JOIN eligible h USING(symbol,date_et)
        WHERE h.symbol IS NULL OR c.date_et>=getvariable('cut_date') OR c.volume<=0 OR c.low>=c.high OR
          (c.old_open,c.old_high,c.old_low,c.old_close,c.old_volume)
            IS DISTINCT FROM (h.open,h.high,h.low,h.close,h.volume)""").fetchone()[0]:
        raise ValueError("Historical correction is stale or ineligible")
    db.execute("""CREATE TEMP VIEW revised AS
        SELECT c.symbol,c.date_et,c.open*c.basis AS open,c.high*c.basis AS high,
            c.low*c.basis AS low,c.close*c.basis AS close,c.volume/c.basis AS volume,
            l.category AS asset_type,'tencent_sina' AS source,
            CASE WHEN c.basis=1 THEN 'unadjusted' ELSE 'vendor_basis' END AS adjustment,false AS zero_volume
        FROM checked_bars c JOIN listed l USING(symbol)""")
    output(db, """SELECT c.*,r.open AS new_open,r.high AS new_high,r.low AS new_low,
                r.close AS new_close,r.volume AS new_volume
                FROM checked_bars c JOIN revised r USING(symbol,date_et) ORDER BY c.symbol,c.date_et""",
           folder / "bar_corrections.csv")
    output(db, """SELECT h.* FROM eligible h SEMI JOIN revised r USING(symbol,date_et)
                 ORDER BY h.symbol,h.date_et""", folder / "superseded_bars.parquet")


def alias_basis(db, symbol, alias, day):
    """Keep the existing vendor's units for a small number of reviewed consolidations."""
    expected = {
        ("FXHO", "WTO", date(2023, 9, 5)): (25, 10, 100, 5, 10),
        ("WORX", "WORX", date(2019, 11, 27)): (15, 15, 12),
    }.get((symbol, alias, day))
    if not expected:
        return 1
    factors = db.execute("""SELECT symbol,list(split_factor ORDER BY report_date)
        FROM split_data WHERE symbol IN (?,?) AND report_date>? AND report_date<=getvariable('end_date')
        GROUP BY symbol""", [symbol, alias, day]).fetchall()
    if len(factors) != len({symbol, alias}) or any(
        values != [f"1:{n}" for n in expected] for _, values in factors
    ):
        raise ValueError(f"Missing consolidation evidence for {symbol}")
    return prod(expected)


def revise_aliases(db, folder, manifest):
    """Check named predecessor symbols against pinned quotes and nearby traded days."""
    db.execute("""CREATE TEMP TABLE alias_checks (
        symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
        volume DOUBLE, source VARCHAR, ticker VARCHAR, path VARCHAR, sha256 VARCHAR,
        url VARCHAR, note VARCHAR, alias VARCHAR, old_close DOUBLE, basis DOUBLE,
        PRIMARY KEY(symbol,date_et))""")
    if manifest is not None:
        for bar, details in _checked_rows(manifest, {}, reviewed_aliases=True):
            prefix = ("https://stock.finance.sina.com.cn/usstock/" if details["source"] == "sina"
                      else "https://www.sec.gov/Archives/")
            if not details["url"].startswith(prefix) or not details["note"].strip():
                raise ValueError("A reviewed alias needs filing evidence")
            basis = alias_basis(db, bar[0], details["alias"], bar[1])
            db.execute("INSERT INTO alias_checks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [*bar, details["alias"], float(details["old_close"]), basis])
    db.execute("""CREATE TEMP TABLE predecessor AS
        SELECT v.symbol AS alias, v.report_date::DATE AS date_et, v.open AS vendor_open,
            v.high AS vendor_high, v.low AS vendor_low, v.close AS vendor_close, v.volume AS vendor_volume
        FROM read_parquet(getvariable('vendor_b')) v
        SEMI JOIN alias_checks a ON a.alias=v.symbol
        WHERE v.report_date::DATE BETWEEN getvariable('start_date') AND getvariable('end_date')""")
    db.execute("""CREATE TEMP TABLE alias_evidence AS
        WITH neighbours AS (
            SELECT a.symbol, a.date_et, count(DISTINCT h.date_et) AS matches
            FROM alias_checks a JOIN eligible h ON h.symbol=a.symbol AND abs(h.date_et-a.date_et)<=45
            JOIN predecessor p ON p.alias=a.alias AND p.date_et=h.date_et
            WHERE (a.basis=1 AND h.volume>0 AND p.vendor_volume>0 AND abs(h.close-p.vendor_close)<0.0051)
               OR (a.basis>1 AND h.high>h.low AND p.vendor_high>p.vendor_low
                   AND abs(h.close-p.vendor_close)/a.basis<0.00051)
            GROUP BY a.symbol,a.date_et
        )
        SELECT a.*,p.* EXCLUDE(alias,date_et),n.matches
        FROM alias_checks a LEFT JOIN predecessor p USING(alias,date_et)
        LEFT JOIN neighbours n USING(symbol,date_et)""")
    # The original alias feeds round some quantities to hundreds. Require an
    # exact match at their recorded precision and retain the full share count.
    bad = db.execute("""SELECT a.symbol,a.date_et FROM alias_evidence a
        LEFT JOIN eligible h USING(symbol,date_et)
        LEFT JOIN (SELECT symbol,date_et FROM zero_issues UNION ALL
                   SELECT symbol,date_et FROM revised) x USING(symbol,date_et)
        WHERE x.symbol IS NOT NULL OR h.symbol IS NULL OR h.volume<>0 OR h.low<>h.high
            OR h.close IS DISTINCT FROM a.old_close OR (a.alias=a.symbol AND a.source<>'sina')
            OR a.vendor_open IS NULL OR a.vendor_high IS NULL OR a.vendor_low IS NULL OR a.vendor_close IS NULL
            OR coalesce(a.matches,0)<20 OR NOT coalesce((
                a.volume>0 AND a.volume=floor(a.volume) AND a.low<a.high
                AND least(a.vendor_open,a.vendor_low,a.vendor_high,a.vendor_close)>0
                AND greatest(abs(a.open-a.vendor_open/a.basis),abs(a.high-a.vendor_high/a.basis),
                    abs(a.low-a.vendor_low/a.basis),abs(a.close-a.vendor_close/a.basis))
                    < CASE WHEN a.basis=1 THEN 0.0051 ELSE 0.00051 END
                AND a.vendor_volume>0 AND (round(a.volume/a.basis)=a.vendor_volume OR
                    (a.basis=1 AND round(a.volume,-2)=a.vendor_volume))),false)
        LIMIT 1""").fetchone()
    if bad or db.execute("SELECT count(*) FROM alias_evidence").fetchone() != db.execute(
        "SELECT count(*) FROM alias_checks"
    ).fetchone():
        raise ValueError(f"Unverified alias or non-placeholder quote: {bad}")
    db.execute("""CREATE TEMP VIEW alias_bars AS
        SELECT a.symbol,a.date_et,a.vendor_open::DOUBLE AS open,a.vendor_high::DOUBLE AS high,
            a.vendor_low::DOUBLE AS low,a.vendor_close::DOUBLE AS close,
            CASE WHEN a.basis=1 THEN a.volume ELSE a.vendor_volume END::DOUBLE AS volume,
            h.asset_type,a.source||'_defeatbeta_alias' AS source,
            CASE WHEN a.basis=1 THEN 'unadjusted' ELSE 'vendor_basis' END AS adjustment,false AS zero_volume
        FROM alias_evidence a JOIN eligible h USING(symbol,date_et)""")
    output(db, """SELECT a.*,b.open AS new_open,b.high AS new_high,b.low AS new_low,
                  b.close AS new_close,b.volume AS new_volume
                  FROM alias_evidence a JOIN alias_bars b USING(symbol,date_et) ORDER BY symbol,date_et""",
           folder / "alias_corrections.csv")
    output(db, """SELECT h.* FROM eligible h SEMI JOIN alias_bars a USING(symbol,date_et)
                 ORDER BY h.symbol,h.date_et""", folder / "superseded_alias_bars.parquet")


def _stockanalysis_bar(body, symbol, day):
    """Read unadjusted quotes from a saved public history table, without executing scripts."""
    html = body.decode("utf-8")
    title = re.search(r"<title>([^<]*)</title>", html)
    # The optional adjusted-close column is deliberately ignored.
    headers = re.split(r'cols:\["t","o","h","l","c",(?:"a",)?"v"\],v:', html)
    if (not title or f"({symbol})" not in title[1] or len(headers) != 2):
        raise ValueError("Unexpected secondary quote symbol or table format")
    # JSON requires a leading zero on positive fractions such as .095.
    table, _ = json.JSONDecoder().raw_decode(re.sub(r"(?<=[\[,])\.(?=\d)", "0.", headers[1]))
    if len(table) not in (6, 7) or table[0].count(day.isoformat()) != 1:
        raise ValueError("Missing or duplicate secondary day")
    rows = [r for r in zip(*table, strict=True) if r[0] == day.isoformat()]
    return tuple(float(rows[0][i]) for i in (1, 2, 3, 4, -1))


def _nasdaq_bar(body, symbol, day):
    """Parse a dated Nasdaq historical quote, including the exact share-class code."""
    reply = json.loads(body)
    data = reply["data"]
    if (reply["status"]["rCode"] != 200 or not data
            or data["symbol"] not in (symbol, symbol.replace(".", "/"))):
        raise ValueError("Unexpected Nasdaq listing")
    rows = [r for r in data["tradesTable"]["rows"] if r["date"] == day.strftime("%m/%d/%Y")]
    if len(rows) != 1:
        raise ValueError("Missing or duplicate Nasdaq historical quote")
    return tuple(float(rows[0][key].replace("$", "").replace(",", ""))
                 for key in ("open", "high", "low", "close", "volume"))


def revise_partials(db, folder, manifest):
    """Replace reviewed, positive but incomplete sessions using two pinned OHLCV replies."""
    db.execute("""CREATE TEMP TABLE partial_checks (
        symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
        volume DOUBLE, source VARCHAR, ticker VARCHAR, path VARCHAR, sha256 VARCHAR,
        url VARCHAR, note VARCHAR, second_path VARCHAR, second_sha256 VARCHAR, second_url VARCHAR,
        old_open DOUBLE, old_high DOUBLE, old_low DOUBLE, old_close DOUBLE, old_volume DOUBLE,
        raw_open DOUBLE, raw_high DOUBLE, raw_low DOUBLE, raw_close DOUBLE, secondary VARCHAR,
        PRIMARY KEY(symbol,date_et))""")
    if manifest is not None:
        listings = dict(db.execute("SELECT symbol,exchange_code FROM listed").fetchall())
        root = manifest.parent.resolve()
        for bar, details in _checked_rows(manifest, listings):
            symbol, day = bar[:2]
            other = (root / details["second_path"]).resolve()
            if bar[7] != "tencent" or not other.is_relative_to(root) or not bar[-1].strip():
                raise ValueError("Unverified secondary source for incomplete bar")
            body = _verified_response(other, details["second_sha256"],
                                      "Unverified secondary source for incomplete bar")
            url = details["second_url"]
            if (other.name == symbol + "_stockanalysis.html"
                    and url == f"https://stockanalysis.com/stocks/{symbol.lower()}/history/"):
                secondary, quote = "stockanalysis", _stockanalysis_bar(body, symbol, day)
            elif (other.name == symbol + "_sina.txt" and url ==
                  "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/var%20usdaily=/"
                  f"US_MinKService.getDailyK?symbol={symbol}"):
                secondary, quote = "sina", _sina_bar(body, day.isoformat())
            elif (other.name.startswith(symbol + "_") and other.name.endswith("_nasdaq_history.json")
                    and url.startswith(f"https://api.nasdaq.com/api/quote/{symbol}/historical?")):
                secondary, quote = "nasdaq", _nasdaq_bar(body, symbol, day)
            else:
                raise ValueError("Unverified secondary source for incomplete bar")
            # Tencent reports cents above $1 and mills below. Keep the finer quote
            # only when every price agrees at that precision and volume is exact.
            if any(not isfinite(x) or x <= 0 for x in quote) or not quote[-1].is_integer():
                raise ValueError("Invalid secondary OHLCV")
            for raw, published in zip(quote[:4], bar[2:6], strict=True):
                tick = Decimal("0.01" if raw >= 1 else "0.001")
                if raw != published and Decimal(str(raw)).quantize(tick, ROUND_HALF_UP) != Decimal(str(published)):
                    raise ValueError("Partial-bar sources disagree on OHLCV")
            if quote[4] != bar[6]:
                raise ValueError("Partial-bar sources disagree on OHLCV")
            old = [float(details["old_" + k]) for k in ("open", "high", "low", "close", "volume")]
            db.execute("INSERT INTO partial_checks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       [*bar, details["second_path"], details["second_sha256"], details["second_url"],
                        *old, *quote[:4], secondary])
    # A February feed incident repeated tiny identical volumes for three sessions.
    # Only relax the closing tolerance when the entire original three-day pattern
    # exists. For a one-lot placeholder require an official matching Nasdaq bar.
    if db.execute("""WITH repeated AS (
        SELECT symbol,volume,true AS frozen FROM eligible
        WHERE date_et BETWEEN '2026-02-23' AND '2026-02-25'
        GROUP BY symbol,volume HAVING count(DISTINCT date_et)=3 AND count(DISTINCT close)>1
    ), evidence AS (
        SELECT p.*, coalesce(r.frozen,false) AND p.date_et BETWEEN '2026-02-23' AND '2026-02-25'
            AND p.volume>=greatest(1000,p.old_volume*10) AS repeated_volume
        FROM partial_checks p LEFT JOIN repeated r ON r.symbol=p.symbol AND r.volume=p.old_volume
    )
    SELECT count(*) FROM evidence p LEFT JOIN eligible h USING(symbol,date_et)
        WHERE h.symbol IS NULL OR p.date_et<getvariable('cut_date') OR h.volume<=0
          OR NOT (p.volume>=greatest(5000,h.volume*1.5) OR p.repeated_volume OR
                  (p.secondary='nasdaq' AND h.volume=100 AND p.volume<50))
          OR p.raw_low>=p.raw_high OR abs(h.open-p.raw_open)>0.0051
          OR abs(h.close-p.raw_close)>if(p.repeated_volume,greatest(0.0051,p.raw_close*0.002),0.0051)
          OR h.low<p.raw_low-0.0051 OR h.high>p.raw_high+0.0051
          OR p.raw_low>least(p.raw_open,p.raw_close) OR p.raw_high<greatest(p.raw_open,p.raw_close)
          OR (p.old_open,p.old_high,p.old_low,p.old_close,p.old_volume)
             IS DISTINCT FROM (h.open,h.high,h.low,h.close,h.volume)""").fetchone()[0]:
        raise ValueError("Partial-bar correction is stale or ineligible")
    db.execute("""CREATE TEMP TABLE partial_bars AS
        SELECT p.symbol,p.date_et,p.raw_open AS open,p.raw_high AS high,p.raw_low AS low,
            p.raw_close AS close,p.volume,h.asset_type,'tencent_'||p.secondary AS source,
            'unadjusted' AS adjustment,false AS zero_volume
        FROM partial_checks p JOIN eligible h USING(symbol,date_et)""")
    output(db, "SELECT * FROM partial_checks ORDER BY symbol,date_et", folder / "partial_corrections.csv")
    output(db, """SELECT h.* FROM eligible h SEMI JOIN partial_bars USING(symbol,date_et)
                   ORDER BY h.symbol,h.date_et""", folder / "superseded_partial_bars.parquet")


def release(db, folder, holds=None, splits=None, fills=None, corrections=None, aliases=None, partials=None):
    """Reviewed, unresolved extensions are kept separately. Preserve the old snapshot."""
    db.execute("CREATE TEMP TABLE held(symbol VARCHAR PRIMARY KEY, through_day DATE, reason VARCHAR)")
    if holds is not None:
        db.execute(
            """INSERT INTO held SELECT symbol,through_day::DATE,reason
               FROM read_csv(?, all_varchar=true)""",
            [str(holds)],
        )
        if db.execute("""SELECT count(*) FROM held h LEFT JOIN selected s USING(symbol)
                WHERE s.symbol IS NULL OR through_day IS NULL OR through_day>=getvariable('cut_date')
                   OR coalesce(trim(reason),'')=''""").fetchone()[0]:
            raise ValueError("Invalid hold or attempt to remove a baseline row via extension holds")
    output(db, """SELECT h.*, x.reason FROM history h JOIN held x USING(symbol)
                WHERE h.date_et<=x.through_day ORDER BY h.symbol,h.date_et""",
           folder / "unverified.parquet")
    db.execute("""CREATE TEMP VIEW eligible AS
        SELECT h.* FROM history h LEFT JOIN held x USING(symbol)
        WHERE x.through_day IS NULL OR h.date_et>x.through_day""")
    zero_checks(db, folder, splits)
    gap_checks(db, folder, fills)
    revise_early_history(db, folder, corrections)
    revise_aliases(db, folder, aliases)
    revise_partials(db, folder, partials)
    dest = folder / "美股日线.parquet"
    output(db, """SELECT h.* FROM eligible h ANTI JOIN zero_issues z USING(symbol,date_et)
                  ANTI JOIN revised USING(symbol,date_et)
                  ANTI JOIN alias_bars USING(symbol,date_et)
                  ANTI JOIN partial_bars USING(symbol,date_et)
                  UNION ALL SELECT * FROM partial_bars
                  UNION ALL SELECT * FROM alias_bars
                  UNION ALL SELECT * FROM revised
                  UNION ALL SELECT * FROM gap_prices ORDER BY symbol,date_et""", dest)
    db.execute("SET VARIABLE exported=?", [str(dest)])
    db.execute("CREATE TEMP VIEW stocks AS FROM read_parquet(getvariable('exported'))")
    db.execute("""CREATE TEMP TABLE coverage AS
        WITH aggregates AS (
          SELECT symbol,min(source) AS source,min(date_et) AS first_day,max(date_et) AS last_day,
                 count(*) AS bars,countif(volume>0) AS traded_days,countif(volume=0) AS zero_volume,
                 min(idx) AS first_idx,max(idx) AS last_idx
          FROM stocks JOIN sessions USING(date_et) GROUP BY symbol
        )
        SELECT l.symbol,l.category,l.name,l.exchange_code,l.source_symbol,a.source,a.first_day,a.last_day,
            coalesce(a.bars,0) AS bars,a.traded_days,a.zero_volume,
            last_idx-first_idx+1-a.bars AS missing_inside,
            (SELECT count(*) FROM sessions)-last_idx AS missing_tail,
            CASE WHEN a.symbol IS NULL THEN 'missing'
              WHEN a.bars=(SELECT count(*) FROM sessions) THEN 'all_sessions'
              WHEN last_idx<(SELECT count(*) FROM sessions) THEN 'ends_early'
              WHEN last_idx-first_idx+1>a.bars THEN 'gaps' ELSE 'starts_later' END AS status
        FROM listed l LEFT JOIN aggregates a USING(symbol)""")
    output(db, "SELECT * FROM coverage ORDER BY symbol", folder / "stocks.csv")
    output(db, "SELECT date_et FROM sessions ORDER BY date_et", folder / "sessions.csv")
    output(db, """SELECT symbol,source,issuer,start_et,min(date_et) AS first_excluded,
            max(date_et) AS last_excluded,count(*) AS excluded_rows,
            countif(date_et>=getvariable('cut_date')) AS removed_from_baseline,evidence
            FROM read_parquet(getvariable('excluded')) GROUP BY ALL ORDER BY symbol""",
           folder / "identity_exclusions.csv")
    output(db, """SELECT year(date_et) AS year,count(*) AS bars,count(DISTINCT symbol) AS symbols,
               count(DISTINCT date_et) AS trading_days,countif(zero_volume) AS zero_volume
               FROM stocks GROUP BY 1 ORDER BY 1""", folder / "by_year.csv")
    return dest


def verify(db):
    """Read back every row from disk, independently checking sort order and coverage."""
    if db.sql("FROM base LIMIT 0").columns != db.sql("FROM stocks LIMIT 0").columns or (
        db.sql("FROM base LIMIT 0").types != db.sql("FROM stocks LIMIT 0").types
    ):
        raise ValueError("Stock schema changed")
    result = db.execute(f"""WITH ordered AS (
        SELECT *, lag(symbol) OVER () AS prev_symbol, lag(date_et) OVER () AS prev_day
        FROM stocks
    )
    SELECT count(*) AS rows, count(DISTINCT symbol) AS symbols, min(date_et) AS first_day,
        max(date_et) AS last_day, countif(date_et<getvariable('cut_date')) AS added,
        countif(symbol IS NULL OR date_et IS NULL OR source IS NULL OR asset_type IS NULL
            OR adjustment IS NULL OR NOT coalesce({RULE},false)
            OR zero_volume IS DISTINCT FROM (volume=0)) AS invalid_rows,
        countif(prev_symbol>symbol OR (prev_symbol=symbol AND prev_day>=date_et)) AS order_errors
    FROM ordered""")
    stats = dict(zip((col[0] for col in result.description), result.fetchone()))
    stats["out_of_session"] = db.execute("SELECT count(*) FROM stocks ANTI JOIN sessions USING(date_et)").fetchone()[0]
    stats["pre_listing"] = db.execute("""SELECT count(*) FROM stocks JOIN listing_dates USING(symbol)
        WHERE date_et<start_et""").fetchone()[0]
    stats["discrepancies"] = db.execute("""SELECT count(*) FROM stocks a FULL OUTER JOIN
        (SELECT b.* FROM current_base b ANTI JOIN zero_issues USING(symbol,date_et)
           ANTI JOIN alias_bars USING(symbol,date_et) ANTI JOIN partial_bars USING(symbol,date_et)
           LEFT JOIN listing_dates l USING(symbol)
           WHERE l.start_et IS NULL OR b.date_et>=l.start_et
         UNION ALL SELECT * FROM partial_bars
         UNION ALL SELECT * FROM alias_bars
         UNION ALL SELECT * FROM gap_prices) b USING(symbol,date_et)
        WHERE coalesce(a.date_et,b.date_et)>=getvariable('cut_date') AND
            (a.open,a.high,a.low,a.close,a.volume,a.source,a.asset_type,a.adjustment,a.zero_volume)
            IS DISTINCT FROM
            (b.open,b.high,b.low,b.close,b.volume,b.source,b.asset_type,b.adjustment,b.zero_volume)""").fetchone()[0]
    stats["baseline_rows"] = db.execute("SELECT count(*) FROM base").fetchone()[0]
    stats["gap_rows"] = db.execute("SELECT count(*) FROM gap_prices").fetchone()[0]
    stats["gap_symbols"] = db.execute("SELECT count(DISTINCT symbol) FROM gap_prices").fetchone()[0]
    stats["early_bars_replaced"] = db.execute("SELECT count(*) FROM revised").fetchone()[0]
    stats["alias_bars_replaced"] = db.execute("SELECT count(*) FROM alias_bars").fetchone()[0]
    stats["baseline_partial_replaced"] = db.execute("SELECT count(*) FROM partial_bars").fetchone()[0]
    stats["partial_symbols"] = db.execute("SELECT count(DISTINCT symbol) FROM partial_bars").fetchone()[0]
    stats["baseline_alias_replaced"] = db.execute("""SELECT count(*) FROM alias_bars
        WHERE date_et>=getvariable('cut_date')""").fetchone()[0]
    if db.execute("""SELECT count(*) FROM (SELECT * FROM revised UNION ALL SELECT * FROM alias_bars
                      UNION ALL SELECT * FROM partial_bars
                      EXCEPT SELECT * FROM stocks)""").fetchone()[0]:
        raise ValueError("A historical correction changed during export")
    stats["baseline_gaps_filled"] = db.execute("""SELECT count(*) FROM gap_prices
        WHERE date_et>=getvariable('cut_date')""").fetchone()[0]
    if db.execute("SELECT count(*) FROM (SELECT * FROM gap_prices EXCEPT SELECT * FROM stocks)").fetchone()[0]:
        raise ValueError("A supplementary daily bar changed during export")
    stats["changed_sources"] = db.execute("SELECT count(*) FROM changed").fetchone()[0]
    stats["baseline_vendor_replaced"] = db.execute("""SELECT count(*) FROM superseded
        WHERE date_et>=getvariable('cut_date')""").fetchone()[0]
    stats["baseline_identity_removed"] = db.execute("""SELECT count(*) FROM base JOIN listing_dates USING(symbol)
        WHERE date_et<start_et""").fetchone()[0]
    stats["baseline_zero_removed"] = db.execute("""SELECT count(*) FROM zero_issues
        WHERE date_et>=getvariable('cut_date')""").fetchone()[0]
    stats["baseline_removed"] = stats["baseline_identity_removed"] + stats["baseline_zero_removed"]
    stats["zero_anomalies"] = db.execute("SELECT count(*) FROM zero_issues").fetchone()[0]
    stats["zero_symbols"] = db.execute("SELECT count(DISTINCT symbol) FROM zero_issues").fetchone()[0]
    stats["zero_review_blocks"] = db.execute("SELECT count(*) FROM zero_review").fetchone()[0]
    if db.execute("""SELECT count(*) FROM zero_issues z LEFT JOIN eligible e USING(symbol,date_et)
        WHERE e.volume IS DISTINCT FROM 0""").fetchone()[0]:
        raise ValueError("Quarantine contains a traded bar")
    stats["sessions"] = db.execute("SELECT count(*) FROM sessions").fetchone()[0]
    stats["held"] = db.execute("""SELECT count(*) FROM history h JOIN held x USING(symbol)
        WHERE h.date_et<=x.through_day""").fetchone()[0]
    stats["missing_symbols"] = db.execute("SELECT count(*) FROM coverage WHERE bars=0").fetchone()[0]
    stats["extended_symbols"] = db.execute("""SELECT count(*) FROM coverage
        WHERE first_day<getvariable('cut_date')""").fetchone()[0]
    stats["complete_symbols"] = db.execute("SELECT count(*) FROM coverage WHERE status='all_sessions'").fetchone()[0]
    error_counts = ("invalid_rows", "order_errors", "out_of_session", "pre_listing", "discrepancies")
    if (
        any(stats[k] for k in error_counts)
        or stats["rows"] != (stats["baseline_rows"] + stats["added"] + stats["baseline_gaps_filled"]
                             - stats["baseline_removed"])
        or stats["rows"] != db.execute("SELECT sum(bars) FROM coverage").fetchone()[0]
        or stats["symbols"] + stats["missing_symbols"] != db.execute("SELECT count(*) FROM listed").fetchone()[0]
    ):
        raise ValueError(f"Output validation failed: {stats}")
    return stats


def build_snapshot(baseline, folder, *, download=False, holds=None, fills=None, corrections=None, aliases=None,
                   partials=None):
    folder.mkdir(exist_ok=True, parents=True)
    manifests = archives()
    paths = {n: validated_archive(n, spec, folder / "raw", download) for n, spec in manifests.items()}
    ayush = folder / "normalized" / "ayush_1d.parquet"
    tag = folder / "normalized" / "ayush.sha256"
    expected = [str(START), str(END), manifests["daily.zip"][2]]
    if not (tag.is_file() and ayush.is_file() and tag.read_text().split() == [*expected, sha256(ayush)]):
        convert(paths["daily.zip"], START, END, folder)
        tag.write_text(" ".join([*expected, sha256(ayush)]), encoding="ascii")
    with duckdb.connect(config={"threads": 2, "memory_limit": "4GB"}) as db:
        db.execute("SET temp_directory=?", [str(folder / "spill")])
        db.execute("SET VARIABLE start_date=?", [START])
        db.execute("SET VARIABLE cut_date=?", [CUT])
        db.execute("SET VARIABLE end_date=?", [END])
        db.execute("SET VARIABLE excluded=?", [str(folder / "pre_listing.parquet")])
        sessions(db)
        setup(db, baseline, DATA / "reports/listing.csv")
        prices = normalize(db, ayush, paths["backup.parquet"], folder)
        source_checks(db, prices, folder)
        candidate(db, folder)
        # Use the original bytes for validation.json even if the caller replaces a
        # manifest while the resulting historical snapshot is being verified.
        reviews = {key: _ReviewManifest(path) for key, path in (
            ("fills", fills), ("corrections", corrections), ("aliases", aliases), ("partials", partials)
        ) if path is not None}
        dest = release(db, folder, holds, paths["stock_split_events.parquet"], **reviews)
        summary = verify(db)
    summary["sha256"] = sha256(dest)
    summary["catalog_sha256"] = sha256(folder / "stocks.csv")
    summary["baseline_sha256"] = sha256(baseline)
    summary["source_sha256"] = {name: spec[2] for name, spec in manifests.items()}
    for key, label in (("fills", "gap"), ("corrections", "correction"), ("aliases", "alias"),
                       ("partials", "partial")):
        if key in reviews:
            summary["source_sha256"][label + "_manifest"] = reviews[key].digest()
    (folder / "validation.json").write_text(
        json.dumps(summary, indent=2, default=str, ensure_ascii=False), encoding="utf-8"
    )
    print(summary, flush=True)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=DATA / "美股日线.parquet")
    parser.add_argument("--download", action="store_true", help="Fetch missing pinned archives")
    parser.add_argument("--holds", type=Path, help="CSV columns: symbol,through_day,reason")
    parser.add_argument("--fills", type=Path, help="Reviewed local gap manifest with SHA-256 response hashes")
    parser.add_argument("--corrections", type=Path, help="Pinned two-source corrections for older historical bars")
    parser.add_argument("--aliases", type=Path, help="Reviewed predecessor quotes with issuer evidence")
    parser.add_argument("--partials", type=Path, help="Pinned two-source corrections for incomplete trading sessions")
    options = parser.parse_args()
    default_fills = WORK / "fills_input.csv"
    default_revisions = WORK / "corrections_input.csv"
    default_aliases = WORK / "aliases_input.csv"
    default_partials = WORK / "partial_input.csv"
    build_snapshot(options.baseline, WORK, download=options.download, holds=options.holds,
                   fills=options.fills or (default_fills if default_fills.is_file() else None),
                   corrections=options.corrections or (default_revisions if default_revisions.is_file() else None),
                   aliases=options.aliases or (default_aliases if default_aliases.is_file() else None),
                   partials=options.partials or (default_partials if default_partials.is_file() else None))
