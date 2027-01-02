"""Reconcile no-trade placeholders against an independent, dated closing print."""
from collections import Counter
from datetime import date, timedelta
import logging
from math import isfinite

import close_review
from daily_sources import BatchDeferred, Feeds, Unavailable, qq_code
import daily_store as store
import market_cap
import security_master as identities
import session_evidence


LOG = logging.getLogger(__name__)


def _pending_print(entry, key, day, sid):
    values = entry.get("nasdaq")
    if (entry.get("ticker") == key and entry.get("day") == day and entry.get("securityId") == sid
            and isinstance(values, list) and len(values) == 2
            and type(values[0]) in (int, float) and isfinite(values[0]) and values[0] > 0
            and type(values[1]) is int and values[1] > 0):
        return values
    return None


def _stop_retry(db, day, review):
    """Retain the original zero and Nasdaq receipts for the dated dispute."""
    if review.get("zeroNext"):
        review["zeroNext"] = 0
        close_review.save(db, day, review)


def reconcile(owner, db, day, review, client, stamp, *, limit=None, prepare=None):
    """Called under the daily writer lock. Never promote a volume-only observation."""
    if not day or not owner.base_file or not owner.identities:
        return 0
    base = day == owner.baseline["s"]
    empty = {r[0] for r in db.execute(
        "SELECT ticker FROM checked WHERE day=? AND source='quote' AND result='empty'", (day,))}
    # A halt receipt is subject to the same veto as a zero-volume quote.
    empty.update(session_evidence.confirmed(db, day, owner.identities))
    previous = review.get("zeroPending", {})
    if not base and not empty and not previous:
        return 0
    if limit is None:
        # A one-time import can contain many rounded zeros. Bound recurrent work.
        limit = 256 if base and not previous else 48
    identity = identities.stamp(owner.path)
    dated, book = identities.directory(owner.path, day, exact=True)
    if dated != day or not book:
        return 0
    if "cta" in review and review["cta"].get("day") != day:
        raise ValueError("CTA 日结证据日期与核验交易日不符")
    prior = close_review.prior_only(review, book=book)
    if prior and not base and (empty | previous.keys()) <= prior:
        _stop_retry(db, day, review)
        return 0
    directory = {k: {"name": v.name} for k, v in book.items() if not v.status}
    if prepare and not previous:
        # The first day must have the same evidence as a later retry, even if
        # this is the last checkpoint before the live feed changes date.
        owner.refresh(True)
        prepare()
    quotes = market_cap.cached_closes(owner.path.parent / "market_caps", day, directory)
    if not quotes and not previous:
        return 0
    local = close_review.local_day(owner, db, day)
    # A positive volume corroborates trading but the quoted price can be a
    # prior close. Never promote a cached or raw bar for that exact issue.
    held = {k: previous[k] for k in previous.keys() & prior}
    pending = {}
    codes = Counter(qq_code(k) for k in book)
    keys = empty | (previous.keys() - local.keys())
    if base:
        keys.update(k for k, v in local.items() if v[4] == 0)
    for key in sorted(keys - prior):
        old = previous.get(key)
        if not isinstance(old, dict):
            old = {}
        retry = old.get("retry", 0)
        if type(retry) not in (int, float) or not isfinite(retry):
            # A broken timer cannot vouch for the underlying evidence.
            old = dict(old, retry=0)
        issue = book.get(key)
        if (not issue or identities.blocked(book, key, day)
                or key in local and local[key][4] != 0):
            continue
        # Preserve the dated observation after the one-slot vendor cache rolls.
        ref = quotes.get(key)
        if not ref and key in previous and (not old.get("securityId") or old["securityId"] == issue.sid):
            ref = _pending_print(old, key, day, issue.sid)
            if not ref:
                # Preserve this conflict. A fresh dated print can supersede it.
                pending[key] = old.copy()
                if old.get("retry", 0) <= stamp:
                    LOG.warning("%s %s 零成交回执与证券、日期或价量不符，保留待核", day, key)
                    pending[key]["retry"] = stamp + 86400
                continue
        if ref and ref[1] > 0:
            entry = dict(ticker=key, day=day, securityId=issue.sid, nasdaq=list(ref),
                         original=list(local[key]) if key in local else None)
            if all(old.get(k) == v for k, v in entry.items()):
                entry = old.copy()
            pending[key] = entry
    due = sorted((k for k, e in pending.items() if e.get("retry", 0) <= stamp and market_cap.needs_repair(owner, k)),
                 key=lambda k: (pending[k].get("retry", 0), -pending[k]["nasdaq"][1], k))
    cached = {b.ticker: b for b in close_review.references(
        owner, client, day, set(due), download=False)} if due else {}
    repairs, additions = [], []
    for key in due:
        entry = pending[key]
        current = owner.identities.get(key)
        if (not current or current.sid != entry["securityId"] or current.status
                or (current.cik and book[key].cik and current.cik != book[key].cik)
                or current.start > day or not qq_code(key) or codes[qq_code(key)] != 1):
            entry["retry"] = stamp + 86400
            continue
        rows = [cached[key]] if key in cached and cached[key].volume else []
        source = "marketparquet" if rows else "tencent"
        if not rows:
            if limit <= 0 or "腾讯日线" in client.blocked:
                continue
            try:
                kwargs = {"issue": book[key]} if isinstance(client, Feeds) else {}
                rows = client.kline(key, day, book[key].exchange_code, raw=True, **kwargs)
            except BatchDeferred:
                continue  # Cached market rows for other listings remain usable.
            except (Unavailable, KeyError, TypeError, ValueError, OverflowError, IndexError, AttributeError):
                rows = []
            limit -= 1
        entry["retry"] = stamp + (21600 if rows else 3600)
        if len(rows) != 1:
            continue
        bar = rows[0]
        price, volume = entry["nasdaq"]
        if (bar.ticker != key or bar.day != day or bar.source != source or not bar.valid()
                or bar.volume != volume or abs(bar.close - price) > .0101):
            continue
        if entry["original"] is not None:
            try:
                store.validate_replacement(bar, entry)
            except ValueError:
                continue
            repairs.append((bar, dict(entry, checked=stamp)))
        else:
            additions.append(bar)
        del pending[key]
    if repairs:
        digest = store.file_hash(owner.base_file)
        for _, entry in repairs:
            entry["baseSHA256"] = digest
    if identity != identities.stamp(owner.path):
        raise ValueError("零成交复核期间证券身份已变化，暂停写入")
    n = store.repair_zeroes(db, repairs)
    if additions:
        n += store.append(db, day, additions, {b.ticker for b in additions}, book=book)
    retry = min((max(stamp + 300, e.get("retry", 0)) for k, e in pending.items()
                 if market_cap.needs_repair(owner, k)), default=0)
    pending.update(held)
    if pending != previous or retry != review.get("zeroNext", 0):
        review["zeroPending"] = pending
        review["zeroNext"] = retry
        if "empty" in review:
            review["empty"] = sorted(set(review["empty"]) - pending.keys())
        close_review.save(db, day, review)
    return n


def retry_previous(owner, db, latest, client, stamp):
    """Keep retrying dated conflicts after the live close rolls to a new day."""
    cutoff = (date.fromisoformat(latest) - timedelta(days=30)).isoformat()
    days = db.execute("""SELECT substr(name,7) FROM metadata WHERE name>=? AND name<?
                         AND value LIKE '%"zeroPending"%' ORDER BY name""",
                      ("close:" + cutoff, "close:" + latest)).fetchall()
    for (day,) in days:
        review = close_review.read(db, day)
        pending = review.get("zeroPending")
        if not pending or not any(market_cap.needs_repair(owner, k) for k in pending):
            continue
        if pending.keys() <= close_review.prior_only(review):
            # Normally the dated receipts agree and the timer is already off.
            # Check the original edition after an interruption or for legacy
            # receipts without IDs. Today's issuer may be a different one.
            items = {k: e for k, e in pending.items() if isinstance(e, dict)}
            if not review.get("zeroNext") and pending.keys() <= close_review.prior_only(review, items=items):
                continue
            dated, book = identities.directory(owner.path, day, exact=True)
            if dated == day and pending.keys() <= close_review.prior_only(review, book=book):
                _stop_retry(db, day, review)
                continue
        if review.get("zeroNext", 0) > stamp:
            continue
        count = reconcile(owner, db, day, review, client, stamp, limit=48)
        if count:
            owner.review_day(db, day, review.get("step", 0), review, stamp, False, None, client)
        # Bound the background pass to one prior session per update.
        return count
    return 0
