"""Bind legacy closing evidence only to a unique issue in the exact dated directory."""
from collections import Counter
from datetime import datetime
from math import isfinite
import re

from daily_sources import Unavailable, qq_code, quote_matches
import market_cap
from screen_data import market_close, parse_closing_quotes, read_json, save_json
import security_master as ids


def valid_print(record, day):
    try:
        stamp = datetime.strptime(record["time"], "%Y-%m-%d %H:%M:%S")
        return (record["source"] == "tencent_us" and record["asof"] == day
                and stamp.date().isoformat() == day and record["time"] == stamp.isoformat(" ")
                and record["time"] >= market_close(day)
                and type(record["price"]) in (int, float) and isfinite(record["price"])
                and record["price"] > 0 and type(record["volume"]) is int and record["volume"] >= 0)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def same_print(record, observed, issue):
    """A targeted repeat must match the original close and identify the same share class."""
    key = lambda s: re.sub(r"[^a-z0-9]+", " ", ids.clean(s)).strip()
    name = key(observed["name"])
    return (len(name) >= 8 and (key(issue.name) + " ").startswith(name + " ")
            and quote_matches(issue, record["asof"], issue.ticker, qq_code(issue.ticker),
                              observed["suffix"], observed["name"], english=observed.get("english", ""))
            and all(observed[k] == record[k] for k in ("time", "price", "volume", "source", "asof")))


def migrate(snapshot, root, day, feeds=None):
    path = root / "closing_quotes" / (day + ".json")
    saved = read_json(path, {})
    legacy = {s: r for s, r in saved.items() if "securityId" not in r and valid_print(r, day)}
    if not legacy:
        return 0
    before = ids.stamp(snapshot.dbfile)
    date, book = ids.directory(snapshot.dbfile, day, exact=True)
    if not book or date != day or before != getattr(snapshot, "issue_stamp", 0):
        return 0
    codes = Counter(qq_code(k) for k in book)
    prices = market_cap.cached_closes(snapshot.dbfile.parent / "market_caps", day,
                                     {k: {"name": v.name} for k, v in book.items() if not v.status})
    actual = market_cap.daily_observations(snapshot, day)
    confirmed, unresolved = {}, {}
    for symbol, record in legacy.items():
        ticker = "s:" + symbol
        code, issue = qq_code(ticker), book.get(ticker)
        item = snapshot.items.get(ticker)
        if (not issue or not item or issue.status or issue.start > day or item.get("identityIssue")
                or issue.sid != item.get("securityId") or issue.cik != item.get("issuerCik")
                or not issue.name or ids.clean(issue.name) != ids.clean(item.get("name", ""))
                or not code or not re.fullmatch(r"[A-Z0-9.-]+", code) or codes[code] != 1):
            continue
        row = actual.get(ticker)
        if not row or abs(row[0] - record["price"]) > .0101:
            continue
        if issue.cik or (ticker in prices and abs(prices[ticker][0] - record["price"]) <= .0101):
            confirmed[symbol] = issue.sid
        else:
            unresolved[code] = symbol
    if feeds and unresolved:
        keys = sorted(unresolved)
        for offset in range(0, len(keys), 75):
            request = {key: unresolved[key] for key in keys[offset:offset + 75]}
            try:
                raw, _ = feeds.get("腾讯收盘复核", "https://qt.gtimg.cn/q=" + ",".join(
                    "us" + key for key in request), delay=.55)
            except Unavailable:
                break
            for symbol, observed in parse_closing_quotes(raw, day, request, with_listing=True,
                                                         with_english=True).items():
                issue = book["s:" + symbol]
                if same_print(legacy[symbol], observed, issue):
                    confirmed[symbol] = issue.sid
    if confirmed:
        if before != ids.stamp(snapshot.dbfile) or read_json(path) != saved:
            raise ValueError("证券目录或收盘记录在迁移期间已变化，暂停写入")
        for symbol, sid in confirmed.items():
            saved[symbol]["securityId"] = sid
        save_json(path, saved)
    return len(confirmed)
