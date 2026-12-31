"""Explain missing daily bars without using absence as evidence of no trading."""
from collections import defaultdict
import logging

import session_evidence


def positive_prints(root, day, book, keys):
    if not keys or not day or not book:
        return set()
    try:
        records = session_evidence.dated_prints(root, day, book, keys)
    except (OSError, ValueError, AttributeError, TypeError, OverflowError) as exc:
        # This is a diagnostic only. The actual bar, halt, and zero-volume
        # checks still require their own independently validated receipts.
        logging.getLogger("daily").warning("缺项清单未取得收盘回执 (%s)", type(exc).__name__)
        return set()
    return {key for key, row in records.items() if row["volume"] > 0}


def classify(db, day, book, root, missing, held, prior, disputed):
    """Give each open symbol one reason. Never change eligibility or a retry."""
    if not missing:
        return {}
    receipts = defaultdict(dict)
    for key, source, result in db.execute("""
            SELECT ticker,source,result FROM checked WHERE day=?
              AND source IN ('quote','daily','quote_problem','daily_problem')""", (day,)):
        if key in missing:
            receipts[key][source] = result
    positive = positive_prints(root, day, book, missing)
    groups = defaultdict(list)
    held = set(held)
    for key in sorted(missing):
        record = receipts[key]
        if key in held:
            reason = "identity"
        elif key in prior:
            reason = "prior"
        elif key in disputed or record.get("daily") in ("mismatch", "close_conflict"):
            reason = "conflict"
        elif key in positive:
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
