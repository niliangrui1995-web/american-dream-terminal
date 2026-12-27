"""Fetch the confirmed Cboe index histories, or use --offline to rebuild from CSV.

Daily dates are the publisher's trade dates. An index has no trading volume.
NYSE session differences are diagnostics only; index calendars can differ.
"""

import argparse
import hashlib
import io
import time
from datetime import date
from pathlib import Path

import duckdb
import exchange_calendars as xc
import numpy as np
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

ROOT = Path(__file__).resolve().parent / "data"
RAW = ROOT / "raw" / "cboe"
TARGET = ROOT / "normalized" / "cboe_1d.parquet"
REPORT = ROOT / "reports"
PREFIX = "https://cdn-api.cboe.com/api/global/us_indices/daily_prices/"
OHLC = (
    "XSP VIX VIX1D VIX9D VIX3M VIX6M VIX1Y VXN RVX VXD VXAPL VXAZN VXIBM VXGS VXGOG "
    "VXSMH SPOTVOL COR1M COR3M COR6M COR9M COR1Y COR10D COR30D COR70D COR90D"
).split()
LEVELS = "SPX OEX RUI RUT DJX SIXB SIXC SIXE SIXI SIXM SIXR SIXRE SIXT SIXU SIXV SIXY".split()
START = "2021-12-25"
END = "2026-12-24"


def parse(raw, symbol, start, end):
    frame = pd.read_csv(io.BytesIO(raw), encoding="utf-8-sig", dtype=str)
    fields = ["OPEN", "HIGH", "LOW", "CLOSE"] if symbol in OHLC else [symbol]
    if list(frame.columns) != ["DATE", *fields]:
        raise ValueError(f"{symbol}: unexpected Cboe CSV")
    # Cboe serves a full CSV. Only the selected date window ever touches disk.
    dates = pd.to_datetime(frame["DATE"], format="%m/%d/%Y", errors="raise")
    if dates.isna().any():
        raise ValueError(f"{symbol}: missing date")
    frame = frame.loc[dates.between(start, end)].copy()
    window = frame.to_csv(index=False, lineterminator="\n").encode("utf-8")
    frame["date_et"] = pd.to_datetime(frame.pop("DATE"), format="%m/%d/%Y")
    if frame.date_et.isna().any() or frame.date_et.max() > pd.Timestamp.now(
        tz="America/New_York"
    ).tz_localize(None):
        raise ValueError(f"{symbol}: missing or future date")
    frame.insert(0, "symbol", symbol)
    frame[fields] = frame[fields].apply(pd.to_numeric, errors="coerce").astype(float)
    return frame.sort_values("date_et").rename(columns={symbol: "VALUE"}).rename(
        columns=str.lower
    ), window


def fetch(client, symbol, offline, start, end):
    path = RAW / f"{symbol}_History.csv"
    url = PREFIX + path.name
    if offline:
        raw = path.read_bytes()
    else:
        time.sleep(0.4)
        response = client.get(url, timeout=(10, 45))
        response.raise_for_status()
        raw = response.content
    frame, window = parse(raw, symbol, start, end)
    return frame, url, window


def validate(frame, ohlc):
    prices = frame[["open", "high", "low", "close"] if ohlc else ["value"]]
    reason = pd.Series("", index=frame.index)
    if ohlc:
        outside = (prices.low > prices[["open", "close"]].min(axis=1)) | (
            prices.high < prices[["open", "close"]].max(axis=1)
        )
        reason.loc[outside] = "invalid_ohlc_range"
    valid = np.isfinite(prices).all(axis=1)
    if not frame.empty and not frame.symbol.iat[0].startswith("COR"):
        valid &= (prices > 0).all(axis=1)
    reason.loc[~valid] = "invalid_level"
    reason.loc[frame.date_et.dt.day_of_week >= 5] = "weekend_check_source"
    reason.loc[frame.date_et.duplicated(keep=False)] = "duplicate_date"
    failed = reason.ne("")
    return frame.loc[~failed].copy(), frame.loc[failed].assign(reason=reason.loc[failed])


def csv_report(frame, name):
    target = REPORT / f"cboe_{name}.csv"
    draft = target.with_suffix(".tmp")
    frame.to_csv(draft, index=False, encoding="utf-8-sig", date_format="%Y-%m-%d")
    draft.replace(target)


def save_bars(bars):
    # Explicit types prevent empty volume from becoming an integer column.
    draft = TARGET.with_suffix(".tmp")
    with duckdb.connect() as con:
        con.register("daily", bars)
        con.execute(
            """
            COPY (SELECT symbol::VARCHAR AS symbol, date_et::DATE AS date_et,
                         open::DOUBLE AS open, high::DOUBLE AS high, low::DOUBLE AS low,
                         close::DOUBLE AS close, NULL::DOUBLE AS volume, 'cboe' AS source,
                         'index' AS asset_type, 'index_level' AS adjustment
                  FROM daily ORDER BY symbol,date_et)
            TO ? (FORMAT PARQUET, COMPRESSION ZSTD)
        """,
            [str(draft)],
        )
        counts = con.execute(
            """
            SELECT count(*), count(DISTINCT (symbol,date_et)), count(DISTINCT symbol),
                   count(volume), count(*) FILTER (WHERE low>least(open,close) OR high<greatest(open,close))
            FROM read_parquet(?)
        """,
            [str(draft)],
        ).fetchone()
        if counts != (len(bars), len(bars), bars.symbol.nunique(), 0, 0):
            raise ValueError(f"Parquet verification failed: {counts}")
    draft.replace(TARGET)


def main(offline=False, start=START, end=END):
    for directory in (RAW, REPORT, TARGET.parent):
        directory.mkdir(parents=True, exist_ok=True)
    start, end = pd.Timestamp(date.fromisoformat(start)), pd.Timestamp(date.fromisoformat(end))
    if start > end or end > pd.Timestamp.now(tz="America/New_York").tz_localize(None):
        raise ValueError("Check start and end dates")
    sessions = xc.get_calendar(
        "XNYS", start=start - pd.Timedelta(days=10), end=end + pd.Timedelta(days=10)
    ).sessions.tz_localize(None)
    sessions = sessions[(sessions >= start) & (sessions <= end)]
    if sessions.empty:
        raise ValueError("No exchange session in the requested period")
    bars, levels, problems, coverage, comparisons = [], [], [], [], []
    with requests.Session() as client:
        retries = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
        client.mount("https://", HTTPAdapter(max_retries=retries))
        for symbol in OHLC + LEVELS:
            frame, url, window = fetch(client, symbol, offline, start, end)
            is_ohlc = symbol in OHLC
            clean, invalid = validate(frame, is_ohlc)
            if len(invalid) > max(3, 0.05 * len(frame)):
                raise ValueError(f"{symbol}: abnormal number of invalid rows")
            if not offline:
                path = RAW / f"{symbol}_History.csv"
                draft = path.with_suffix(".tmp")
                draft.write_bytes(window)
                draft.replace(path)
            problems.append(invalid)
            (bars if is_ohlc else levels).append(clean)
            dates = pd.DatetimeIndex(clean.date_et)
            missing, extra = sessions.difference(dates), dates.difference(sessions)
            for flag, days in [("xnys_only", missing), ("cboe_only", extra)]:
                comparisons.extend((symbol, day, flag) for day in days)
            flat = clean.high.eq(clean.low) if is_ohlc else None
            coverage.append(
                dict(
                    symbol=symbol,
                    file_type="ohlc" if is_ohlc else "single_value",
                    first=dates.min(),
                    last=dates.max(),
                    raw_rows=len(frame),
                    kept=len(clean),
                    excluded=len(invalid),
                    flat_ohlc=int(flat.sum()) if is_ohlc else None,
                    first_nonflat=clean.loc[~flat, "date_et"].min() if is_ohlc else None,
                    requested_start=start,
                    requested_end=end,
                    xnys_only=len(missing),
                    cboe_only=len(extra),
                    url=url,
                    sha256=hashlib.sha256(window).hexdigest(),
                )
            )
    daily = pd.concat(bars, ignore_index=True)
    values = pd.concat(levels, ignore_index=True)
    rejected = pd.concat(problems, ignore_index=True)
    save_bars(daily)
    csv_report(values[["symbol", "date_et", "value"]].assign(source="cboe"), "levels")
    csv_report(rejected, "excluded")
    csv_report(pd.DataFrame(coverage), "coverage")
    csv_report(pd.DataFrame(comparisons, columns=["symbol", "date_et", "flag"]), "vs_xnys")
    print(
        f"Cboe {daily.symbol.nunique()} OHLC indices: {len(daily):,} bars. "
        f"{values.symbol.nunique()} single-value indices: {len(values):,} levels. "
        f"Quarantined {len(rejected)} rows."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Read already downloaded CSV files")
    parser.add_argument("--start", default=START, help="First date inclusive (YYYY-MM-DD)")
    parser.add_argument("--end", default=END, help="Last date inclusive (YYYY-MM-DD)")
    main(**vars(parser.parse_args()))
