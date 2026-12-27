"""Use the Market History public regular-session preview for otherwise missing securities."""

import csv, json, time, requests, duckdb
from universe import REPORT, TMP
from datetime import datetime
from zoneinfo import ZoneInfo
from urllib.parse import quote


def code(t):
    if t == "NE.A":
        return "NE.WSA"
    if t.endswith(".W"):
        return t[:-2] + ".WS"
    return t.replace("$", ".PR")


def main():
    with (REPORT / "stocks.csv").open(encoding="utf-8-sig") as f:
        candidates = sorted(
            (r for r in csv.DictReader(f) if int(r["traded_days"] or 0) == 0),
            key=lambda r: int(r["bars"]),
        )
    dates = {r["date_et"] for r in csv.DictReader((REPORT / "sessions.csv").open())}
    session = requests.Session()
    evidence = REPORT / "preview.csv"
    snapshots = TMP / "preview.csv"
    completed = set()
    if snapshots.exists():
        with snapshots.open() as old:
            completed = {r["symbol"] for r in csv.DictReader(old)}
    with evidence.open("a", newline="") as log, snapshots.open("a", newline="") as bars:
        w = csv.writer(log)
        b = csv.writer(bars)
        if log.tell() == 0:
            w.writerow(["symbol", "vendor_symbol", "status", "rows", "url", "hours", "max_rows"])
        if bars.tell() == 0:
            b.writerow(["symbol", "date_et", "open", "high", "low", "close", "volume", "source"])
        for row in candidates:
            t = row["symbol"]
            if t in completed:
                continue
            vendor = code(t)
            url = f"https://getmarkethistory.com/api/v1/bars/stocks/us/{quote(vendor)}/1d"
            time.sleep(2.1)
            try:
                r = session.get(url, timeout=(8, 20))
            except requests.RequestException:
                w.writerow([t, vendor, "network error", 0, url, "", ""])
                continue
            if r.status_code == 429:
                wait = r.headers.get("Retry-After", "60")
                time.sleep(max(60, int(wait) if wait.isdecimal() else 60))
                r = session.get(url, timeout=(8, 20))
                if r.status_code == 429:
                    print("Rate limit. Ending public preview downloads.", r.headers.get("Retry-After"))
                    break
            seen = set()
            if r.status_code == 200 and r.headers.get("x-hours") == "regular":
                for text in r.text.splitlines():
                    data = json.loads(text)
                    if data["symbol"] != vendor or data["is_gap"]:
                        continue
                    date = (
                        datetime.fromisoformat(data["timestamp"])
                        .astimezone(ZoneInfo("America/New_York"))
                        .date()
                        .isoformat()
                    )
                    if date not in dates or date in seen:
                        continue
                    o, h, l, c, v = [data[k] for k in ("open", "high", "low", "close", "volume")]
                    if v and v > 0 and h >= max(o, c) and 0 < l <= min(o, c):
                        b.writerow([t, date, o, h, l, c, v, "market_history"])
                        seen.add(date)
            w.writerow(
                [
                    t,
                    vendor,
                    r.status_code,
                    len(seen),
                    url,
                    r.headers.get("x-hours"),
                    r.headers.get("x-preview-limit"),
                ]
            )
            log.flush()
    with duckdb.connect() as db:
        db.execute(
            """COPY (SELECT symbol::VARCHAR AS symbol,date_et::DATE AS date_et,open::DOUBLE AS open,
                high::DOUBLE AS high,low::DOUBLE AS low,close::DOUBLE AS close,volume::DOUBLE AS volume,
                source::VARCHAR AS source FROM read_csv(?,all_varchar=true))
                TO ? (FORMAT PARQUET, COMPRESSION ZSTD)""",
            [str(snapshots), str(TMP / "fallback.parquet")],
        )
        print(
            db.execute(
                "select count(*),count(distinct symbol) from read_parquet(?)",
                [str(TMP / "fallback.parquet")],
            ).fetchone()
        )


if __name__ == "__main__":
    main()
