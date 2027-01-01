"""Explain missing daily bars without using absence as evidence of no trading."""
from collections import defaultdict
import logging

from closing_proof import tencent_price_matches
from daily_sources import qq_code, SUFFIX
import session_evidence


def dated_receipts(root, day, book, keys):
    if not keys or not day or not book:
        return {}
    try:
        return session_evidence.dated_prints(root, day, book, keys)
    except (OSError, ValueError, AttributeError, TypeError, OverflowError) as exc:
        # This is a diagnostic only. The actual bar, halt, and zero-volume
        # checks still require their own independently validated receipts.
        logging.getLogger("daily").warning("缺项清单未取得收盘回执 (%s)", type(exc).__name__)
        return {}


def positive_prints(root, day, book, keys):
    return {key for key, row in dated_receipts(root, day, book, keys).items() if row["volume"] > 0}


def _reason(key, day, issue, record, local, *, legacy_cents=False):
    # close_conflict may mean that a vendor code or name was rejected. It
    # cannot by itself prove a price or volume disagreement between feeds.
    other = session_evidence.retained_trade(key, day, issue, record.pop("history_close", None))
    partial = session_evidence.same_issue_quantity(key, day, issue, record.pop("quote_positive", None))
    if other and record.get("quote") == "empty":
        return "conflict"
    if other and local:
        if (not local["volume"] or other[1] not in (local["volume"], local["volume"] + 1) or
                not tencent_price_matches(local["price"], other[0], cents=legacy_cents)):
            return "conflict"
    if other or local and local["volume"] > 0:
        return "positive"
    if "failed" in record.values() or "blocked" in record.values():
        return "unavailable"
    if partial:
        return "invalid"
    if record.get("quote") == "empty" or local and local["volume"] == 0:
        return "zero"
    if key.startswith("s:"):
        code = qq_code(key)
        venue = getattr(issue, "exchange_code", "")
        if not code or "+" in code or code.endswith(".U") or venue and venue not in SUFFIX:
            return "unsupported"
    if record.get("daily") == "close_conflict" or record.get("quote") == "mismatch":
        return "rejected"
    if "invalid" in record.values():
        return "invalid"
    if "absent" in record.values():
        return "unanswered"
    return "pending"


def classify(db, day, book, root, missing, held, prior, disputed, *, legacy=False, prints=None,
             legacy_cents=False):
    """Give each open symbol one reason. Never change eligibility or a retry."""
    if not missing:
        return {}
    receipts = defaultdict(dict)
    for key, source, result in db.execute("""
            SELECT ticker,source,result FROM checked WHERE day=?
              AND source IN ('quote','daily','quote_problem','daily_problem','history_close',
                             'index_problem','quote_positive')
            """, (day,)):
        if key in missing and not (legacy and source in ("history_close", "index_problem", "quote_positive")):
            receipts[key][source] = result
    if prints is None:
        prints = dated_receipts(root, day, book, missing)
    groups = defaultdict(list)
    held = set(held)
    for key in sorted(missing):
        record = receipts[key]
        if key in held:
            reason = "identity"
        elif key in prior:
            reason = "prior"
        elif key in disputed or record.get("daily") == "mismatch":
            reason = "conflict"
        elif not legacy:
            reason = _reason(key, day, book.get(key), record, prints.get(key), legacy_cents=legacy_cents)
        # Reproduce older diagnostic bytes only when verifying an offline
        # upgrade. The source bars, old moves and their evidence must match.
        elif record.get("daily") == "close_conflict":
            reason = "conflict"
        elif key in prints and prints[key]["volume"] > 0:
            reason = "positive"
        elif "failed" in record.values() or "blocked" in record.values():
            reason = "unavailable"
        elif record.get("quote") in ("mismatch", "empty") or "invalid" in record.values():
            reason = "invalid"
        elif "absent" in record.values():
            reason = "unanswered"
        else:
            reason = "pending"
        groups[reason].append(key)
    return dict(groups)


def from_status(db, status, book, root, *, legacy=False, prints=None, legacy_cents=False):
    review = status.get("review") or {}
    return classify(db, status["day"], book, root, set(status["missingSymbols"]),
                    status.get("identityHolds", ()), set(review.get("priorCloseOnly", ())),
                    set(review.get("zeroPending", ())) | set(review.get("conflicts", ())),
                    legacy=legacy, prints=prints, legacy_cents=legacy_cents)


def refresh(groups, missing, traded):
    """A new archive can prove a trade, never refute a stronger conflict."""
    keep = {"identity", "prior", "conflict"}
    positive = set(traded) & set(missing)
    for name in keep:
        positive.difference_update(groups.get(name, ()))
    if not positive:
        return groups
    result = {name: [k for k in keys if k not in positive] for name, keys in groups.items()}
    result["positive"] = sorted(positive | set(result.get("positive", ())))
    return {name: keys for name, keys in result.items() if keys}


def coverage(status):
    """Keep preview diagnostics separate from the previous official catalog."""
    if "gapReasons" not in status:
        return {}
    result = {key: status.get(key, []) for key in ("missingSymbols", "emptySymbols", "haltedSymbols")}
    result["gapReasons"] = status["gapReasons"]
    review = status.get("review") or {}
    result["review"] = {k: review.get(k, []) for k in ("priorCloseOnly", "conflicts")}
    return result
