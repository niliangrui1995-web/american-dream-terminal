"""Offline corporate-action cross-checks from local, dated vendor/SEC evidence.

No network access. Replaying a cache never substitutes a fund filing from a
company that previously held a ticker. The input snapshots stay immutable.
"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import date, datetime, timedelta
import io
import json
from math import isclose, isfinite, prod
from pathlib import Path

import duckdb

from corporate_actions import Actions, read_table
from daily_sources import ET
from screen_data import HOME, OTHER, atomic, save_json


def write_csv(path, columns, rows):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(columns.split())
    writer.writerows(rows)
    atomic(path, buffer.getvalue().encode("utf-8-sig"))


def fund_filings(stocks, filings, sec, day, folder):
    """Require a current SEC identifier match and a recent fund-only form."""
    ciks = {symbol: int(cik) for cik, _, symbol, _ in json.loads(sec.read_bytes())["data"]}
    with duckdb.connect(config={"threads": 3}) as db:
        rows = db.execute("""
            SELECT s.symbol,s.name,s.source_symbol,f.cik,max(f.filing_date),
                   arg_max(f.form_type,f.filing_date),arg_max(f.filing_url,f.filing_date)
            FROM read_csv_auto(?) s JOIN read_parquet(?) f ON s.source_symbol=f.symbol
            WHERE category IN ('equity_candidate','other')
              AND f.form_type IN ('N-CSR','N-CSRS','N-CEN','NPORT-P')
              AND f.filing_date BETWEEN ? AND ?
            GROUP BY 1,2,3,4 ORDER BY 1
        """, [str(stocks), str(filings), str(date.fromisoformat(day)-timedelta(days=365)), day]).fetchall()
    confirmed = [r for r in rows if not OTHER.search(r[1]) and ciks.get(r[2]) == int(r[3])]
    write_csv(folder / "funds.csv", "symbol name source_symbol cik day form evidence", confirmed)
    return len(confirmed)


def events(quote, key, start, end):
    meta = quote["meta"]
    if (meta["symbol"] != key or meta["currency"] != "USD" or
            meta["exchangeTimezoneName"] != "America/New_York"):
        raise ValueError(f"{key} 的代码、币种或交易时区不一致")
    cash, splits = {}, {}
    for field, out in (("dividends", cash), ("splits", splits)):
        for event in quote.get("events", {}).get(field, {}).values():
            # For monthly charts the dictionary key is a bucket start. Only
            # the event's own timestamp identifies the ex-date.
            when = datetime.fromtimestamp(event["date"], ET).date().isoformat()
            if start <= when <= end:
                n = float(event["amount"] if field == "dividends"
                          else event["denominator"] / event["numerator"])
                if not isfinite(n) or n < 0 or (field == "splits" and not n) or when in out:
                    raise ValueError(f"{key} {when} 重复记录或异常公司行动")
                out[when] = n
    return cash, splits


def implied_cash(quote):
    """Use the change in daily adj_close/close as a consistency test only."""
    raw = quote["indicators"]["quote"][0]["close"]
    adj = quote["indicators"]["adjclose"][0]["adjclose"]
    result = {}
    for i, stamp in enumerate(quote["timestamp"]):
        if not i or not all(x and x > 0 for x in (raw[i], raw[i-1], adj[i], adj[i-1])):
            continue
        day = datetime.fromtimestamp(stamp, ET).date().isoformat()
        result[day] = raw[i-1] - adj[i-1] * raw[i] / adj[i]
    return result


def check_actions(root, stocks, *, start, end, save=False):
    book = Actions(root, before_cash_audit=True)
    if end > book.through:
        raise ValueError("基准文件尚未覆盖完整核验期")
    source, audit = root / "sources", root / "audit"
    aliases = {r["symbol"]: r for r in read_table(source / "event_aliases.csv")}
    excluded = {(r["symbol"], r["day"]) for r in read_table(source / "cash_exclusions.csv")}
    confirmed = {(r["symbol"], r["day"]) for r in read_table(source / "cash_confirmed.csv")}
    # Cash in the immutable price file can already include a spin-off
    # valuation. Keep those units separate from per-share announcements.
    rebased = {}
    for r in read_table(source / "cash_rebased.csv"):
        key = (r["symbol"], date.fromisoformat(r["day"]).isoformat())
        if (key in rebased or key in excluded or key in confirmed or not r["evidence"]
                or not r["reason"] or not all(0 < float(r[k]) < float("inf")
                                              for k in ("reference", "amount"))):
            raise ValueError(f"{key} 历史派息折算依据不完整或重复")
        rebased[key] = r
    split_evidence = {(r["symbol"], r["day"]) for file in ("event_corrections", "split_overrides")
                      for r in read_table(source / (file + ".csv")) if r["evidence"]}
    # Each entry reconciles a *verified* share-unit difference between the
    # cached daily feed and the chart (e.g. an omitted stock dividend).
    units = defaultdict(dict)
    for r in read_table(source / "cash_basis.csv"):
        symbol = r["symbol"]
        when = date.fromisoformat(r["day"]).isoformat()
        ratio = float(r["price_ratio"])
        if (not r["evidence"] or not 0 < ratio < float("inf") or when in units[symbol]):
            raise ValueError(f"{symbol} 股息口径修正重复或无效")
        if when <= end:
            units[symbol][when] = ratio
    counts = Counter()
    revised, observed, differences, missing_files = [], [], [], []
    for row in read_table(stocks):
        symbol, key = row["symbol"], row["source_symbol"]
        if not row["first_day"]:
            continue
        first = max(start, row["first_day"])
        last = min(end, row["last_day"])
        cash = {d: x for d, x in book.cash.get(key, {}).items() if first <= d <= last}
        splits = {d: book.ratios.get((key, d), x) for d, x in book.splits.get(key, {}).items()
                  if first <= d <= last}
        if not key or any(x in key for x in "/\\:"):
            continue
        daily = source / "validation" / (key + ".daily.json")
        path = daily if daily.is_file() else daily.with_name(key + ".actions.json")
        if not path.is_file():
            if cash:
                missing_files.append([symbol, key, len(cash)])
            continue
        q = json.loads(path.read_bytes())
        direct, split_feed = events(q, key, first, last)
        estimates = implied_cash(q) if daily == path else {}
        counts["checked_symbols"] += 1
        evidence = "https://query1.finance.yahoo.com/v8/finance/chart/" + key
        ref = aliases.get(symbol, {})
        for day in sorted(cash.keys() | direct.keys()):
            old, new = cash.get(day), direct.get(day)
            estimate = estimates.get(day)
            # Some direct feeds mix events from two issuers even when their
            # prices are correct. No extra earlier events without confirmation.
            prior = day < ref.get("until", "") and day not in ref.get("accept_days", "").split("|")
            # Vendors may use an effective date or the first subsequent
            # trading session. Cash depends on the cumulative share unit.
            different_basis = not isclose(
                prod(v for d, v in splits.items() if d > day),
                prod(v for d, v in split_feed.items() if d > day),
                rel_tol=1e-6)
            unit = prod(v for d, v in units.get(symbol, {}).items() if day <= d)
            adjusted = new
            if (symbol, day) in confirmed:
                kind = "confirmed_cash"
            elif (symbol, day) in excluded:
                kind = "excluded_prior"
            elif (symbol, day) in rebased:
                proof = rebased[symbol, day]
                if new is None or not isclose(new, float(proof["reference"]), abs_tol=1e-8):
                    raise ValueError(f"{symbol} {day} 股息基准已变化，请重新核实")
                kind, adjusted = "rebased_cash", float(proof["amount"])
            elif old is None and prior:
                kind = "excluded_prior"
            elif (units.get(symbol) and (different_basis or unit != 1.)
                  and new and estimate is not None and abs(estimate-new) <= max(.0005, .005 * new)):
                kind = "basis_confirmed"
                adjusted = new * unit
            elif new == old:
                kind = "agree"
            elif day in splits and old and new and max(old, new) > 1.1 * min(old, new):
                # A feed and its own adjusted close may *both* use pre-split
                # cash on a post-split price. Require an independent check.
                kind = "same_day_split"
            elif new is None or new <= 0:
                kind = "archive_only"
            elif different_basis and old is not None and abs(old - new) > .000051:
                kind = "share_basis"
            elif old is not None and abs(old - new) <= .0051:
                kind = "precision"
            elif estimate is not None and abs(estimate - new) <= max(.0005, .005 * new):
                kind = "new_ex_date" if old is None else "daily_confirmed"
            elif day in ref.get("accept_days", "").split("|"):
                kind = "new_ex_date"
            else:
                kind = "verify_amount" if old is not None else "verify_date"
            counts[kind] += 1
            observed.append([symbol, day, kind, old, new, estimate, path.name])
            if kind == "rebased_cash":
                revised.append([symbol, day, adjusted, old, end, proof["evidence"], proof["reason"]])
                continue
            if kind in ("precision", "daily_confirmed", "new_ex_date", "basis_confirmed"):
                revised.append([symbol, day, adjusted, old, end, evidence, kind])
            elif kind not in ("agree", "confirmed_cash", "excluded_prior"):
                differences.append(observed[-1])
        for day in sorted(splits.keys() | split_feed.keys()):
            if abs(splits.get(day, 1.) - split_feed.get(day, 1.)) > 1e-6:
                if (symbol, day) in split_evidence:
                    counts["documented_split"] += 1
                    continue
                differences.append([symbol, day, "split", splits.get(day), split_feed.get(day), None, path.name])
                counts["split_difference"] += 1
    fields = "symbol day finding archive feed implied_cash evidence_file"
    write_csv(audit / "cash.csv", fields, observed)
    write_csv(audit / "differences.csv", fields, differences)
    write_csv(audit / "unmatched.csv", "symbol source_symbol events", missing_files)
    counts.update(corrections=len(revised), observations=len(observed), unmatched=len(missing_files))
    save_json(audit / "summary.json", dict(start=start, end=end, **counts))
    if save:
        write_csv(source / "cash_overrides.csv", "symbol day amount original asof evidence reason", revised)
    return dict(counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stocks", type=Path, default=HOME.parent / "reports" / "stocks.csv")
    parser.add_argument("--root", type=Path, default=HOME)
    parser.add_argument("--sec-dir", type=Path)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--save", action="store_true", help="写入经核实的股息与基金名单")
    args = parser.parse_args()
    if args.sec_dir and args.save:
        print("核对基金", fund_filings(args.stocks, args.sec_dir / "stock_sec_filing.parquet",
              args.sec_dir / "sec_comp.json", args.end, args.root / "sources"))
    print(check_actions(args.root, args.stocks, start=args.start, end=args.end, save=args.save))
