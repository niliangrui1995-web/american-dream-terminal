"""Display today's verified session status without supplying prices or filling a chart."""
import logging
import sqlite3

import security_master as ids
from market_cap import CLASS
from market_sessions import sessions
from preview_closes import _listed


def _symbols(values):
    if not isinstance(values, (list, tuple)):
        raise TypeError("预览状态清单格式无效")
    return {k for k in values if isinstance(k, str) and k.startswith("s:")}


def _kinds(coverage, rows, day):
    review = coverage.get("review", {})
    reasons = coverage.get("gapReasons", {})
    if coverage.get("day", day) != day or review.get("day", day) != day:
        return {}
    missing = _symbols(coverage.get("missingSymbols", ()))
    prior = _symbols(review.get("priorCloseOnly", ()))
    empty = _symbols(coverage.get("emptySymbols", ()))
    halted = _symbols(coverage.get("haltedSymbols", ()))
    held = _symbols(reasons.get("identity", ())) | _symbols(coverage.get("identityHolds", ()))
    # A prior-only print can also be a missing bar and a price dispute.
    # Neither a dispute nor an open gap can certify a no-trade session.
    inactive = empty | halted
    ambiguous = (empty & halted) | (inactive & (missing | prior | _symbols(review.get("conflicts", ()))))
    for keys in reasons.values():
        ambiguous.update(inactive & _symbols(keys))
    return {key: kind for kind, group in (("missing", missing - prior), ("prior", prior),
                                          ("empty", empty), ("halted", halted))
            for key in group if key not in rows and key not in held and key not in ambiguous}


def _matches(snapshot, key, kind, days, book, when):
    try:
        current, issue = snapshot.issues[key], book[key]
        if (ids.blocked(book, key, when) or issue.ticker != key or issue.sid != current.sid
                or not isinstance(issue.name, str) or not issue.name.strip()
                or issue.start != current.start or not ids.same_market(issue, current, when)
                or issue.category != current.category):
            return False
        if when == days[-1]:
            item = snapshot.items[key]
            return (issue == current and _listed(snapshot, days, key) and isinstance(issue.sid, str)
                    and item["issueStart"] == issue.start
                    and (kind not in ("empty", "halted") or item["last"] < when))
        # Preserve reviewed renames and the approved ordinary-to-Class A alias.
        return (issue.name == current.name or issue.name == current.quote_alias
                or CLASS.findall(ids.clean(issue.name)) == CLASS.findall(ids.clean(current.name)))
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def collect(snapshot, days, rows, coverage, *, inputs=None):
    """Bind coverage to the frozen listing across every session, including gaps."""
    try:
        if not coverage or len(days) < 2 or not isinstance(rows, dict):
            return {}
        base, day = days[0], days[-1]
        if (snapshot.asof != day or snapshot.directory_day != day
                or snapshot.issue_stamp != ids.stamp(snapshot.dbfile)):
            return {}
        kinds = {k: kind for k, kind in _kinds(coverage, rows, day).items()
                 if k in snapshot.items and k in snapshot.issues}
        if not kinds or list(days) != [d for d, _ in sessions(base, int(day[:4])) if base <= d <= day]:
            return {}
        # One exact directory read per session, regardless of the number of notes.
        for when in days:
            dated, book = inputs.directory(when) if inputs else ids.directory(snapshot.dbfile, when, exact=True)
            if dated != when:
                return {}
            kinds = {k: kind for k, kind in kinds.items() if _matches(snapshot, k, kind, days, book, when)}
            if not kinds:
                return {}
        if snapshot.issue_stamp != ids.stamp(snapshot.dbfile):
            return {}
        return {key: [snapshot.issues[key].sid, kinds[key]] for key in sorted(kinds)}
    except (ArithmeticError, AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError,
            sqlite3.Error) as exc:
        # This optional annotation must never prevent the checked preview from publishing.
        logging.getLogger("daily").warning("当日预览状态不可用 (%s)", type(exc).__name__)
        return {}
