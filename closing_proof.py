"""Evidence for a wider regular-session range reported with a larger closing volume."""
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from math import isfinite

from market_sessions import ET, session_close


SUFFIX = {"Q": "OQ", "N": "N", "A": "AM", "P": "AM", "Z": "AM", "F": "N"}
TXSE_REVIEWED = "2026-12-31"
PRICES = ("open", "high", "low", "close")


def tencent_price_matches(observed, exact, *, cents=False):
    """Compare a Tencent print with an independent price at the latter's scale."""
    if any(type(x) not in (int, float, Decimal) for x in (observed, exact)):
        return False
    price, value = Decimal(str(observed)), Decimal(str(exact))
    if not price.is_finite() or not value.is_finite() or price <= 0 or value <= 0:
        return False
    if price == value:
        return True
    # A stored 0.100 can become 0.1, so use the precise price at the
    # dollar boundary. A quote crossing above a dollar can still carry
    # an explicit third digit. A cent value cannot prove a finer scale.
    try:
        finer = value < 1 or price != price.quantize(Decimal(".01"))
        tick = Decimal(".001") if finer and not cents else Decimal(".01")
        return price == value.quantize(tick, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return False


def market_suffix(venue, day):
    # The reviewed F directory and both Tencent responses use .AM. This
    # is a vendor routing suffix, not a change of the listing exchange.
    # Keep the original contract for all pre-review receipts and proofs.
    if venue == "F" and day >= TXSE_REVIEWED:
        return "AM"
    return SUFFIX.get(venue)


def wider(original, late):
    """The later observations may add extremes, never erase a trade or change open/close."""
    o, h, low, c, volume = original
    a, b, bottom, d, total = late
    return (o == a and c == d and 0 < bottom <= low <= min(o, c) <= max(o, c) <= h <= b
            and (bottom < low or h < b) and 0 < volume < total < 2**53)


def _bar(values):
    return (isinstance(values, list) and len(values) == 5 and type(values[-1]) is int
            and all(type(x) in (float, int) and isfinite(x) for x in values))


def valid_range(raw, seq, key, day, issue, initial, confirmed, *, market_at=None):
    """Validate both legs as a unit on write and when projecting a frozen read."""
    try:
        evidence = json.loads(raw)
        # New receipts have one canonical encoding. In particular the JSON paths
        # used by SQLite cannot refer to duplicate or differently escaped keys.
        if json.dumps(evidence, allow_nan=False) != raw:
            return False
        stamp = datetime.fromisoformat(evidence["time"])
        data = evidence["range"]
        original, late, ref = data["original"], data["late"], data["reference"]
        return (issue is not None and issue.ticker == key and issue.sid and not issue.status
                and issue.start <= day and data["securityId"] == issue.sid
                and data["market"] in SUFFIX and evidence["exchange"] == market_suffix(data["market"], day)
                and (data["market"] == issue.exchange_code or
                     (market_at is not None and data["market"] == market_at(key, day, issue.sid)))
                and evidence["source"] == "marketparquet" and "ohlc" not in evidence
                and type(data["version"]) is int and data["version"] == 1
                and type(data["seq"]) is int and seq == data["seq"]
                and data["ticker"] == key and data["day"] == day
                and stamp.date().isoformat() == day and stamp.tzinfo is None
                and stamp.isoformat(" ", timespec="seconds") == evidence["time"]
                and stamp.replace(tzinfo=ET) >= session_close(day)
                and _bar(original) and _bar(late) and _bar(ref)
                and original == initial and late == ref and late[-1] == confirmed
                and wider(original, late))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
        return False
