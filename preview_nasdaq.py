"""Optional, unadjusted preview comparisons corroborated by one verified US close."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import json
import logging
import re
import sqlite3

import close_review
from daily_sources import unique_fields
from listing_continuity import AWP, SLBT
import market_cap
from market_sessions import calendar
import preview_precision
import preview_source
import preview_trail
import screen_data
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


def _verified(snapshot, day, base, folder):
    if not (folder / "source.json").is_file():
        return None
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
        return None
    record = market_cap._source_record(folder, day, raw=raw)
    if not record:
        return None
    payload, stamp = record
    captured = datetime.fromisoformat(stamp)
    if captured > market_cap._now() or list(calendar(base, captured)[0]) != [base, day]:
        return None
    return batch, _quotes(payload, day), captured.timestamp()


def _listing(snapshot, key, day, base, sid, name, *, price_only=False):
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
    if price_only:
        # The same dated class can have a verifiable price without being
        # eligible for an ordinary-share market capitalization.
        return (item["symbol"] == key[2:] and item.get("issuerCik") == issue.cik
                and preview_source._same(issue.name, {"name": name}))
    return (market_cap._eligible(item, day) and market_cap._same_listing(issue.name, name)
            and market_cap.CLASS.findall(issue.name.casefold()) == market_cap.CLASS.findall(name.casefold()))


@dataclass(frozen=True)
class Batch:
    verified: dict
    captured: float | None
    pending: dict
    pending_at: float | None
    retained: tuple = ()

    def observations(self):
        return ((self.verified, self.captured), (self.pending, self.pending_at), *self.retained)

    def eligible(self):
        # An unapproved response can veto a provider return but never supply one.
        if not self.pending:
            return self.verified
        keys = ("name", "lastsale", "volume", "netchange", "pctchange")
        return {key: row for key, row in self.verified.items() if key not in self.pending or
                (row and self.pending[key] and all(row.get(f) == self.pending[key].get(f) for f in keys))}


def _observed(snapshot, day, base, *, pending, remember):
    """A retained response may contradict a comparison, but never supply it."""
    folder = market_cap.cache_path(snapshot, day).parent
    saved = folder / "preview-evidence"
    name = "pending-volume.json" if pending else "source.json"
    for location in (folder, saved):
        retained = location == saved
        try:
            if pending:
                result = market_cap._pending_batch(location, day, snapshot.issue_stamp,
                                                   getattr(snapshot, "volume_revision", 0) + 1)
                if not result:
                    continue
                batch, raw = result
                stamp = datetime.fromisoformat(batch["captured"])
                if list(calendar(base, stamp)[0]) != [base, day]:
                    continue
                quotes, captured = _quotes(raw, day), stamp.timestamp()
            else:
                result = _verified(snapshot, day, base, location)
                if not result:
                    continue
                batch, quotes, captured = result
            if retained:
                receipt = batch.pop("previewDigest", None)
                if (batch.get("identityRevision") != str(snapshot.issue_stamp)
                        or receipt != close_review.evidence_digest(batch)):
                    continue
        except _ERRORS:
            continue
        if remember and not retained:
            # Keep one copy per role in the private rotating cache. A malformed
            # response must not displace it or prevent publication of other rows.
            try:
                record = {field: batch[field] for field in
                          ("day", "captured", "verified", "transport", "payload", "sha256", "volumeRevision")
                          if field in batch}
                record["identityRevision"] = str(snapshot.issue_stamp)
                record["previewDigest"] = close_review.evidence_digest(record)
                path = saved / name
                encoded = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
                if not path.is_file() or path.read_bytes() != encoded:
                    screen_data.atomic(path, encoded)
            except _ERRORS as exc:
                logging.getLogger("daily").warning("预览收盘凭据暂未留存 (%s)", type(exc).__name__)
        return quotes, captured, retained
    return {}, None, False


def read_batch(snapshot, day, base, *, remember=False):
    """Only live, authenticated bytes can grant a return or establish a print."""
    try:
        verified, stamp, retained = _observed(snapshot, day, base, pending=False, remember=remember)
        pending, when, _ = _observed(snapshot, day, base, pending=True, remember=remember)
    except _ERRORS:
        return Batch({}, None, {}, None)
    if stamp is not None and when is not None and when < stamp:
        pending, when = {}, None
    if retained:
        return Batch({}, None, pending, when, ((verified, stamp),))
    return Batch(verified, stamp, pending, when)


def checked_change(quote, close, volume):
    """Check the provider's arithmetic. The implied prior still needs independent proof."""
    last, shares = quote["lastsale"], quote["volume"]
    change, percent = quote["netchange"], quote["pctchange"]
    if (not re.fullmatch(r"\$[0-9]{1,10}(?:\.[0-9]{1,6})?", last)
            or not re.fullmatch(r"[1-9][0-9]{0,15}", shares)
            or not _CHANGE.fullmatch(change) or not _PERCENT.fullmatch(percent)
            or not 0 < volume <= int(shares) <= volume + 1):
        return None
    price, delta, pct = Decimal(last[1:]), Decimal(change), Decimal(percent[:-1])
    comparison = price - delta
    if (price <= 0 or price != Decimal(str(close)) or comparison <= 0
            or abs(delta * 100 - comparison * pct) > comparison * Decimal("0.0005")):
        return None
    return comparison, delta, pct


def _move(snapshot, day, base, key, row, review, quote, split, *, price_only=False):
    sid, prior, close, volume = row[0], row[3], row[7], row[8]
    change = checked_change(quote, close, volume)
    if (not change or not 0 < prior <= market_cap.MAX_USD
            or not _listing(snapshot, key, day, base, sid, quote["name"], price_only=price_only)):
        return None
    comparison, delta, pct = change
    factor = 1
    if key == SLBT.ticker and day == SLBT.effective:
        if (not split or comparison == Decimal(str(prior))
                or split(snapshot, day, base, key, row, review, comparison) != 20):
            return None
        factor = 20
    elif comparison != Decimal(str(prior)):
        return None
    return [sid, prior, float(comparison), close, float(delta), float(pct), factor]


def price_moves(snapshot, before, days, packet, review, book, batch, prints, *, supplements=True):
    """Confirm the price comparison separately from the source bar's share count."""
    base, day = days[-2:]
    try:
        if (day != snapshot.asof or day != snapshot.directory_day or base >= day
                or review.get("identity") != snapshot.issue_stamp or not batch.captured):
            return {}
        quotes, rows = batch.eligible(), packet["rows"]
        keys = rows.keys() & quotes.keys()
        for name in ("moves", "preciseMoves", "sourceMoves"):
            keys.difference_update(packet.get(name, ()))
        if not keys:
            return {}
        root = market_cap._root(snapshot)
        receipts = review.get("screenReceipts", {})
        path = close_review.late_path(root, day)
        entries = close_review.late_entries(close_review.read_late(path), day, receipts) if path.is_file() else {}
        exact = preview_precision.matched(snapshot, day, base, rows, review, quotes, keys, root=root,
                                          frozen=before if len(days) == 2 else None, price_only=True,
                                          supplements=supplements)
    except _ERRORS:
        return {}
    result = {}
    for key, (prior, close, volume, source) in exact.items():
        try:
            row, quote = rows[key], quotes[key]
            if (preview_source.different_units(book, key, day, packet)
                    or not any(preview_trail._agrees(prints, day, key, row[0], p, row[8], price_only=True)
                               for p in (row[7], close))):
                continue
            # Match both prices AND the latest market file's own volume to the
            # dated Nasdaq batch. The source row's independent volume is never
            # substituted on the chart or in the strategy inputs.
            market = list(row)
            market[3], market[7], market[8] = prior, close, volume
            move = _move(snapshot, day, base, key, market, review, quote, None, price_only=True)
            if not move:
                continue
            if key in entries and preview_trail.price_objection(entries[key], row[0], close):
                continue
            if key in entries or key in receipts:
                if (key in receipts and (not isinstance(receipts[key], dict) or not receipts[key].get("securityId"))
                        or not close_review.current_observations(
                            {key: (float(close), int(quote["volume"]))}, batch.captured,
                            entries, receipts, lambda _: row[0])):
                    continue
            move[1] = row[3]
            result[key] = [*move, base, source]
        except _ERRORS:
            continue
    return result


def _prior_holds(snapshot, root, base, moves):
    """A confirmed disagreement about the preceding close survives a change of date."""
    review = close_review.current(snapshot, base)
    held = set(review.get("empty", ()))
    held.update(close_review.prior_only(review, items=snapshot.items))
    held.update(close_review.zero_pending(review, items=snapshot.items))
    for key in moves.keys() & close_review.conflicts(review, items=snapshot.items).keys():
        fields = review.get("conflictFields", {}).get(key)
        if not isinstance(fields, list) or not fields or any(f not in ("o", "h", "l", "v") for f in fields):
            held.add(key)
    path = close_review.late_path(root, base)
    if path.is_file():
        try:
            entries = close_review.late_entries(close_review.read_late(path), base, review.get("screenReceipts", {}))
        except _ERRORS as exc:
            # This optional archive cannot turn a failure to read into a
            # market-wide price objection. Keep explicit review holds above.
            logging.getLogger("daily").warning("前日补充收盘证据不可读，保留已核实的直接比较 (%s)", type(exc).__name__)
            return held
        for key in moves.keys() & entries.keys():
            if preview_trail.price_objection(entries[key], moves[key][0], moves[key][1]):
                held.add(key)
    return held


def moves(snapshot, day, base, rows, review, *, split=None, precise=None, frozen=None, batch=None):
    """Return corroborated changes only. Missing evidence never suppresses a source bar."""
    try:
        if (snapshot.asof != day or snapshot.directory_day != day or review.get("identity") != snapshot.issue_stamp
                or base >= day):
            return {}
        if batch is None:
            batch = read_batch(snapshot, day, base)
        quotes, captured = batch.eligible(), batch.captured
        if not quotes:
            return {}
        saved = review.get("screenReceipts", {})
        if not isinstance(saved, dict):
            return {}
        receipts = {k: r for k, r in saved.items() if isinstance(r, dict)}
        rejected = saved.keys() - receipts.keys()
        root = market_cap._root(snapshot)
        path = close_review.late_path(root, day)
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
        if precise is not None:
            unresolved = (rows.keys() & quotes.keys()) - result.keys()
            exact = preview_precision.matched(snapshot, day, base, rows, review, quotes, unresolved,
                                              root=root, frozen=frozen)
            extra = {}
            for key, (prior, price) in exact.items():
                try:
                    # Both independent exact closes must match the Nasdaq
                    # amount and percent. Only the original close is the UI anchor.
                    candidate = list(rows[key])
                    candidate[3], candidate[7] = prior, price
                    move = _move(snapshot, day, base, key, candidate, review, quotes[key], None)
                    if move:
                        move[1] = rows[key][3]
                        extra[key] = move
                        observations[key] = (price, int(quotes[key]["volume"]))
                except _ERRORS:
                    continue
        # A damaged observation must not withdraw every other verified move.
        # The shared archive digest was checked above, before reading its rows.
        fresh = observations.keys() - rejected
        # Chained previews and precise moves check the prior session when
        # reconstructing their raw anchors. Check direct single-day moves too.
        if frozen is not None and result:
            fresh.difference_update(_prior_holds(snapshot, root, base, result))
        for key in fresh & (entries.keys() | receipts.keys()):
            try:
                if key in entries and not isinstance(entries[key], dict):
                    fresh.discard(key)
                    continue
                entry, receipt = entries.get(key), receipts.get(key)
                if ((key in entries and not entry) or (key in receipts and not receipt)
                        or not close_review.current_observations(
                            {key: observations[key]}, captured, {key: entry}, {key: receipt}, lambda k: rows[k][0])):
                    fresh.discard(key)
            except _ERRORS:
                fresh.discard(key)
        if precise is not None:
            precise.update({key: extra[key] for key in extra if key in fresh})
        return {key: result[key] for key in result if key in fresh}
    except _ERRORS:
        return {}
