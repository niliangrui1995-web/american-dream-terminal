"""Display the latest traded close without asserting a continuous price series."""
from collections import Counter
from datetime import datetime
from decimal import Decimal
import json
from math import isfinite
import re
import sqlite3

import close_review
import cta_review
from daily_sources import qq_code
import daily_store as store
import market_cap
from market_sessions import DELAY, ET, session_close
import preview_precision
import preview_source
import preview_trail
from screen_data import valid_print
import security_master as ids
import session_evidence


_INVALID = (ArithmeticError, AttributeError, IndexError, KeyError, OSError, RecursionError,
            TypeError, ValueError, sqlite3.Error)


def _listed(snapshot, days, key):
    item, issue = snapshot.items[key], snapshot.issues[key]
    sid = issue.sid
    return (sid and item["securityId"] == sid and issue.ticker == item["id"] == key
            and item["symbol"] == key[2:] and not item.get("identityIssue") and item["name"] == issue.name
            and item["exchange"] == ids.EXCHANGES[issue.exchange_code]
            and item["category"] == ids.trading_category(issue) and item.get("issuerCik") == issue.cik
            and not ids.blocked(snapshot.issues, key, days[-1]) and store.valid_identity(key, days[0])
            and item["first"] <= days[0])


def _traded(snapshot, days, bar, qualified, quotes, *, previous=False):
    position = -2 if previous else -1
    key, day = bar.ticker, days[position]
    item, sid = snapshot.items[key], snapshot.issues[key].sid
    if (bar.day != day or item["last"] != days[-1] or previous and not store.bar_number(item.get("prev"))
            or any(day in item.get(field, ()) for field in ("priorCloseDays", "missingTradeDays"))
            or not bar.valid() or not 0 < bar.volume < 2**53 or int(bar.volume) != bar.volume
            or item["prev" if previous else "close"] != bar.close or bar.close > market_cap.MAX_USD
            or snapshot.trades[key][position][:2] != (day, bar.close)):
        return False
    if key in cta_review.WI or bar.source == "cta_nyse":
        if bar.source != "cta_nyse" or key not in qualified:
            return False
    elif bar.source not in preview_trail._STOCK:
        return False
    return preview_trail._agrees(quotes, day, key, sid, bar.close, bar.volume, price_only=True)


def _agrees(bar, price, shares):
    # Preserve the actual source price, including a cent-rounded Tencent close.
    return (type(shares) in (float, int) and isfinite(shares) and shares > 0
            and preview_precision._supported(bar.close, price, bar.source, subdollars=True))


def _reviewed(bar, issue, review, conflicts, refs, entries, batch, *, original_pricing=False):
    key, sid = bar.ticker, issue.sid
    if key in entries and preview_trail.price_objection(entries[key], sid, bar.close):
        return False
    tape = review.get("cta", {}).get("regular", {}).get(key)
    if tape and tape.get("securityId") == sid and not _agrees(bar, float(tape["close"]), float(tape["volume"])):
        return False
    dispute = None
    if key in conflicts:
        fields = review.get("conflictFields", {}).get(key)
        if not isinstance(fields, list) or not fields or any(f not in ("o", "h", "l", "v") for f in fields):
            return False
        sources = review.get("sourceFields", {}).get(key, {})
        if any("c" in found for found in sources.values()):
            return False
        dispute = review.get("nasdaqDisputes", {}).get(key)
        if dispute is not None and (not isinstance(dispute, list) or not _agrees(bar, *dispute)):
            return False
        if "v" in fields:
            if "v" in sources.get("nasdaq", ()) and not dispute:
                return False
            # The field name alone cannot distinguish two positive totals from
            # an objection that the security did not trade at all.
            if not dispute or "v" in sources.get("market", ()):
                ref = refs.get(key)
                if not ref or not _agrees(bar, ref.close, ref.volume):
                    return False
    return _nasdaq(bar, issue, review.get("screenReceipts", {}).get(key), dispute, batch,
                   original_pricing=original_pricing)


def _nasdaq(bar, issue, receipt, dispute, batch, *, original_pricing=False):
    """A receipt can settle an exact earlier observation, never overrule newer objections."""
    key, sid = bar.ticker, issue.sid
    since = 0
    settled = True
    if receipt is not None and receipt.get("securityId") in (sid, "", None):
        since = receipt["captured"]
        if type(since) not in (float, int) or not isfinite(since) or since <= 0:
            return False
        settled = (preview_trail.settled(receipt, bar.close, bar.volume)
                   or dispute is not None and receipt.get("quote") == close_review.evidence_digest(dispute))
    # The feed can contradict this sale, never provide it. Net change and
    # percentage concern a different session and have no role in this check.
    for quotes, captured in batch.observations():
        if key not in quotes or captured is None or captured < since:
            continue
        quote = quotes[key]
        if quote is None:
            return False
        if not preview_source._same(issue.name, quote):
            continue
        sale = str(quote.get("lastsale", "")).strip()
        price = market_cap._amount(sale) if sale.startswith("$") else None
        shares = str(quote.get("volume", "")).strip()
        if (price and not preview_precision._supported(bar.close, price, bar.source, subdollars=True,
                                                       original_pricing=original_pricing)
                or re.fullmatch(r"0+(?:\.0+)?", shares)):
            return False
        if not settled and quotes is batch.verified and price and receipt.get("securityId") == sid:
            if re.fullmatch(r"[1-9][0-9]{0,15}", shares):
                observed = {key: (float(price), int(shares))}
                settled = bool(close_review.current_observations(observed, captured, {}, {key: receipt}, lambda _: sid))
    return settled


def _matched_print(day, issue, record, print_, quote, codes, batch, now):
    """Two original sources and the retained check must all identify the same print."""
    key = issue.ticker
    row = batch.verified[key]
    if key in batch.pending and (not batch.pending[key] or not row or any(
            row.get(f) != batch.pending[key].get(f) for f in ("name", "lastsale", "volume"))):
        return None
    if (key in cta_review.WI or not qq_code(key) or codes[qq_code(key)] != 1
            or record.get("daily") == "mismatch" or record.get("quote") == "empty"
            or quote != print_ or not valid_print(print_, day)
            or not 0 < print_["volume"] < 2**53
            or datetime.fromisoformat(print_["time"]).replace(tzinfo=ET) > now
            or not row or not preview_source._same(issue.name, row)
            or not re.fullmatch(r"\$[0-9]{1,10}(?:\.[0-9]{1,6})?", row["lastsale"])
            or not re.fullmatch(r"[1-9][0-9]{0,15}", row["volume"])):
        return None
    price, volume = print_["price"], int(row["volume"])
    # No inferred OHLC or tolerance. The retained check must corroborate
    # this very quote. A generic conflict is safe only if traced to size.
    saved = record["history_close"]
    objections = session_evidence.rejected_conflicts(record.get("quote_rejection"), issue.sid)
    differences = session_evidence.quote_differences(record.get("quote_difference"), issue.sid)
    if "zero_conflict" in objections:
        return None
    if "price_or_size" in objections or differences:
        # A rejected print cannot establish a price. Only an expressly
        # volume-only dispute with the exact same dated receipt is safe.
        if (not differences or not differences <= {"archive_volume", "batch_volume"}
                or record.get("history_exact") != saved):
            return None
    observed = session_evidence.retained_trade(key, day, issue, saved)
    if (not observed or observed != [price, volume] or json.loads(saved)[1] > batch.captured
            or volume >= 2**53 or Decimal(str(price)) != Decimal(row["lastsale"][1:])):
        return None
    return price, volume


def _paired(snapshot, day, coverage, quotes, batch, now):
    """A missing candle can still have two independently authenticated closing prints."""
    try:
        if not coverage or not batch.captured or batch.captured > now.timestamp():
            return {}
        reasons = coverage["gapReasons"]
        keys = set(coverage["missingSymbols"]) & (set(reasons.get("positive", ())) |
                                                   set(reasons.get("conflict", ())))
        keys.difference_update(coverage["haltedSymbols"], coverage["emptySymbols"],
                               coverage["review"]["priorCloseOnly"], coverage["review"]["conflicts"])
        for name, group in reasons.items():
            if name not in ("positive", "conflict"):
                keys.difference_update(group)
        keys.intersection_update("s:" + s for s in quotes)
        # This evidence can only establish a closing price. A pending change
        # to the net return says nothing about that price.
        nasdaq = batch.verified
        keys.intersection_update(nasdaq)
        if not keys:
            return {}
        local = session_evidence.dated_prints(market_cap._root(snapshot), day, snapshot.issues, keys)
        if not local:
            return {}
        codes = Counter(qq_code(k) for k in snapshot.issues)
        checks = {k: {} for k in local}
        with store.connect(snapshot.dbfile) as db:
            for key, source, value in db.execute("""SELECT ticker,source,result FROM checked WHERE day=?
                    AND source IN ('history_close','history_exact','daily','quote',
                                   'quote_rejection','quote_difference')""", (day,)):
                if key in checks:
                    checks[key][source] = value
    except _INVALID:
        return {}
    matches = {}
    for key, print_ in local.items():
        try:
            item = snapshot.items[key]
            if item["last"] >= day or day in item.get("priorCloseDays", ()):
                continue
            match = _matched_print(day, snapshot.issues[key], checks[key], print_, quotes[key[2:]], codes, batch, now)
            if not match:
                continue
            price, volume = match
            expected = "positive" if volume in (print_["volume"], print_["volume"] + 1) else "conflict"
            if [name for name in ("positive", "conflict") if key in reasons.get(name, ())] != [expected]:
                continue
            matches[key] = (price, volume)
        except _INVALID:
            continue
    return matches


def _unopposed(key, sid, pair, batch, entries, review, ref):
    price, _ = pair
    tape = review.get("cta", {}).get("regular", {}).get(key)
    if (tape and tape.get("securityId") == sid
            and (Decimal(str(tape["close"])) != Decimal(str(price)) or not 0 < float(tape["volume"]) < 2**53)):
        return False
    if ref and (ref.close != price or not ref.volume > 0):
        return False
    receipts = review.get("screenReceipts", {})
    for records in (entries, receipts):
        if key in records:
            proof = records[key]
            captured = proof.get("captured")
            if (not proof.get("securityId") or type(captured) not in (int, float) or not 0 < captured < 2**53
                    or records is entries and preview_trail.price_objection(proof, sid, price)):
                return False
    return bool(close_review.current_observations({key: pair}, batch.captured, entries, receipts, lambda _: sid))


def collect(snapshot, days, today, rows, prior, qualified, review, quotes, batch, now, *, coverage=None,
            original_pricing=False):
    """A single day's price is independent of the chart and the previous close."""
    day = days[-1]
    paired = _paired(snapshot, day, coverage, quotes, batch, now)
    keys = (today.keys() | paired.keys()) - rows.keys()
    if not keys:
        return {}
    try:
        checked = review.get("checked")
        if type(checked) is not int or not (session_close(day) + DELAY).timestamp() <= checked <= now.timestamp():
            return {}
        keys.difference_update(review.get("empty", ()), close_review.zero_pending(review, items=snapshot.items),
                               close_review.prior_only(review, items=snapshot.items))
        # No intervening bar is needed. Check the same issue and its market
        # on every date, including an approved transfer across a chart gap.
        for when in days[:-1]:
            dated, book = (when, prior) if when == days[-2] else ids.directory(snapshot.dbfile, when, exact=True)
            if dated != when:
                return {}
            keys = {k for k in keys if k in book and k in snapshot.issues and not ids.blocked(book, k, when)
                    and book[k].ticker == k and book[k].sid == snapshot.issues[k].sid
                    and ids.same_market(book[k], snapshot.issues[k], when)
                    and book[k].category == snapshot.issues[k].category}
            if not keys:
                return {}
        path = close_review.late_path(market_cap._root(snapshot), day)
        entries = (close_review.late_entries(close_review.read_late(path), day, review.get("screenReceipts", {}))
                   if path.is_file() else {})
        conflicts = close_review.conflicts(review, items=snapshot.items)
        fields = review.get("conflictFields", {})
        volumes = {k for k in keys & conflicts.keys() if isinstance(fields.get(k), list) and "v" in fields[k]}
        refs = preview_trail._references(snapshot, day, snapshot.issues, volumes | (keys & paired.keys()))
    except _INVALID:
        return {}
    result = {}
    for key in sorted(keys):
        try:
            if not _listed(snapshot, days, key):
                continue
            if key not in today:
                sid = snapshot.issues[key].sid
                if key not in conflicts and _unopposed(key, sid, paired[key], batch, entries, review, refs.get(key)):
                    result[key] = [sid, day, paired[key][0], "paired_close"]
                continue
            bar = today[key]
            if (_traded(snapshot, days, bar, qualified, quotes)
                    and _reviewed(bar, snapshot.issues[key], review, conflicts, refs, entries, batch,
                                  original_pricing=original_pricing)):
                result[key] = [snapshot.issues[key].sid, day, bar.close, bar.source]
        except _INVALID:
            continue
    return result
