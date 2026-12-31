"""Compare the two actual, unadjusted closes when no verified return was supplied.

This is a display calculation only. Never manufacture a bar, corporate action,
adjusted comparison price, valuation input or screening observation here.
"""
from decimal import Decimal
import logging
from math import isfinite
import re
import sqlite3

import duckdb

import close_review
import daily_store as store
from listing_continuity import SLBT
import market_cap
import preview_trail
from universe import source_symbol


_INVALID = (OSError, ValueError, TypeError, ArithmeticError, AttributeError, KeyError, IndexError,
            RecursionError, sqlite3.Error, duckdb.Error)
_NET = re.compile(r"[+-]?[0-9]{1,10}(?:\.[0-9]{1,6})?")
_PCT = re.compile(r"([+-]?[0-9]{1,10}(?:\.[0-9]{1,3})?)%")


def different_units(book, key, day, packet):
    """A recorded split can rule out 1x even if the adjustment itself is disputed."""
    symbol = source_symbol(key[2:])
    return ((key == SLBT.ticker and day == SLBT.effective)
            or day in getattr(book, "rejected_splits", {}).get(symbol, ())
            or ((symbol, day) not in book.adjusted and book.splits.get(symbol, {}).get(day, 1) != 1)
            or [day, "split"] in packet.get("pendingAdjustments", {}).get(key, [None, ()])[1])


def _same(local, quote):
    remote = quote.get("name")
    if not isinstance(remote, str) or not remote.strip():
        return False

    def label(value):
        # The directory inserts a separator before the security description.
        # Preserve series, class, fractions and decimal points inside numbers.
        clean = re.sub(r"(?<=\d),(?=\d{3})|\.(?=\s|$)", "", value.casefold())
        return " ".join(re.sub(r"\s+-\s+|,", " ", clean).split())

    return (label(local) == label(remote)
            or (market_cap._same_listing(local, remote)
                and market_cap.CLASS.findall(local.casefold()) == market_cap.CLASS.findall(remote.casefold())))


def _different(quote, previous, close):
    """Missing fields say nothing. A different comparison price or direction does."""
    if not quote:
        return False
    prior, latest = Decimal(str(previous)), Decimal(str(close))
    delta = latest - prior
    sale = str(quote.get("lastsale", "")).strip()
    price = market_cap._amount(sale) if sale.startswith("$") else None
    if price and price != latest:
        return True
    net = str(quote.get("netchange", "")).strip()
    if _NET.fullmatch(net) and Decimal(net) != delta:
        return True
    pct = _PCT.fullmatch(str(quote.get("pctchange", "")).strip())
    if pct:
        percent = Decimal(pct[1])
        if ((percent and percent * delta <= 0)
                or abs(100 * delta - prior * percent) > prior * Decimal("0.0005")):
            return True
    return False


def _opposed(batch, entries, receipts, key, name, row):
    sid, prior, close, volume = row[0], row[3], row[7], row[8]
    if key in entries and preview_trail.price_objection(entries[key], sid, close):
        return True
    # An acknowledgement settles the exact observation even after the cache
    # has rolled. It cannot establish a Nasdaq return or excuse a new conflict.
    since = 0
    if key in receipts:
        receipt = receipts[key]
        if not receipt.get("securityId") or receipt["securityId"] == sid:
            since = receipt["captured"]
            if type(since) not in (float, int) or not isfinite(since) or since <= 0:
                return True
            if not preview_trail.settled(receipt, close, volume):
                current = batch.verified.get(key)
                if (not receipt.get("securityId") or not current or not _same(name, current) or batch.captured is None
                        or market_cap._amount(current.get("lastsale")) != Decimal(str(close))
                        or int(current["volume"]) <= 0 or not close_review.current_observations(
                            {key: (float(close), int(current["volume"]))}, batch.captured, {},
                            {key: receipt}, lambda _: sid)):
                    return True
    for quotes, captured in ((batch.verified, batch.captured), (batch.pending, batch.pending_at)):
        if key not in quotes or captured is None or captured < since:
            continue
        quote = quotes[key]
        if quote is None or (_same(name, quote) and _different(quote, prior, close)):
            return True
    return False


def comparisons(snapshot, before, days, packet, review, book, batch, quotes):
    """Bind each eligible pair to its dates, security ID and exact closes."""
    day, anchor = days[-1], days[-2]
    rows = packet["rows"]
    candidates = {k: row for k, row in rows.items()
                  if k.startswith("s:") and k not in packet.get("moves", ())
                  and k not in packet.get("preciseMoves", ())}
    if not candidates:
        return {}
    try:
        root = market_cap._root(snapshot)
        if len(days) == 2:
            # The multi-session path has already verified the exact anchor
            # including previous-only trades and objections received later.
            with store.connect(snapshot.dbfile) as db:
                anchors = preview_trail._anchors(db, snapshot, before, days, candidates, root,
                                                 review["checked"], price_only=True)
        else:
            anchors = {k: row[7] for k, row in packet["trail"][-1]["rows"].items()}
        receipts = review.get("screenReceipts", {})
        if not isinstance(receipts, dict):
            return {}
        path = close_review.late_path(root, day)
        entries = close_review.late_entries(close_review.read_late(path), day, receipts) if path.is_file() else {}
    except _INVALID as exc:
        logging.getLogger("daily").warning("两日源价比较依据不可读，保留日线 (%s)", type(exc).__name__)
        return {}
    result = {}
    for key, row in candidates.items():
        try:
            sid, prior, close = row[0], row[3], row[7]
            if (not sid or snapshot.items[key].get("securityId") != sid or anchors.get(key) != prior
                    or not (0 < prior <= market_cap.MAX_USD and 0 < close <= market_cap.MAX_USD)):
                continue
            if (different_units(book, key, day, packet)
                    or not preview_trail._agrees(quotes, day, key, sid, close, row[8], price_only=True)
                    or _opposed(batch, entries, receipts, key, snapshot.issues[key].name, row)):
                continue
            result[key] = [sid, anchor, prior, day, close]
        except _INVALID:
            continue
    return result
