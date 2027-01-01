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


def _verified(snapshot, day, base, folder, *, raw, identity=None):
    batch = json.loads(raw, object_pairs_hook=unique_fields)
    # Legacy direct downloads may omit revision stamps. Only a bound
    # original can establish a previous price after a directory change.
    revision = getattr(snapshot, "volume_revision", 0)
    cutoff = batch.get("volumeRevision", 0)
    identity = str(snapshot.issue_stamp) if identity is None else identity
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
        # Retained rows can veto a return. Only the active original can supply it.
        return _compatible(self.verified, ((self.pending, self.pending_at), *self.retained), _FIELDS)


_FIELDS = ("name", "lastsale", "volume", "netchange", "pctchange")


def _compatible(rows, observations, fields):
    for other, _ in observations:
        if other:
            rows = {k: r for k, r in rows.items() if k not in other or
                    (r and other[k] and all(r.get(f) == other[k].get(f) for f in fields))}
    return rows


def _batch_file(path, inputs):
    if inputs is not None:
        return inputs.batch(path)
    return path.read_bytes() if path.is_file() else None


def _reading(snapshot, day, base, folder, identity, *, pending, retained, archived=None, inputs=None):
    try:
        if archived is None:
            raw = _batch_file(folder / ("pending-volume.json" if pending else "source.json"), inputs)
            if raw is None:
                return None
            if pending:
                archived = json.loads(raw)
                if not isinstance(archived, dict):
                    return None
        elif not pending:
            raw = json.dumps(archived, allow_nan=False).encode()
        if pending:
            result = market_cap._pending_batch(folder, day, identity, getattr(snapshot, "volume_revision", 0)+1,
                                               batch=archived)
            if not result:
                return None
            batch, raw = result
            stamp = datetime.fromisoformat(batch["captured"])
            if list(calendar(base, stamp)[0]) != [base, day]:
                return None
            quotes, captured = _quotes(raw, day), stamp.timestamp()
        else:
            result = _verified(snapshot, day, base, folder, identity=str(identity), raw=raw)
            if not result:
                return None
            batch, quotes, captured = result
        tied = {}
        if retained:
            receipt = batch.pop("previewDigest", None)
            if (batch.get("identityRevision") != str(identity)
                    or receipt != close_review.evidence_digest(batch)):
                return None
            tied = batch.pop("previewVetoes", {})
            if not isinstance(tied, dict) or any(r is not None and not isinstance(r, dict) for r in tied.values()):
                return None
        return batch, quotes, captured, tied
    except _ERRORS:
        return None


def _vetoes(reading):
    if not reading:
        return ()
    _, quotes, stamp, tied = reading
    return ((quotes, stamp), (tied, stamp)) if tied else ((quotes, stamp),)


def retained_objections(snapshot, day, base, identity, since, *, archived=None, inputs=None):
    """Read only dated, integrity-checked objections for the specified directory revision."""
    folder = market_cap.cache_path(snapshot, day).parent / "preview-evidence"
    found = []
    for pending, name in ((False, "source"), (True, "pending-volume")):
        saved = [None]
        if archived and name in archived:
            saved.append(archived[name])
        for entry in saved:
            reading = _reading(snapshot, day, base, folder, identity, pending=pending, retained=True,
                               archived=entry, inputs=inputs)
            found.extend((rows, at) for rows, at in _vetoes(reading) if at >= since)
    return tuple(found)


def _tie(first, other, tied):
    # Keep the first original intact. One extra veto per symbol is sufficient.
    # Retaining actual fields lets a conflicting return leave the sale alone.
    for key, row in other.items():
        original = first.get(key)
        if key in first and (row == original or row and original and all(
                row.get(f) == original.get(f) for f in _FIELDS)):
            continue
        extra = {f: row.get(f) for f in _FIELDS} if row else None
        if extra and any(v is not None and not isinstance(v, str) for v in extra.values()):
            extra = None
        if tied.setdefault(key, extra) != extra:
            tied[key] = None  # More than two versions at one instant remain ambiguous.


def _observed(snapshot, day, base, *, pending, remember, inputs):
    folder = market_cap.cache_path(snapshot, day).parent
    saved = folder / "preview-evidence"
    name = "pending-volume.json" if pending else "source.json"
    identity = snapshot.issue_stamp
    live = _reading(snapshot, day, base, folder, identity, pending=pending, retained=False, inputs=inputs)
    old = _reading(snapshot, day, base, saved, identity, pending=pending, retained=True, inputs=inputs)
    if not live or old and live[2] < old[2]:
        return live, _vetoes(old)
    same = old and live[2] == old[2]
    if same and old[0]["sha256"] == live[0]["sha256"]:
        return live, _vetoes(old) if old[3] else ()
    batch, rows, _, tied = old if same else live
    if same:
        _tie(rows, live[1], tied)
    if remember:
        try:
            record = {field: batch[field] for field in
                      ("day", "captured", "verified", "transport", "payload", "sha256", "volumeRevision")
                      if field in batch}
            record["identityRevision"] = str(identity)
            if tied:
                record["previewVetoes"] = tied
            record["previewDigest"] = close_review.evidence_digest(record)
            path = saved / name
            encoded = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            previous = _batch_file(path, None)
            if previous != encoded and (inputs is None or previous == inputs.batch(path)):
                screen_data.atomic(path, encoded)
                if inputs is not None:
                    inputs.remembered(path, encoded)
        except _ERRORS as exc:
            logging.getLogger("daily").warning("预览收盘凭据暂未留存 (%s)", type(exc).__name__)
    return live, _vetoes(old) if same else ()


def read_batch(snapshot, day, base, *, remember=False, inputs=None):
    """Only live, authenticated bytes can grant a return or establish a print."""
    try:
        live, held = _observed(snapshot, day, base, pending=False, remember=remember, inputs=inputs)
        proposal, objections = _observed(snapshot, day, base, pending=True, remember=remember, inputs=inputs)
    except _ERRORS:
        return Batch({}, None, {}, None)
    verified, stamp = live[1:3] if live else ({}, None)
    pending, when = objections[0] if objections else proposal[1:3] if proposal else ({}, None)
    latest = held[0][1] if held else stamp
    if latest is not None and when is not None and when < latest:
        pending, when, objections = {}, None, ()
    # Price, name and shares can still match even when the reported
    # return differs. Batch.eligible checks the change fields separately.
    retained = held + objections[1:]
    return Batch(_compatible(verified, retained, _FIELDS[:3]), stamp, pending, when, retained)


def _preceding_source(snapshot, folder, day, latest, inputs):
    """An archive supplies a price only after a validated, explicitly linked rollover."""
    raw = _batch_file(folder / "source.json", inputs)
    if raw is None:
        return None
    active = json.loads(raw, object_pairs_hook=unique_fields)
    proposal = _batch_file(folder / "pending-volume.json", inputs)
    pending = json.loads(proposal, object_pairs_hook=unique_fields) if proposal is not None else {}
    prior = _batch_file(folder / "prior-closing.json", inputs)
    record = market_cap._prior_original(folder, raw=prior) if prior is not None else {}
    if active["day"] == latest:
        if not _verified(snapshot, latest, day, folder, raw=raw):
            return None
        if not record or active.get("priorClosing") != record["digest"]:
            return None
    elif active["day"] != day:
        return None
    if pending.get("day") == latest:
        proposed = market_cap._pending_batch(folder, latest, snapshot.issue_stamp,
                                              getattr(snapshot, "volume_revision", 0) + 1, batch=pending)
        if not proposed or not record or pending.get("priorClosing") != record["digest"]:
            return None
        _quotes(proposed[1], latest)
    elif pending and pending["day"] > day:
        return None
    if record.get("day") == day:
        # Same-day observations can veto even if a later proposal was lost.
        if (record["next"] != latest or active["day"] == day and active != record["source"]
                or pending.get("day") == day and pending != record["pending"]):
            return None
        if active["day"] == latest:
            active = record["source"]
            raw = json.dumps(active, allow_nan=False).encode()
        pending = record["pending"]
    elif active["day"] == latest or pending.get("day") == latest:
        return None
    return active, raw, pending, record.get("objections") if record.get("day") == day else None


def previous_closes(snapshot, days, review, *, inputs=None):
    """Verify the original batch against its own review, not today's directory revision."""
    base, day, latest = days[-3:]
    try:
        identity = review["identity"]
        if type(identity) is not int or identity <= 0:
            return None
        folder = market_cap.cache_path(snapshot, day).parent
        original = _preceding_source(snapshot, folder, day, latest, inputs)
        if not original:
            return None
        source, raw, pending, saved = original
        if source.get("identityRevision") != str(identity) or source["day"] != day:
            return None
        verified = _verified(snapshot, day, base, folder, raw=raw, identity=str(identity))
        if not verified or verified[2] > review["checked"]:
            return None
        _, rows, captured = verified
        objections, stamp = {}, None
        if pending.get("day") == day:
            # Only a strictly older, authenticated proposal can expire.
            revision = getattr(snapshot, "volume_revision", 0) + 1
            proposal = market_cap._pending_batch(folder, day, pending["identityRevision"], revision, batch=pending)
            if not proposal:
                return None
            stamp = datetime.fromisoformat(pending["captured"]).timestamp()
            observed = _quotes(proposal[1], day)
            if stamp >= captured:
                if pending["identityRevision"] != str(identity):
                    return None
                objections = observed
        held = retained_objections(snapshot, day, base, identity, captured, archived=saved, inputs=inputs)
        return Batch(_compatible(rows, held, _FIELDS[:3]), captured, objections, stamp, held)
    except _ERRORS:
        return None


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


def price_moves(snapshot, before, days, packet, review, book, batch, prints, *, supplements=True, inputs=None):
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
        inputs = inputs or preview_trail.Inputs(snapshot)
        entries = inputs.late(root, day, receipts)
        exact = preview_precision.matched(snapshot, day, base, rows, review, quotes, keys, root=root,
                                          frozen=before if len(days) == 2 else None, price_only=True,
                                          supplements=supplements, inputs=inputs)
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
                            entries, receipts, lambda _, sid=row[0]: sid)):
                    continue
            move[1] = row[3]
            result[key] = [*move, base, source]
        except _ERRORS:
            continue
    return result


def _prior_holds(snapshot, root, base, moves, inputs):
    """A confirmed disagreement about the preceding close survives a change of date."""
    review = inputs.review(base)
    held = set(review.get("empty", ()))
    held.update(close_review.prior_only(review, items=snapshot.items))
    held.update(close_review.zero_pending(review, items=snapshot.items))
    for key in moves.keys() & close_review.conflicts(review, items=snapshot.items).keys():
        fields = review.get("conflictFields", {}).get(key)
        if not isinstance(fields, list) or not fields or any(f not in ("o", "h", "l", "v") for f in fields):
            held.add(key)
    path = close_review.late_path(root, base)
    if inputs.available(path):
        try:
            entries = inputs.late(root, base, review.get("screenReceipts", {}))
        except _ERRORS as exc:
            # This optional archive cannot turn a failure to read into a
            # market-wide price objection. Keep explicit review holds above.
            logging.getLogger("daily").warning("前日补充收盘证据不可读，保留已核实的直接比较 (%s)", type(exc).__name__)
            return held
        for key in moves.keys() & entries.keys():
            if preview_trail.price_objection(entries[key], moves[key][0], moves[key][1]):
                held.add(key)
    return held


def moves(snapshot, day, base, rows, review, *, split=None, precise=None, frozen=None, batch=None,
          legacy_cents=False, prints=None, inputs=None):
    """Return corroborated changes only. Missing evidence never suppresses a source bar."""
    try:
        if (snapshot.asof != day or snapshot.directory_day != day or review.get("identity") != snapshot.issue_stamp
                or base >= day):
            return {}
        if batch is None:
            batch = read_batch(snapshot, day, base, inputs=inputs)
        quotes, captured = batch.eligible(), batch.captured
        if not quotes:
            return {}
        saved = review.get("screenReceipts", {})
        if not isinstance(saved, dict):
            return {}
        receipts = {k: r for k, r in saved.items() if isinstance(r, dict)}
        rejected = saved.keys() - receipts.keys()
        root = market_cap._root(snapshot)
        inputs = inputs or preview_trail.Inputs(snapshot)
        entries = inputs.late(root, day, receipts)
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
                                              root=root, frozen=frozen, legacy_cents=legacy_cents, inputs=inputs)
            extra = {}
            for key, (prior, price) in exact.items():
                try:
                    # Both independent exact closes must match the Nasdaq
                    # amount and percent. Only the original close is the UI anchor.
                    candidate = list(rows[key])
                    if (not legacy_cents and prints
                            and not any(preview_trail._agrees(prints, day, key, candidate[0], p,
                                                             candidate[8], price_only=True)
                                        for p in (candidate[7], price))):
                        continue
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
            fresh.difference_update(_prior_holds(snapshot, root, base, result, inputs))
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
