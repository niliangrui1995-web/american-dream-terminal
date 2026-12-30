"""Rebuild an isolated ten-year index snapshot. Run with --offline to reuse cached inputs.

Only complete source rows enter the live bar file. Equal OHLC supplied by a vendor
is tagged *_eod for close-only display. A close reference never becomes a candle.
All outputs live under data/ten_year/indices. No replacement of the installed data.
"""

import argparse
import csv
import hashlib
import io
import json
import math
import sqlite3
import time
import zipfile
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import median

import duckdb
import exchange_calendars as xc
import pandas as pd
import requests

import cboe
from daily_store import index_evidence
from extra_indices import FRED
from universe import INDEX

DATA = Path(__file__).resolve().parent / "data"
OUT = DATA / "ten_year" / "indices"
START, END = "2016-12-25", "2026-12-24"
FIELDS = ["open", "high", "low", "close"]
REFS = {
    **FRED, "DJI": "DJIA", "SPX": "SP500", "IXIC": "NASDAQCOM",
    **{s: s + "CLS" for s in "VIX RVX VXAPL VXD VXGOG VXGS VXIBM VXN".split()},
}
SYMBOLS = sorted(set(cboe.OHLC) | set(FRED) | {s for s, _ in INDEX.values()})
# The publication date, not the beginning of the back-calculated series.
BULLETIN = "https://cdn.cboe.com/resources/"
LAUNCH = {
    "VIX1Y": ("2018-03-14", "index_values/2018/New-Index-Value-as-of-3-14-18.pdf"),
    "COR3M": ("2021-05-24", "index_values/2020/05172020-CSMI_Index_Values.pdf"),
    **{s: ("2022-03-18", "index_values/2022/03082022_CSMI_Index_Vendor_Notice_ImpliedCorr_Update.pdf")
       for s in "COR1M COR6M COR9M COR1Y COR10D COR30D COR70D COR90D".split()},
    "VIX1D": ("2023-04-24", "indices/governance/Volatility_Index_Methodology_Cboe_1-Day_Volatility_Index.pdf"),
    "SPOTVOL": ("2024-03-14", "indices/governance/Cboe_SnP_500_Spot_Volatility_Index_Methodology.pdf"),
    "VXSMH": ("2025-11-03", "indices/governance/Volatility_Index_Methodology_Selected_Broad_Based_Index_Equity_and_ETF_Volatility_Indices.pdf"),
}
YAHOO = {
    "GSPC": "SPX", "DJT": "DJTA", "DJU": "DJUA",
    **{s: s for s in ("DJI IXIC NBI NDX SOX RUA RUI RUT MID SP600 VIX6M VIX1Y VXD VXAPL "
                      "VXIBM VXGS VXGOG VXAZN VXSMH XSP VIX1D").split()},
}
NAVER = {"INX": "SPX", "DJT": "DJTA", **{s: s for s in "DJI IXIC NDX SOX VIX".split()}}
TENCENT = {"INX": "SPX", **{s: s for s in "DJI IXIC NBI NDX".split()}}
ARCHIVE = "https://api.kaggle.com/v1/datasets/download/benjaminpo/finance-dataset-indices"
RUSSELL = {
    "RUA": ("2018-12-03", "2024-03-01"),
    "RUI": ("2020-01-02", "2022-03-04"),
    "RUT": ("2017-01-03", "2024-03-01"),
}


def report(name, cols, rows):
    path = OUT / (name + ".csv")
    draft = path.with_suffix(".draft")
    with draft.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(cols.split())
        writer.writerows(rows)
    draft.replace(path)


class Cache:
    def __init__(self, offline):
        self.offline = offline
        self.inputs = OUT / "inputs"
        self.inputs.mkdir(exist_ok=True, parents=True)
        self.manifest = []

    def load(self, filename, url):
        path = self.inputs / filename
        if not path.exists() and not self.offline:
            time.sleep(3.1 if "yahoo.com" in url else 0.5)
            headers = {"User-Agent": "United States Personal Research/1.0 (daily index tracking)"}
            response = requests.get(url, headers=headers, timeout=(10, 150))
            response.raise_for_status()
            raw = response.content
            if not raw or raw.lstrip().startswith(b"<"):
                raise ValueError(f"{filename}: unexpected response")
            if filename.endswith(".json"):
                json.loads(raw)
            draft = path.with_suffix(".draft")
            draft.write_bytes(raw)
            draft.replace(path)
        raw = path.read_bytes()
        self.manifest.append((filename, url, len(raw), hashlib.sha256(raw).hexdigest()))
        return raw


def matches(x, y):
    # FRED and most publishers supply two decimals. Allow one unit of that precision.
    return abs(round(x, 2) - round(y, 2)) <= 0.010001


def reject_reason(symbol, bar):
    o, h, l, c = bar
    if not all(math.isfinite(x) for x in bar):
        return "missing_ohlc"
    if not symbol.startswith("COR") and min(bar) <= 0:
        return "nonpositive_level"
    if l > min(o, c) or h < max(o, c):
        return "invalid_ohlc_range"
    return ""


def yahoo_rows(raw, code):
    result, = json.loads(raw)["chart"]["result"]
    meta = result["meta"]
    expected = ("^" + code, "INDEX", "America/New_York", "1d")
    if tuple(meta[k] for k in ("symbol", "instrumentType", "exchangeTimezoneName", "dataGranularity")) != expected:
        raise ValueError(f"{code}: Yahoo index identity, zone or interval mismatch")
    quote, = result["indicators"]["quote"]
    days = pd.to_datetime(result["timestamp"], unit="s", utc=True).tz_convert("America/New_York")
    return zip(days.strftime("%Y-%m-%d"), *(quote[k] for k in FIELDS), strict=True)


def qq_rows(raw, code):
    data = json.loads(raw)["data"]["us" + code]
    if data["qt"]["us" + code][2] != "." + code:
        raise ValueError(f"{code}: Tencent index identity mismatch")
    for day, o, c, h, l, *_ in data["day"]:
        yield day, o, h, l, c


def cnyes_rows(raw):
    data = json.loads(raw)["data"]
    for stamp, o, h, l, c in zip(*(data[k] for k in "tohlc"), strict=True):
        # This feed encodes trading-date labels as UTC midnight.
        yield datetime.fromtimestamp(stamp, timezone.utc).date().isoformat(), o, h, l, c


def prices(symbol, source, rows, sessions, issues):
    result = {}
    for day, *values in rows:
        if not START <= day <= END:
            continue
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError(f"{symbol}: invalid trade date {day}")
        bar = tuple(float(x) if x not in (None, "") else math.nan for x in values)
        reason = reject_reason(symbol, bar)
        if day not in sessions and not (source == "cboe" and symbol == "VIX" and date.fromisoformat(day).weekday() < 5):
            reason = "outside_market_session"
        if reason:
            issues.append((symbol, day, source, reason, *bar))
        elif day in result and (source not in ("tencent", "cnyes") or result[day] != bar):
            raise ValueError(f"{symbol} {source}: duplicate or conflicting date {day}")
        else:
            result[day] = bar
    return result


def references(cache):
    refs = defaultdict(dict)
    for symbol, series in REFS.items():
        raw = cache.load(f"fred_{series}.csv", "https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + series)
        records = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
        if records.fieldnames != ["observation_date", series]:
            raise ValueError(f"{symbol}: wrong FRED reference")
        levels = {}
        for row in records:
            day = row["observation_date"]
            if START <= day <= END and row[series] not in ("", "."):
                value = float(row[series])
                if day in levels or not math.isfinite(value) or value <= 0:
                    raise ValueError(f"{series}: invalid reference {day}")
                levels[day] = value
        refs[symbol]["fred_" + series] = levels
    for symbol in ("SPX", "RUI", "RUT"):
        filename = symbol + "_History.csv"
        frame, _ = cboe.parse(cache.load(filename, cboe.PREFIX + filename), symbol, pd.Timestamp(START), pd.Timestamp(END))
        valid, _ = cboe.validate(frame, False)
        refs[symbol]["cboe_" + symbol] = dict(zip(valid.date_et.dt.strftime("%Y-%m-%d"), valid.value))
    return refs


def ftse_levels(cache, symbol, sessions, yahoo):
    """Independent price-return consistency check. Never supply these as candles."""
    code = {"RUI": "1000", "RUT": "2000", "RUA": "3000"}[symbol]
    levels = {}
    for part in ("hist", "ytd"):
        url = f"https://research.ftserussell.com/products/russell-index-values/home/getfile?id=values{part}_US{code}.csv"
        raw = cache.load(f"ftse_{symbol}_{part}.csv", url)
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
            if row["Index_Name"].rstrip("®") != "Russell " + code:
                raise ValueError(f"{symbol}: wrong LSEG name")
            day = datetime.strptime(row["Date"], "%m/%d/%Y").date().isoformat()
            if day not in sessions:
                continue
            value = float(row["Value_Without_Dividends__USD_"])
            if not math.isfinite(value) or value <= 0 or levels.setdefault(day, value) != value:
                raise ValueError(f"{symbol}: inconsistent LSEG value on {day}")
    # Different base values. Use a robust relative scale for diagnostics, never
    # use the rebased value as an open, high, low or close.
    scale = median(q[-1] / levels[d] for d, q in yahoo.items() if d in levels)
    if len(levels) < .99 * len(sessions):
        raise ValueError(f"{symbol}: incomplete LSEG check")
    return levels, scale


def feeds(cache, sessions, issues):
    # Ordered source preference. All vendor fallbacks must be whole quotes.
    sources = defaultdict(dict)

    def add(symbol, name, rows):
        sources[symbol][name] = prices(symbol, name, rows, sessions, issues)

    for symbol in cboe.OHLC:
        filename = symbol + "_History.csv"
        frame, _ = cboe.parse(cache.load(filename, cboe.PREFIX + filename), symbol, pd.Timestamp(START), pd.Timestamp(END))
        add(symbol, "cboe", zip(frame.date_et.dt.strftime("%Y-%m-%d"), *(frame[k] for k in FIELDS), strict=True))
    for code, symbol in NAVER.items():
        url = f"https://api.stock.naver.com/chart/foreign/index/.{code}/day?startDateTime=201612270000&endDateTime=202612242359"
        raw = cache.load(f"naver_{code}.json", url)
        add(symbol, "naver", ((datetime.strptime(str(q["localDate"]), "%Y%m%d").date().isoformat(),
                               *(q[k + "Price"] for k in FIELDS)) for q in json.loads(raw)))
    for code, symbol in TENCENT.items():
        rows = []
        for year in range(2018, 2027, 2):
            url = f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param=us{code},day,,{year}-12-24,600,qfq"
            rows.extend(qq_rows(cache.load(f"qq_{code}_{year}.json", url), code))
        add(symbol, "tencent", rows)
    for code, symbol in YAHOO.items():
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/%5E{code}?interval=1d&period1=1482624000&period2=1798156800"
        add(symbol, "yahoo", yahoo_rows(cache.load(f"yahoo_{code}.json", url), code))
    with zipfile.ZipFile(io.BytesIO(cache.load("indices.zip", ARCHIVE))) as archive:
        for code, (symbol, _) in INDEX.items():
            records = csv.DictReader(io.StringIO(archive.read(f"indices/1d/{code}.csv").decode("utf-8-sig")))
            add(symbol, "benjaminpo", ((row["Datetime"][:10], *(row[k.title()] for k in FIELDS)) for row in records))
    for symbol, (first, last) in RUSSELL.items():
        url = f"https://www.tallacoptions.com/api/eod/quotes/{symbol}/{first}/{last}"
        records = json.loads(cache.load(f"tallac_{symbol}_{first}_{last}.json", url))
        add(symbol, "tallac", ((row["Date"][:10], *(row[k.title()] for k in FIELDS)) for row in records))
    for code, symbol in {"RUT": "RUT", "RUI": "RUI", "DJT": "DJTA", "DJU": "DJUA", "IXIC": "IXIC"}.items():
        rows = []
        for suffix, first in (("", 1798156800), ("_old", 1640390400)):
            begin = 1482796800 if code == "DJU" and not suffix else 1482624000
            url = f"https://ws.api.cnyes.com/ws/api/v1/charting/history?resolution=D&symbol=GI:{code}&from={first}&to={begin}"
            rows.extend(cnyes_rows(cache.load(f"cnyes_{code}{suffix}.json", url)))
        add(symbol, "cnyes", rows)
    return sources


def check_feeds(symbol, vendors, refs):
    # Validate mappings even when the payload contains only dates and prices.
    # The archive and Yahoo share data. Agreement there is a consistency check.
    primary = next(iter(refs.values()), None)
    checks = []
    for name, bars in vendors.items():
        reference = primary
        if symbol in cboe.OHLC and name != "cboe":
            reference = {d: q[-1] for d, q in vendors["cboe"].items()}
        if reference is None and "benjaminpo" in vendors:
            reference = {d: q[-1] for d, q in vendors["benjaminpo" if name == "yahoo" else "yahoo"].items()}
        if reference is None:
            continue
        overlap = bars.keys() & reference.keys()
        exact = sum(matches(bars[d][-1], reference[d]) for d in overlap)
        near = sum(abs(bars[d][-1] - reference[d]) <= max(0.02, abs(reference[d]) * .005) for d in overlap)
        checks.append((symbol, name, len(bars), len(overlap), exact, near))
        if len(overlap) < 100 or near < .95 * len(overlap):
            raise ValueError(f"{symbol}/{name}: insufficient identity agreement ({near}/{len(overlap)})")
    return checks


def agree(left, right):
    return all(matches(a, b) for a, b in zip(left, right, strict=True))


def select_quote(symbol, options, reference, deviations=None, previous=None):
    # Prefer publisher quotes, then other providers with complete intraday ranges.
    if "cboe" in options:
        chosen = "cboe"
    else:
        eligible = [name for name, q in options.items() if reference is None or matches(q[-1], reference)]
        if not eligible and symbol == "IXIC" and "naver" in options and "tencent" in options:
            if matches(options["naver"][-1], options["tencent"][-1]):
                eligible = ["naver"]
        if deviations and reference is None:
            # Prefer the original whole quote if it fits the FTSE return series
            # within 0.1 bp. Never admit an unverified discrepancy over 5 bp.
            close = [key for key in eligible if abs(deviations[key]) <= .1]
            eligible = close or [key for key in eligible if abs(deviations[key]) <= 5]
            if eligible and not close:
                eligible.sort(key=lambda key: abs(deviations[key]))
        if not eligible and deviations and "yahoo" in options and "tallac" in options:
            if abs(deviations["yahoo"]) <= .1 and matches(options["yahoo"][-1], options["tallac"][-1]):
                eligible = ["yahoo"]
        if not eligible:
            return None
        if symbol == "IXIC" and len(eligible) > 1 and "cnyes" in eligible:
            eligible.remove("cnyes")
        peers = [options[k] for k in eligible if k in ("naver", "tencent", "yahoo")]

        def preference(key):
            q = options[key]
            if symbol not in ("SPX", "DJI", "IXIC", "NDX", "NBI") or len(peers) < 2:
                return q[1] == q[2], False, 0
            # A previous close included as a spurious high/low can erase a gap.
            # In a tie prefer a full quote that avoids this and has corroboration.
            stale = previous is not None and any(matches(previous, level) for level in q[:3])
            return q[1] == q[2], stale, -sum(agree(q, other) for other in peers)

        chosen = min(eligible, key=preference)
    bar = options[chosen]
    source = chosen + ("_eod" if bar[1] == bar[2] else "")
    review = (reference is not None and not matches(bar[-1], reference)) or bool(
        deviations and abs(deviations[chosen]) > .1)
    return (*bar, source, review)


def read_updates():
    path = DATA / "updates" / "daily.sqlite3"
    if not path.exists():
        return {}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return index_evidence(db, START, END)


def save_parquet(filename, records):
    frame = pd.DataFrame(records, columns=["symbol", "date_et", *FIELDS, "source", "review_close"])
    path = OUT / filename
    draft = path.with_suffix(".draft")
    with duckdb.connect() as db:
        db.register("quotes", frame)
        db.execute("""
            COPY (SELECT symbol::VARCHAR AS symbol, date_et::DATE AS date_et,
                         open::DOUBLE AS open, high::DOUBLE AS high, low::DOUBLE AS low,
                         close::DOUBLE AS close, NULL::DOUBLE AS volume, source::VARCHAR AS source,
                         'index' AS asset_type, 'index_level' AS adjustment, review_close::BOOLEAN AS review_close
                  FROM quotes ORDER BY symbol, date_et)
            TO ? (FORMAT PARQUET, COMPRESSION ZSTD)
        """, [str(draft)])
        counts = db.execute("""
            SELECT count(*), count(DISTINCT (symbol,date_et)), count(volume), count(*) FILTER (
                WHERE open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL
                   OR symbol IS NULL OR source IS NULL OR date_et IS NULL OR review_close IS NULL
                   OR NOT isfinite(open) OR NOT isfinite(high) OR NOT isfinite(low) OR NOT isfinite(close)
                   OR low > least(open,close) OR high < greatest(open,close)
                   OR (low <= 0 AND NOT starts_with(symbol,'COR'))
                   OR date_et NOT BETWEEN ?::DATE AND ?::DATE
                   OR isodow(date_et) > 5 OR (high=low) != ends_with(source,'_eod'))
            FROM read_parquet(?)
        """, [START, END, str(draft)]).fetchone()
        if counts != (len(records), len(records), 0, 0):
            raise ValueError(f"{filename}: verification failed {counts}")
        installed = DATA / "指数日线.parquet"
        if installed.exists():
            def schema(file):
                return [(r[0], r[1]) for r in db.execute("DESCRIBE SELECT * FROM read_parquet(?)", [str(file)]).fetchall()]
            if schema(draft) != schema(installed):
                raise ValueError("Index schema does not match installed snapshot")
    draft.replace(path)


def compare_installed(records, updates):
    path = DATA / "指数日线.parquet"
    if not path.exists():
        return
    with duckdb.connect() as db:
        old = db.execute("SELECT symbol,date_et::VARCHAR,open,high,low,close,source FROM read_parquet(?) "
                         "ORDER BY symbol,date_et", [str(path)]).fetchall()
    new = {(s, day): (o, h, l, c, source) for s, day, o, h, l, c, source, _ in records}
    previous = {(s, day): quote for s, day, *quote in old}
    identity = []
    overlap = defaultdict(list)
    for key in previous.keys() & new.keys():
        overlap[key[0]].append(matches(previous[key][3], new[key][3]))
    for symbol, results in sorted(overlap.items()):
        identity.append((symbol, len(results), sum(results)))
        if len(results) >= 100 and sum(results) / len(results) < .95:
            raise ValueError(f"{symbol}: unexpected divergence from the installed index")
    report("index_identity", "symbol existing_overlap matching_existing_close", identity)
    changes = []
    for key in sorted(previous.keys() | new.keys()):
        s, day = key
        before, after = previous.get(key), new.get(key)
        if before is None:
            if day < "2021-12-25":
                continue
            action = "filled_gap"
        elif after is None:
            if day < LAUNCH.get(s, (START,))[0]:
                action = "prelaunch"
            else:
                action = "sqlite" if key in updates else "quarantine"
        elif not all(matches(x, y) for x, y in zip(before[:4], after[:4])):
            action = "changed_quote"
        else:
            continue
        changes.append((s, day, action, *(before or ("",) * 5), *(after or ("",) * 5)))
    report("index_changes", "symbol date_et action old_open old_high old_low old_close old_source "
           "new_open new_high new_low new_close new_source", changes)


def inspect_prices(selected, symbol, vendors, details, outliers):
    """Count close and full-candle overlap separately. Sources may share data."""
    previous = None
    for day, q in selected.items():
        o, h, l, c, source, _ = q
        if previous is not None and q[:4] == previous[:4]:
            outliers.append((symbol, day, "repeated_ohlc", source, *q[:4]))
        if not symbol.startswith("COR") and h > l * 5:
            outliers.append((symbol, day, "range_over_5x", source, *q[:4]))
        previous = q
    for name, bars in vendors.items():
        overlap = [day for day, q in selected.items()
                   if day in bars and q[4].removesuffix("_eod") != name]
        verified = [day for day in overlap if matches(bars[day][-1], selected[day][3])]
        complete = sum(agree(bars[d], selected[d][:4]) for d in verified)
        details.append((symbol, name, len(bars), len(overlap), len(verified), complete))
        for day in verified:
            q, other = selected[day], bars[day]
            # Flag material intraday differences between sources with the same close.
            if name in ("cnyes", "tallac") or other[1] == other[2]:
                continue
            gap = max(abs(x - y) for x, y in zip(q[:3], other[:3]))
            if gap > max(.02, abs(q[3]) * .001):
                outliers.append((symbol, day, f"ohl_diff_vs_{name}", q[4], *q[:4]))


def build(offline=False):
    cache = Cache(offline)
    sessions = set(xc.get_calendar("XNYS", start=START, end=END).sessions.strftime("%Y-%m-%d"))
    updates = read_updates()
    rejects, live, backtest, gaps, eod, holidays = [], [], [], [], [], []
    checks, disagreements, coverage, audit, sources, russell = [], [], [], [], [], []
    detail, unusual = [], []
    references_by_symbol = references(cache)
    all_feeds = feeds(cache, sessions, rejects)
    if set(all_feeds) != set(SYMBOLS):
        raise ValueError("Index universe changed")
    for symbol in SYMBOLS:
        vendors, refs = all_feeds[symbol], references_by_symbol[symbol]
        checks.extend(check_feeds(symbol, vendors, refs))
        levels_ftse, scale = (ftse_levels(cache, symbol, sessions, vendors["yahoo"])
                              if symbol in RUSSELL else ({}, 1.0))
        launch, notice = LAUNCH.get(symbol, (START, ""))
        active = {day for day in sessions if day >= launch}
        dates = sessions.union(*(v.keys() for v in vendors.values()))
        selected, back, verified = {}, [], 0
        previous = None
        for day in sorted(dates):
            options = {name: v[day] for name, v in vendors.items() if day in v}
            levels = {key: series[day] for key, series in refs.items() if day in series}
            reference = next(iter(levels.values()), None)
            deviations = {}
            if day in levels_ftse:
                deviations = {key: (q[-1] / levels_ftse[day] / scale - 1) * 10000 for key, q in options.items()}
            quote = select_quote(symbol, options, reference, deviations, previous)
            previous = quote[3] if quote else None
            if deviations and quote:
                russell.append((symbol, day, quote[4], quote[3], levels_ftse[day], scale,
                                deviations[quote[4].removesuffix("_eod")], quote[-1], json.dumps(deviations)))
            if day < launch:
                if quote:
                    backtest.append((symbol, day, *quote))
                    back.append(day)
                continue
            if (symbol, day) in updates:
                continue
            for name, ref in levels.items():
                if quote is None or not matches(quote[3], ref):
                    disagreements.append((symbol, day, name, ref, quote[4] if quote else "",
                                          quote[3] if quote else "", "quarantine" if not quote else
                                          "review" if quote[-1] else "secondary_reference",
                                          json.dumps({key: q[-1] for key, q in options.items()})))
            if quote is None:
                if day in active:
                    gaps.append((symbol, day, "close_conflict" if options else "no_complete_ohlc", reference))
                continue
            selected[day] = quote
            live.append((symbol, day, *quote))
            verified += int(reference is not None and matches(quote[3], reference))
            if quote[4].endswith("_eod"):
                eod.append((symbol, day, quote[3], quote[4]))
            if day not in sessions:
                holidays.append((symbol, day, *quote))
        inspect_prices(selected, symbol, vendors, detail, unusual)
        snapshots = {d for s, d in updates if s == symbol and d in active}
        if snapshots and selected and min(snapshots) <= max(selected):
            raise ValueError(f"{symbol} 的增量位于基础库内部，请先核对增量边界")
        required = [[day, *updates[symbol, day]] for day in sorted(snapshots)]
        missing = active - selected.keys() - snapshots
        eod_count = sum(q[4].endswith("_eod") for q in selected.values())
        names = sorted({q[4] for q in selected.values()})
        coverage.append((symbol, "+".join(names), min(selected), max(selected), len(selected), len(active),
                         len(missing), eod_count))
        audit.append((*coverage[-1], len(selected.keys() - sessions), len(snapshots), verified,
                      sum(q[-1] for q in selected.values()), len(back), min(back, default=""), max(back, default=""),
                      launch if notice else "", BULLETIN + notice if notice else "",
                      json.dumps(required, separators=(",", ":"))))
        for source in names:
            used = [d for d, q in selected.items() if q[4] == source]
            sources.append((symbol, source, min(used), max(used), len(used)))
    if any((s, d) in updates for s, d, *_ in live):
        raise ValueError("Snapshot would duplicate SQLite bars")
    if {r[0] for r in live} != set(SYMBOLS):
        raise ValueError("Empty live index")
    compare_installed(live, updates)
    save_parquet("index_prelaunch.parquet", backtest)
    save_parquet("指数日线.parquet", live)
    head = "symbol source first_day last_day bars market_sessions missing_sessions flat_bars"
    report("indices", head, coverage)
    report("index_audit", head + " non_xnys sqlite_rows matching_reference review_close prelaunch_rows "
           "prelaunch_first prelaunch_last launch_in_window launch_evidence sqlite_evidence", audit)
    report("index_sources", "symbol source first_day last_day bars", sources)
    report("index_crosscheck", "symbol source rows overlaps matching_close matching_within_0.5pct", checks)
    report("index_disagreements", "symbol date_et reference expected source selected action provider_closes", disagreements)
    report("index_exclusions", "symbol date_et source reason open high low close", sorted(rejects))
    report("index_gaps", "symbol date_et reason reference_close", gaps)
    report("index_reference_only", "symbol date_et close source",
           ((s, day, value, "fred_" + REFS[s]) for s, day, _, value in gaps
            if value is not None and s in REFS and day in references_by_symbol[s]["fred_" + REFS[s]]))
    report("index_flat", "symbol date_et close source", eod)
    report("index_non_xnys", "symbol date_et open high low close source review_close", holidays)
    report("index_manifest", "filename url bytes sha256", cache.manifest)
    report("index_ohlc_audit", "symbol alternate_source valid_rows compared matching_close matching_ohlc", detail)
    report("index_outliers", "symbol date_et reason source open high low close", sorted(unusual))
    report("index_russell", "symbol date_et source close ftse_unscaled median_ratio deviation_bps "
           "review_close candidates_bps", russell)
    summary = dict(start=START, end=END, symbols=len(SYMBOLS), sessions=len(sessions), live=len(live),
                   prelaunch=len(backtest), missing=len(gaps), non_xnys=len(holidays), eod=len(eod),
                   review=sum(q[-1] for q in live), match_reference=sum(r[10] for r in audit),
                   sqlite_rows=sum(r[9] for r in audit), expected_active=sum(r[5] for r in coverage))
    if summary["live"] + len(gaps) + summary["sqlite_rows"] - len(holidays) != summary["expected_active"]:
        raise ValueError("Index coverage reconciliation failed")
    # Bind the candles and their coverage documents to one completed build.
    files = ["指数日线.parquet", "indices.csv", "index_audit.csv", "index_gaps.csv", "index_non_xnys.csv"]
    summary["sha256"] = {name: hashlib.sha256((OUT / name).read_bytes()).hexdigest() for name in files}
    draft = OUT / "summary.draft"
    draft.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    draft.replace(OUT / "summary.json")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Require all inputs in the local cache")
    print(json.dumps(build(parser.parse_args().offline), indent=2))
