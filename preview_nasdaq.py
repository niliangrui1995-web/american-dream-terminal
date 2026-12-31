"""Optional, unadjusted preview comparisons corroborated by one verified US close."""
from datetime import datetime
from decimal import Decimal
import json
import re
import sqlite3

import close_review
from daily_sources import unique_fields
from listing_continuity import AWP, SLBT
import market_cap
from market_sessions import calendar
import security_master as ids


_ERRORS = (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError,
           RecursionError, sqlite3.Error)
_CHANGE = re.compile(r"[+-]?[0-9]{1,10}(?:\.[0-9]{1,6})?")
_PERCENT = re.compile(r"[+-]?[0-9]{1,10}(?:\.[0-9]{1,3})?%")


def _quotes(payload, day):
    # The cap projection deliberately drops netchange and pctchange. Read
    # these fields from the same authenticated bytes as the close and volume.
    result = json.loads(payload, object_pairs_hook=unique_fields, parse_float=Decimal)
    data = result["data"]
    if (result["status"]["rCode"] != 200 or market_cap._asof(data.get("asOf")) not in (None, day)
            or not isinstance(data["rows"], list) or not 0 < len(data["rows"]) <= 50000):
        raise ValueError("Nasdaq 收盘批次格式或日期不符")
    quotes = {}
    for row in data["rows"]:
        symbol = row.get("symbol") if isinstance(row, dict) else None
        if isinstance(symbol, str) and re.fullmatch(r"[A-Z0-9]+(?:[./-][A-Z0-9]+)?", symbol):
            key = "s:" + symbol.replace("/", ".")
            quotes[key] = None if key in quotes else row
    return quotes


def _verified(snapshot, day, base):
    folder = market_cap.cache_path(snapshot, day).parent
    raw = (folder / "source.json").read_bytes()
    batch = json.loads(raw, object_pairs_hook=unique_fields)
    # Direct downloads omit the revisions. A pending batch promoted after
    # a volume check carries the identity and cutoff of that check.
    revision = getattr(snapshot, "volume_revision", 0)
    cutoff = batch.get("volumeRevision", 0)
    identity = str(snapshot.issue_stamp)
    if (batch.get("verified") is not True or batch.get("transport", "direct") not in ("worker", "direct")
            or batch.get("identityRevision", identity) != identity
            or type(cutoff) is not int or not 0 <= cutoff <= revision):
        return {}, None
    record = market_cap._source_record(folder, day, raw=raw)
    if not record:
        return {}, None
    payload, stamp = record
    captured = datetime.fromisoformat(stamp)
    if captured > market_cap._now() or list(calendar(base, captured)[0]) != [base, day]:
        return {}, None
    quotes = _quotes(payload, day)
    # A newer unapproved response can veto an existing comparison, never
    # supply one. Include the move itself even when price and volume agree.
    pending = market_cap._pending_batch(folder, day, snapshot.issue_stamp, revision + 1)
    if pending and pending[1] != payload and datetime.fromisoformat(pending[0]["captured"]) >= captured:
        for key, other in _quotes(pending[1], day).items():
            row = quotes.get(key)
            if row and (not other or any(row.get(f) != other.get(f)
                        for f in ("name", "lastsale", "volume", "netchange", "pctchange"))):
                del quotes[key]
    return quotes, captured.timestamp()


def _listing(snapshot, key, day, base, sid, name):
    issue = snapshot.issues[key]
    item = snapshot.items[key]
    if (not sid or issue.ticker != key or issue.sid != sid or issue.status or issue.start > base
            or item["id"] != key or item["category"] != ids.trading_category(issue)
            or item["securityId"] != sid or item["name"] != issue.name or item.get("identityIssue")
            or item["exchange"] != ids.EXCHANGES[issue.exchange_code] or item["last"] != day):
        return False
    if key == AWP.ticker:
        # This fund has no ordinary-stock cap entry. Require its exact
        # approved rename, including the SID derived from the old name.
        return (base >= AWP.effective and issue.name == name == AWP.after
                and issue.exchange_code == AWP.venue and issue.cik == AWP.cik
                and issue.category == "equity_candidate"
                and sid == ids.issue_id(key, AWP.before, issue.category, AWP.venue, issue.start)
                and key in ids.reviewed_continuity(snapshot.dbfile, day).get(AWP.observed, ()))
    return (market_cap._eligible(item, day) and market_cap._same_listing(issue.name, name)
            and market_cap.CLASS.findall(issue.name.casefold()) == market_cap.CLASS.findall(name.casefold()))


def _move(snapshot, day, base, key, row, review, quote, split):
    sid, prior, close, volume = row[0], row[3], row[7], row[8]
    last, shares = quote["lastsale"], quote["volume"]
    change, percent = quote["netchange"], quote["pctchange"]
    if (not re.fullmatch(r"\$[0-9]{1,10}(?:\.[0-9]{1,6})?", last)
            or not re.fullmatch(r"[1-9][0-9]{0,15}", shares)
            or not _CHANGE.fullmatch(change) or not _PERCENT.fullmatch(percent)
            or not 0 < prior <= market_cap.MAX_USD or not 0 < volume <= int(shares) <= volume + 1):
        return None
    price, delta, pct = Decimal(last[1:]), Decimal(change), Decimal(percent[:-1])
    comparison = price - delta
    if (price <= 0 or price != Decimal(str(close)) or comparison <= 0
            or abs(delta * 100 - comparison * pct) > comparison * Decimal("0.0005")
            or not _listing(snapshot, key, day, base, sid, quote["name"])):
        return None
    factor = 1
    if key == SLBT.ticker and day == SLBT.effective:
        if (not split or comparison == Decimal(str(prior))
                or split(snapshot, day, base, key, row, review, comparison) != 20):
            return None
        factor = 20
    elif comparison != Decimal(str(prior)):
        return None
    return [sid, prior, float(comparison), close, float(delta), float(pct), factor]


def moves(snapshot, day, base, rows, review, *, split=None):
    """Return corroborated changes only. Missing evidence never suppresses a source bar."""
    try:
        if (snapshot.asof != day or snapshot.directory_day != day or review.get("identity") != snapshot.issue_stamp
                or base >= day):
            return {}
        quotes, captured = _verified(snapshot, day, base)
        if not quotes:
            return {}
        receipts = review.get("screenReceipts", {})
        path = close_review.late_path(market_cap._root(snapshot), day)
        entries = close_review.late_entries(close_review.read_late(path), day, receipts) if path.is_file() else {}
        result, observations = {}, {}
        for key, row in rows.items():
            quote = quotes.get(key)
            if not quote:
                continue
            try:
                move = _move(snapshot, day, base, key, row, review, quote, split)
            except _ERRORS:
                continue
            if move:
                result[key] = move
                observations[key] = (float(move[3]), int(quote["volume"]))
        fresh = close_review.current_observations(observations, captured, entries, receipts, lambda k: rows[k][0])
        return {key: result[key] for key in fresh}
    except _ERRORS:
        return {}
