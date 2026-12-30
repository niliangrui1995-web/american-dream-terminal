"""Read one instrument locally. Use --index for indices and --csv for UTF-8 output."""

from pathlib import Path
from datetime import date
from types import SimpleNamespace
import argparse
import sys
import csv
import duckdb
import daily_store as store
from market_paths import require_ready, updates_db
import security_master as identities

IDENTITY_FIELDS = ["security_id", "identity_issue"]


def _bar_version(dbfile):
    if not dbfile.is_file():
        return 0
    with store.connect(dbfile) as updates:
        return updates.execute("SELECT coalesce(max(seq),0) FROM bars").fetchone()[0]


def source_bars(
    symbol, start="0001-01-01", end=None, index=False, *, dbfile=None, data_dir=store.ROOT / "data",
    precise=False, _directory=None, _version=None
):
    end = end or date.max
    require_ready(data_dir)
    dbfile = updates_db(data_dir, dbfile)
    symbol = symbol.strip().upper()
    book, masked = {}, ()
    version = _bar_version(dbfile) if _version is None else _version
    if not index:
        directory_day, book = identities.directory(dbfile) if _directory is None else _directory
        start = max(str(start), identities.effective_start("s:" + symbol, book))
        masked = store.replacement_keys(dbfile, version, book, base=data_dir / "美股日线.parquet")
    if index:
        symbol = {"GSPC": "SPX", "COMP": "IXIC", "DJIA": "DJI"}.get(
            symbol.lstrip("^"), symbol.lstrip("^")
        )
    path = data_dir / ("指数日线.parquet" if index else "美股日线.parquet")
    with duckdb.connect() as db:
        store.base_view(db, path, masked)
        cur = db.execute(
            """select * from daily_base where symbol=? and date_et between ?::date and ?::date
                          order by date_et""",
            [symbol, start, end],
        )
        columns, rows = [col[0] for col in cur.description], cur.fetchall()
        key = ("i:" if index else "s:") + symbol
        if precise and key in book and rows and "source" in columns:
            import market_cap
            baseline = str(db.execute("SELECT max(date_et) FROM raw_base").fetchone()[0])
            d, c, v, src = (columns.index(k) for k in ("date_et", "close", "volume", "source"))
            issue = book[key]
            item = dict(securityId=issue.sid, identityIssue=issue.status, name=issue.name, issueStart=issue.start,
                        first=str(rows[0][d]), last=str(rows[-1][d]))
            view = SimpleNamespace(dbfile=dbfile, files={"s": (path, None)}, baseline={"s": baseline},
                                   items={key: item})
            entry = market_cap.base_volumes(view).get(key)
            if entry and str(rows[-1][d]) == baseline and rows[-1][src] == "ayush":
                last = list(rows[-1])
                if last[c] == entry[1] and last[v] == entry[2]:
                    last[v] = entry[3]
                    rows[-1] = tuple(last)
        extra = store.read_rows(key, path=dbfile, start=start, end=end, version=version, book=book)
        category = "index"
        issue = book.get(key)
        conflict = False
        if not index:
            listing = store.listings(dbfile).get(key)
            old = None
            report = data_dir / "reports/stocks.csv"
            if not book and (extra or listing) and report.is_file():
                with report.open(encoding="utf-8-sig", newline="") as f:
                    old = next((r for r in csv.DictReader(f) if r["symbol"] == symbol), None)
            conflict = identities.listing_conflict(listing, directory_day, issue, old)
        if conflict:
            if precise:
                raise ValueError(f"{key} {identities.CATALOG_CONFLICT}")
            category = None
        elif issue and "asset_type" in columns:
            # Both readers have already clipped rows to this issue's start.
            # Never inherit a former issuer's category from the static CSV.
            category = identities.trading_category(issue) if not issue.status else None
        elif book and not index:
            category = None
        elif extra and not index:
            category = (old or listing or {}).get("category", "other")
        for day, o, h, l, c, v, source in extra:
            row = dict(
                symbol=symbol,
                date_et=date.fromisoformat(day),
                open=o,
                high=h,
                low=l,
                close=c,
                volume=v,
                source=source,
                asset_type=category,
                zero_volume=v == 0,
                review_close=False,
                adjustment="index_level"
                if index
                else ("split" if source == "marketparquet" else "unknown"),
            )
            rows.append(tuple(row[k] for k in columns))
        if extra:
            day_col = columns.index("date_et")
            rows.sort(key=lambda row: row[day_col])
        if not index:
            status = issue.status if issue else identities.UNRESOLVED
            if conflict:
                status = identities.CATALOG_CONFLICT
            sid = issue.sid if issue and not status else None
            if (book or conflict) and "asset_type" in columns:
                pos = columns.index("asset_type")
                rows = [(*row[:pos], category, *row[pos+1:]) for row in rows]
            columns += IDENTITY_FIELDS
            rows = [(*row, sid, status) for row in rows]
        return columns, rows


def bars(symbol, start="0001-01-01", end=None, index=False, *, dbfile=None,
         data_dir=store.ROOT / "data", basis="source"):
    """Match the chart's split/cash basis, then slice dates. Raw reads retain zeroes."""
    if basis == "source":
        return source_bars(symbol, start, end, index, dbfile=dbfile, data_dir=data_dir)
    if index or basis not in ("forward", "backward"):
        raise ValueError("仅股票支持前复权或后复权")
    import numpy as np
    import close_review
    from corporate_actions import Actions

    symbol = symbol.strip().upper()
    dbfile = updates_db(data_dir, dbfile)
    directory = identities.directory(dbfile)
    book = directory[1]
    # The source series and absence checks must agree even if a backfill
    # commits while a long adjusted export is reading the base file.
    version = _bar_version(dbfile)
    columns, rows = source_bars(symbol, dbfile=dbfile, data_dir=data_dir, precise=True,
                                _directory=directory, _version=version)
    if not rows:
        return columns, rows
    with duckdb.connect() as db:
        baseline = db.execute("SELECT max(date_et) FROM read_parquet(?)",
                              [str(data_dir / "美股日线.parquet")]).fetchone()[0]
    offsets = {name: columns.index(name) for name in ("date_et", "volume", "open", "high", "low", "close")}
    dates = [str(r[offsets["date_et"]]) for r in rows]
    ledger = Actions(data_dir / "screening")
    if ledger.through < dates[-1]:
        raise ValueError("公司行动数据尚未覆盖末日")
    from price_basis import checked_plan
    key = "s:" + symbol
    through = min(directory[0] or "", dates[-1])
    prior_dates = close_review.prior_dates(dbfile, book, through)
    prior = prior_dates.get(key, ())
    missing = close_review.missing_trade_dates(
        dbfile, data_dir / "screening", book, str(baseline), through, prior_dates, version=version).get(key, ())
    plan = checked_plan(ledger, symbol, dates, np.array([r[offsets["open"]] for r in rows]),
                        np.array([r[offsets["close"]] for r in rows]),
                        np.array([r[offsets["volume"]] for r in rows]), str(baseline),
                        issue_start=identities.effective_start(key, book),
                        prior_days=sorted(set(prior).union(missing)), missing_days=missing)
    start = max([str(start), plan.usable_from, *(d for d, _ in plan.issues)])
    price, volume = plan.arrays(len(rows))
    if basis == "backward":
        floor = max([plan.usable_from, *(d for d, _ in plan.issues)])
        anchor = next((i for i, r in enumerate(rows)
                       if dates[i] >= floor and r[offsets["volume"]] > 0), None)
        if anchor is not None:
            price /= price[anchor]
    notes = " / ".join(day + " " + reason for day, reason in plan.issues + plan.warnings)
    out = []
    for i, record in enumerate(rows):
        row = list(record)
        if not (str(start) <= dates[i] <= str(end or date.max)) or row[offsets["volume"]] <= 0:
            continue
        carried = dates[i] in prior
        for field in ("open", "high", "low", "close"):
            row[offsets[field]] = None if carried else row[offsets[field]] * float(price[i])
        row[offsets["volume"]] *= float(volume[i])
        if "adjustment" in columns:
            row[columns.index("adjustment")] = basis
        note = " / ".join(filter(None, (notes, "CTA 仅有前收，无当日综合价" if carried else "")))
        out.append((*row[:-2], float(price[i]), float(volume[i]), note, *row[-2:]))
    return columns[:-2] + ["price_factor", "volume_factor", "review_notes"] + IDENTITY_FIELDS, out


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("symbol")
    p.add_argument("--index", action="store_true")
    p.add_argument("--basis", choices=("source", "forward", "backward"), default="source")
    p.add_argument("--start", type=date.fromisoformat, default=date.min)
    p.add_argument("--end", type=date.fromisoformat)
    p.add_argument("--csv", type=Path)
    a = p.parse_args()
    try:
        cols, rows = bars(a.symbol, a.start, a.end, a.index, basis=a.basis)
    except ValueError as exc:
        p.error(str(exc))
    if not rows:
        p.error("No rows. Check the coverage table, date window and --index flag.")
    if a.index:
        rows = [tuple(None if key in ("open", "high", "low") else val
                      for key, val in zip(cols, row, strict=True))
                if row[cols.index("source")].endswith("_eod") else row for row in rows]
    if a.csv:
        with a.csv.open("x", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(cols)
            writer.writerows(rows)
    else:
        print(len(rows), "rows", rows[0][1], rows[-1][1])
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(cols)
        writer.writerows(rows[-10:])
