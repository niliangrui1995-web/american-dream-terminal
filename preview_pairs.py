"""Display a dated pair of closes without extending an incomplete candle history."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import sqlite3
from typing import NamedTuple

import close_review
import cta_review
import daily_store as store
from daily_sources import qq_code
import market_cap
import preview_closes
import preview_nasdaq
import preview_precision
import preview_source
import preview_trail
import security_master as ids
import session_evidence
from universe import source_symbol


_INVALID = (ArithmeticError, AttributeError, IndexError, KeyError, OSError, RecursionError, TypeError, ValueError)


def _records(db, root, day, review, keys, inputs):
    entries = inputs.late(root, day, review.get("screenReceipts", {}))
    checks = {}
    for key, field, value in db.execute("""
            SELECT ticker,source,result FROM checked WHERE day=?
            AND source IN ('history_close','history_exact','quote_rejection','quote_difference',
                           'quote','daily','daily_difference')""", (day,)):
        if key in keys:
            checks.setdefault(key, {})[field] = value
    return entries, checks


def _dated_quotes(review, issue, batch):
    key = issue.ticker
    receipt = review.get("screenReceipts", {}).get(key)
    since = receipt["captured"] if receipt and receipt.get("securityId") == issue.sid else 0
    for quotes, captured in batch.observations():
        if key in quotes and captured is not None and captured >= since:
            quote = quotes[key]
            if preview_source._same(issue.name, quote):
                yield quote


def _checked_price(bar, issue, review, records, refs, batch, now, *, supplement=()):
    """A retained objection only applies to the observed day and listing."""
    key, day, sid = bar.ticker, bar.day, issue.sid
    entries, checks = records
    if not preview_trail.tape_agrees(review, day, key, sid, bar.close):
        return None
    for evidence in (entries, review.get("screenReceipts", {})):
        if key not in evidence:
            continue
        proof = evidence[key]
        if not isinstance(proof.get("securityId"), str) or not proof["securityId"]:
            return None
        if proof["securityId"] != sid:
            continue
        stamp = proof.get("captured")
        if (type(stamp) not in (int, float) or not 0 < stamp <= now.timestamp()
                or not market_cap._fetch_window(datetime.fromtimestamp(stamp, timezone.utc), day)):
            return None
        if evidence is entries:
            if preview_trail.price_objection(proof, sid, bar.close):
                return None
            for field in ("c", "v"):
                if field in proof:
                    pair = proof[field]
                    if (not isinstance(pair, list) or len(pair) != 2
                            or not all(store.bar_number(x) and x > 0 for x in pair)
                            or field == "v" and not all(int(x) == x < 2**53 for x in pair)):
                        return None
    saved = checks.get(key, {})
    objections = session_evidence.rejected_conflicts(saved.get("quote_rejection"), sid)
    differences = session_evidence.quote_differences(saved.get("quote_difference"), sid)
    if ("zero_conflict" in objections or "price_or_size" in objections and not differences
            or differences - {"archive_volume", "batch_volume"}):
        return None
    # The independent price may have more decimal places than Tencent's
    # actual print. It can veto the direction, never replace either print.
    raw = Decimal(str(bar.close))
    observations = []
    if key in refs:
        observations.append((refs[key].close, refs[key].volume))
    if key in review.get("nasdaqDisputes", {}):
        owner = review.get("conflictIds", {}).get(key)
        if not owner:
            return None
        if owner == sid:
            observations.append(review["nasdaqDisputes"][key])
    retained = session_evidence.retained_trade(key, day, issue, saved.get("history_close"))
    if retained:
        observations.append(retained)
    finer = set()
    for price, volume in observations:
        if (not preview_closes._agrees(bar, price, volume)
                or not 0 < volume < 2**53 or int(volume) != volume):
            return None
        finer.add(Decimal(str(price)))
    for quote in _dated_quotes(review, issue, batch):
        sale = str(quote.get("lastsale", "")).strip()
        price = market_cap._amount(sale) if sale.startswith("$") else None
        if price:
            finer.add(price)
    finer.discard(raw)
    if len(finer) > 1 or len(supplement) > 1:
        return None
    # Keep the original direction check as well. A new observation may
    # contradict the pair but must never resolve an earlier objection.
    original = next(iter(finer), raw)
    for price in supplement:
        if not preview_precision._supported(bar.close, price, bar.source, subdollars=True):
            return None
        finer.add(Decimal(str(price)))
    finer.discard(raw)
    return (original, next(iter(finer), raw)) if len(finer) <= 1 else None


def _comparable(book, packet, issue, prior, latest, review, batch, market):
    """The latest sale was checked separately. A provider can still dispute its return."""
    key, day = latest.ticker, latest.day
    symbol = source_symbol(key[2:])
    if (preview_source.different_units(book, key, day, packet)
            or book.splits.get(symbol, {}).get(day, 1) != 1
            or book.ratios.get((symbol, day), 1) != 1
            or any((start <= prior.day <= end) != (start <= day <= end)
                   for start, end, *_ in book.segments.get(key[2:], ()))):
        return False
    for quote in _dated_quotes(review, issue, batch):
        # Only the independent market records may explain a discrepancy in
        # precision. Never infer a comparison price from the net change.
        if (preview_source._different(quote, prior.close, latest.close)
                and preview_source._different(quote, *market)):
            return False
    return True


class VerifiedClose(NamedTuple):
    """A sale without a candle. Never synthesize its other daily fields."""
    ticker: str
    day: str
    close: float
    source: str = "paired_close"


def _previous_prints(snapshot, root, days, keys, prior, checked, records, prints, refs, now, inputs):
    """A historical missing candle may have a separately verified, reproducible price."""
    day = days[-2]
    entries, checks = records
    try:
        candidates = {key for key in keys & checks.keys()
                      if "history_close" in checks[key] and day in snapshot.items[key].get("missingTradeDays", ())
                      and day not in snapshot.items[key].get("priorCloseDays", ())}
        candidates.difference_update(close_review.conflicts(checked, book=prior), checked.get("empty", ()))
        candidates.difference_update(close_review.prior_only(checked, book=prior))
        if not candidates:
            return {}, None
        batch = preview_nasdaq.previous_closes(snapshot, days, checked, inputs=inputs)
        if not batch or not batch.captured or batch.captured > now.timestamp():
            return {}, None
        unique = preview_precision._unique(prior, candidates) & preview_precision._unique(snapshot.issues, candidates)
        codes = Counter(qq_code(k) for k in prior)
        names = Counter(ids.clean(issue.name) for issue in prior.values())
        local = session_evidence.dated_prints(root, day, prior, unique)
    except _INVALID:
        return {}, None
    matched = {}
    for key, sale in local.items():
        try:
            issue, record = prior[key], checks[key]
            if (names[ids.clean(issue.name)] != 1 or not store.valid_identity(key, day)
                    or json.loads(record["history_close"])[1] != batch.captured
                    or record.get("daily") not in (None, "absent", "close_conflict")
                    or record.get("quote") not in (None, "absent", "mismatch")
                    or "daily_difference" in record):
                continue
            pair = preview_closes._matched_print(day, issue, record, sale, prints.get(key[2:]), codes, batch, now)
            if pair and preview_closes._unopposed(key, issue.sid, pair, batch, entries, checked, refs.get(key)):
                matched[key] = VerifiedClose(key, day, pair[0])
        except _INVALID:
            continue
    return matched, batch


def _supplement_prior(db, snapshot, day, prior, keys, refs, cutoff, *, inputs=None, observations=None):
    """Corroborate a saved Nasdaq price on a volume-only hold, never replace an original row."""
    missing = keys - refs.keys()
    if not missing:
        return
    checked = inputs.review(day, db) if inputs else close_review.read(db, day)
    candidates = missing & checked.get("nasdaqDisputes", {}).keys() & checked.get("conflicts", {}).keys()
    unique = preview_precision._unique(prior, missing) & preview_precision._unique(snapshot.issues, missing)
    prices = {}
    for key in unique & candidates:
        try:
            sid = prior[key].sid
            if snapshot.issues[key].sid == sid:
                exact = preview_trail._volume_price(checked, key, sid, cutoff)
                if exact is not None:
                    prices[key] = exact
        except _INVALID:
            continue
    extra = {}
    preview_precision._add_missing(db, snapshot.dbfile.parent / "incoming", day, unique, extra, cutoff,
                                   observations=observations)
    for key in prices.keys() & extra.keys():
        bar = extra[key]
        # Apply the same rounding of consolidated shares as the precise
        # comparison. Neither share count is copied into the daily series.
        if bar.close == prices[key] and bar.volume <= checked["nasdaqDisputes"][key][1] <= bar.volume + 1:
            refs[key] = bar


def collect(snapshot, days, packet, today, prior, status, review, book, batch, now, *, supplements=True,
            inputs=None):
    """Return only display evidence for two real post-publication sessions."""
    if len(days) < 3 or not book or not book.through:
        return {}
    anchor, day = days[-2:]
    try:
        isolated = packet["isolatedCloses"]
        keys = (isolated.keys() & today.keys()) - packet["rows"].keys() - cta_review.WI.keys()
        report = status.get("review") or {}
        if status.get("directoryDay", day) != day or report.get("day", day) != day:
            return {}
        for field in ("missingSymbols", "haltedSymbols", "emptySymbols", "identityHolds"):
            keys.difference_update(status.get(field, ()))
        for field in ("priorCloseOnly", "zeroPending"):
            keys.difference_update(report.get(field, ()))
        for field in ("prior", "identity", "zero"):
            keys.difference_update(status.get("gapReasons", {}).get(field, ()))
        keys.difference_update(set(report.get("conflicts", ())) - review.get("conflicts", {}).keys())
        if not keys:
            return {}
        root = market_cap._root(snapshot)
        inputs = inputs or preview_trail.Inputs(snapshot)
        refs = preview_trail._references(snapshot, anchor, prior, keys, inputs)
        previous_prices, current_prices = {}, {}
        with store.connect(snapshot.dbfile) as db:
            db.execute("BEGIN")
            if supplements:
                _supplement_prior(db, snapshot, anchor, prior, keys, refs, review["checked"],
                                  observations=previous_prices, inputs=inputs)
            dated, checked, veto = preview_trail._edition(
                db, snapshot, root, anchor, review["checked"], price_only=True, market=refs,
                directory=(anchor, prior), inputs=inputs)
            prints = preview_trail._quotes(db, snapshot, root, anchor, veto, inputs=inputs)
            keys.difference_update(veto)
            for when, directory in ((anchor, dated), (day, snapshot.issues)):
                keys.difference_update(session_evidence.confirmed(db, when, directory, strict=True))
            if not keys:
                return {}
            table = store.snapshot_bars(db, snapshot)
            bars = {r[1]: (r[0], store.DailyBar(*r[1:])) for r in db.execute(f"""
                SELECT seq,ticker,day,open,high,low,close,volume,source FROM {table}
                WHERE day=? AND seq>? AND seq<=?""", (anchor, packet["baseVersion"], snapshot.version))
                    if r[1] in keys}
            old_records = _records(db, root, anchor, checked, keys, inputs)
            records = _records(db, root, day, review, keys, inputs)
            current_refs = preview_trail._references(snapshot, day, snapshot.issues, keys, inputs)
            if supplements:
                missing = preview_precision._unique(snapshot.issues, keys - current_refs.keys())
                preview_precision._add_missing(db, snapshot.dbfile.parent / "incoming", day, missing, {},
                                               review["checked"], observations=current_prices)
        # A rotating cache may already contain today's book. A missing older
        # batch cannot replace a signed dispute or establish yesterday's close.
        earlier = preview_nasdaq.read_batch(snapshot, anchor, days[-3], inputs=inputs)
        conflicts = close_review.conflicts(checked, book=dated)
        paired, original = ({}, None)
        if supplements and keys - bars.keys():
            paired, original = _previous_prints(snapshot, root, days, keys - bars.keys(), dated, checked,
                                                old_records, prints, refs, now, inputs)
    except (*_INVALID, sqlite3.Error) as exc:
        logging.getLogger("daily").warning("独立收盘比较依据不可用，保留单日价格 (%s)", type(exc).__name__)
        return {}
    result = {}
    for key in sorted(bars.keys() | paired.keys()):
        try:
            latest, previous, issue = today[key], dated[key], snapshot.issues[key]
            sid = issue.sid
            if (not sid or previous.ticker != key or ids.blocked(dated, key, anchor)
                    or previous.sid != sid or previous.category != issue.category
                    or not ids.same_market(previous, issue, anchor)
                    or isolated[key] != [sid, day, latest.close, latest.source]
                    or latest.source == "cta_nyse"):
                continue
            if key in paired:
                old, proof = paired[key], original
            else:
                seq, old = bars[key]
                if not preview_closes._traded(snapshot, days, old, (), prints, previous=True):
                    continue
                quote = prints.get(key[2:])
                if seq > checked["seq"] and not preview_trail._corroborated(
                        old, quote if quote and quote.get("securityId") == sid else None, refs.get(key)):
                    continue
                if not preview_closes._reviewed(old, previous, checked, conflicts, refs, old_records[0], earlier):
                    continue
                proof = earlier
            first = _checked_price(old, previous, checked, old_records, refs, proof, now,
                                   supplement=previous_prices.get(key, ()))
            last = _checked_price(latest, issue, review, records, current_refs, batch, now,
                                  supplement=current_prices.get(key, ()))
            if first is None or last is None or any(
                    (a < b) != (old.close < latest.close) or (a > b) != (old.close > latest.close)
                    for a, b in zip(first, last)):
                continue
            market = refs.get(key, old).close, current_refs.get(key, latest).close
            if not _comparable(book, packet, issue, old, latest, review, batch, market):
                continue
            result[key] = [sid, anchor, old.close, old.source, day, latest.close, latest.source]
        except _INVALID:
            continue
    return result
