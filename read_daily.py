"""Read one instrument locally. Use --index for indices and --csv for UTF-8 output."""

from pathlib import Path
from datetime import date
import argparse
import sys
import csv
import duckdb
import daily_store as store
import security_master as identities


def source_bars(
    symbol, start="0001-01-01", end=None, index=False, *, dbfile=store.DB, data_dir=store.ROOT / "data"
):
    end = end or date.max
    symbol = symbol.strip().upper()
    if not index:
        start = max(str(start), identities.effective_start("s:" + symbol, identities.directory(dbfile)[1]))
    if index:
        symbol = {"GSPC": "SPX", "COMP": "IXIC", "DJIA": "DJI"}.get(
            symbol.lstrip("^"), symbol.lstrip("^")
        )
    path = data_dir / ("指数日线.parquet" if index else "美股日线.parquet")
    with duckdb.connect() as db:
        cur = db.execute(
            """select * from read_parquet(?) where symbol=? and date_et between ?::date and ?::date
                          order by date_et""",
            [str(path), symbol, start, end],
        )
        columns, rows = [col[0] for col in cur.description], cur.fetchall()
        extra = store.read_rows(("i:" if index else "s:") + symbol, path=dbfile, start=start, end=end)
        if not extra:
            return columns, rows
        category = "index"
        if not index:
            with (data_dir / "reports/stocks.csv").open(encoding="utf-8-sig", newline="") as f:
                category = next((r["category"] for r in csv.DictReader(f) if r["symbol"] == symbol), None)
            if not category:
                category = store.listings(dbfile).get("s:" + symbol, {}).get("category", "other")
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
        return columns, rows


def bars(symbol, start="0001-01-01", end=None, index=False, *, dbfile=store.DB,
         data_dir=store.ROOT / "data", basis="source"):
    """Match the chart's split/cash basis, then slice dates. Raw reads retain zeroes."""
    if basis == "source":
        return source_bars(symbol, start, end, index, dbfile=dbfile, data_dir=data_dir)
    if index or basis not in ("forward", "backward"):
        raise ValueError("仅股票支持前复权或后复权")
    import numpy as np
    from corporate_actions import Actions

    symbol = symbol.strip().upper()
    columns, rows = source_bars(symbol, dbfile=dbfile, data_dir=data_dir)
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
    plan = checked_plan(ledger, symbol, dates, np.array([r[offsets["open"]] for r in rows]),
                        np.array([r[offsets["close"]] for r in rows]),
                        np.array([r[offsets["volume"]] for r in rows]), str(baseline))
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
        for field in ("open", "high", "low", "close"):
            row[offsets[field]] *= float(price[i])
        row[offsets["volume"]] *= float(volume[i])
        if "adjustment" in columns:
            row[columns.index("adjustment")] = basis
        out.append((*row, float(price[i]), float(volume[i]), notes))
    return columns + ["price_factor", "volume_factor", "review_notes"], out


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
