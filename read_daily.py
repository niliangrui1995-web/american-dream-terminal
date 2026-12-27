"""Read one instrument locally. Use --index for indices and --csv for UTF-8 output."""

from pathlib import Path
from datetime import date
import argparse
import sys
import csv
import duckdb
import daily_store as store
import security_master as identities


def bars(
    symbol, start="2021-12-25", end=None, index=False, *, dbfile=store.DB, data_dir=store.ROOT / "data"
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


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("symbol")
    p.add_argument("--index", action="store_true")
    p.add_argument("--start", type=date.fromisoformat, default="2021-12-25")
    p.add_argument("--end", type=date.fromisoformat)
    p.add_argument("--csv", type=Path)
    a = p.parse_args()
    cols, rows = bars(a.symbol, a.start, a.end, a.index)
    if not rows:
        p.error("No rows. Check the coverage table, date window and --index flag.")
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
