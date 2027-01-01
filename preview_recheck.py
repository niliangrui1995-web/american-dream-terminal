"""A prior-session price check, with one deferred retry if the source failed."""
import json
import logging
import sqlite3
from contextlib import closing
from decimal import Decimal
from threading import Event

import duckdb

import close_review
import daily_sources as sources
import daily_store as store
import market_recovery
import preview_nasdaq
import preview_precision
import security_master as ids
from market_sessions import DELAY, calendar, session_close

LOG = logging.getLogger("daily")
_SKIP = (ArithmeticError, AttributeError, IndexError, KeyError, OSError, TypeError, ValueError,
         RecursionError, sqlite3.Error, duckdb.Error, sources.Unavailable)


def _targets(db, snapshot, anchor, day, review, folder, stamp):
    """Use the reported return only to identify a missing observation, never as its proof."""
    batch = preview_nasdaq.read_batch(snapshot, day, anchor)
    if not batch.captured or batch.captured > stamp:
        return {}
    quotes = batch.eligible()
    dated, prior = ids.directory(snapshot.dbfile, anchor, exact=True)
    if dated != anchor:
        return {}
    keys = prior.keys() & quotes.keys() & snapshot.issues.keys() & snapshot.items.keys()
    keys.difference_update(close_review.conflicts(review, items=snapshot.items), review.get("empty", ()))
    keys = preview_precision._unique(prior, preview_precision._unique(snapshot.issues, keys))
    path = folder / (anchor + ".parquet")
    keys.difference_update(b.ticker for b in sources.market_file(path, anchor, keys))
    if not keys:
        return {}
    today = {b.ticker: b for b in sources.market_file(folder / (day + ".parquet"), day, keys)}
    preview_precision._add_missing(db, folder, day, keys, today, review["checked"])
    anchors = preview_precision._anchors(db, snapshot, anchor, None)
    latest = preview_precision._anchors(db, snapshot, day, None)
    result = {}
    for key in sorted(keys & today.keys()):
        try:
            quote, bar, item = quotes[key], today[key], snapshot.items[key]
            sid = item["securityId"]
            if (not quote or not sid or prior[key].sid != sid or ids.blocked(prior, key, anchor)
                    or ids.blocked(snapshot.issues, key, day) or prior[key].category != snapshot.issues[key].category
                    or not ids.same_market(prior[key], snapshot.issues[key], anchor)
                    or [d for d, _, _ in snapshot.trades[key]] != [anchor, day]
                    or any(anchor <= d <= day for field in ("priorCloseDays", "missingTradeDays")
                           for d in item.get(field, ()))):
                continue
            change = preview_nasdaq.checked_change(quote, bar.close, bar.volume)
            if not change or not preview_nasdaq._listing(snapshot, key, day, anchor, sid, quote["name"],
                                                        price_only=True):
                continue
            candidate = change[0]
            a, v, source = anchors[key]
            b, w, other = latest[key]
            if (a != item["prev"] or b != item["close"] or not 0 < v < 2**53 or not 0 < w < 2**53
                    or not preview_precision._supported(a, candidate, source, subdollars=True)
                    or not preview_precision._supported(b, bar.close, other, subdollars=True)
                    or (Decimal(str(a)), b) == (candidate, bar.close)):
                continue
            result[key] = sid, candidate
        except _SKIP:
            continue
    return result


def _next_attempt(db, anchor, day, stamp):
    """Only a later scheduled run can retry. Never spend two calls in one run."""
    mark = "preview_price_attempt:" + day
    outcome = "preview_price_result:" + day
    saved = dict(db.execute("SELECT name,value FROM metadata WHERE name IN (?,?)", (mark, outcome)))
    plan = {"at": stamp, "anchor": anchor, "attempt": 1, "result": "started"}
    if not saved:
        return plan
    if mark not in saved:
        return
    first = int(saved[mark])
    if (str(first) != saved[mark] or stamp - first < 3600
            or not preview_precision.final_window(day, first)):
        return
    # Old jobs saved only a timestamp before I/O. Without previousPrices it
    # proves an attempt, never that the file arrived or contained no prices.
    prior = (json.loads(saved[outcome], object_pairs_hook=sources.unique_fields) if outcome in saved
             else {"at": first, "anchor": anchor, "attempt": 1, "result": "unknown"})
    if (not isinstance(prior, dict) or prior.get("anchor") != anchor
            or type(prior.get("at")) is not int or prior["at"] != first
            or type(prior.get("attempt")) is not int or prior["attempt"] != 1 or "previous" in prior
            or prior.get("result") not in ("unknown", "started", "unavailable", "invalid")
            or type(prior.get("retryAt", 0)) is not int or not 0 <= prior.get("retryAt", 0) <= stamp):
        return
    return dict(plan, attempt=2, previous=prior)


def _save_attempt(db, day, plan):
    db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
               ("preview_price_result:" + day, json.dumps(plan, sort_keys=True)))


def _probe(db, snapshot, anchor, day, stamp, client):
    mark = "preview_price_attempt:" + day
    if db.execute("SELECT 1 FROM metadata WHERE name IN (?,?)", (
            "market_expansion:" + anchor, "market_expansion_attempt:" + anchor)).fetchone():
        return
    plan = _next_attempt(db, anchor, day, stamp)
    if not plan or client.batch_deferred("MarketParquet", None):
        return
    prior, review = (close_review.read(db, d) for d in (anchor, day))
    if (prior.get("market") != "ready" or prior.get("step") not in (3, 4)
            or review.get("step") != 4 or review.get("market") != "ready"
            or "previousPrices" in review or review.get("identity") != snapshot.issue_stamp
            or type(prior["checked"]) is not int or type(review["checked"]) is not int
            or prior["checked"] < (session_close(anchor) + DELAY).timestamp()
            or review["checked"] < (session_close(day) + DELAY).timestamp()
            or review.get("seq") != db.execute(
                "SELECT max(seq) FROM bars WHERE day=? AND ticker LIKE 's:%'", (day,)).fetchone()[0]
            or not 0 < prior["checked"] <= review["checked"] <= stamp):
        return
    folder = client.cache
    paths = [folder / (d + ".parquet") for d in (anchor, day)]
    if not all(path.is_file() for path in paths):
        return
    old, current = map(sources._market_digest, paths)
    targets = _targets(db, snapshot, anchor, day, review, folder, stamp)
    if not targets or snapshot.refreshed() is not snapshot:
        return
    # Persist the reservation before I/O, including a timeout or restart.
    # Keep the timestamp format used to replay accepted older previews.
    reservation = {mark: str(stamp), "preview_price_result:" + day: json.dumps(plan, sort_keys=True)}
    try:
        with market_recovery.reserve(db, client, reservation):
            base, expanded, extra = client.market_expansion(anchor, targets)
    except sources.BatchDeferred:
        return
    except _SKIP as exc:
        plan["result"] = "unavailable" if isinstance(exc, sources.Unavailable) else "invalid"
        if client.retry_at:
            plan["retryAt"] = client.retry_at
        if type(client.last_status) is int:
            plan["http"] = client.last_status
        with db:
            _save_attempt(db, day, plan)
        LOG.warning("%s 上日文件第 %d 次核验未完成 (%s, HTTP %s)", day, plan["attempt"],
                    plan["result"], plan.get("http", "未知"))
        return
    if base != old:
        return
    if not extra:
        with db:
            _save_attempt(db, day, dict(plan, result="unchanged" if base == expanded else "no_match"))
        return
    record = {"day": day, "anchor": anchor, "at": stamp, "base": base, "expanded": expanded, "current": current}
    if extra != sources.recorded_additions(folder, anchor, targets, record):
        return
    selected = {b.ticker: targets[b.ticker][0] for b in extra if b.ticker in targets
                and Decimal(str(b.close)) == targets[b.ticker][1]}
    if ([old, current] != list(map(sources._market_digest, paths))
            or snapshot.refreshed() is not snapshot or prior != close_review.read(db, anchor)
            or review != close_review.read(db, day)
            or not db.execute("SELECT 1 FROM metadata WHERE name=? AND value=?", (mark, str(stamp))).fetchone()
            or db.execute("SELECT 1 FROM metadata WHERE name IN (?,?)",
                          ("market_expansion:" + anchor, "market_expansion_attempt:" + anchor)).fetchone()):
        return
    record["issues"] = selected
    # Bind the proof to today's review only. Do not write a candle, amend an
    # earlier review, or turn the optional file into an input to screening.
    with db:
        _save_attempt(db, day, dict(plan, result="verified" if selected else "no_match"))
        if selected:
            close_review.write(db, day, dict(review, previousPrices=record, checked=stamp))
            return stamp


def previous_prices(snapshot, status, now):
    """Run only while the online job is waiting for the actions ledger."""
    client = None
    try:
        day = status.get("day")
        if (status.get("step") != 4 or not day or snapshot.asof != day or snapshot.directory_day != day
                or status.get("review", {}).get("market") != "ready"):
            return status
        schedule, latest, _ = calendar(snapshot.baseline["s"], now)
        if latest != day or len(schedule) < 2:
            return status
        anchor = list(schedule)[-2]
        stamp = int(now.timestamp())
        if anchor <= snapshot.baseline["s"] or not preview_precision.final_window(day, stamp):
            return status
        with store.writer_lock(snapshot.dbfile) as acquired:
            if not acquired:
                return status
            with store.connect(snapshot.dbfile, write=True) as db, closing(
                    sources.Feeds(Event(), snapshot.dbfile.parent / "incoming")) as client:
                checked = _probe(db, snapshot, anchor, day, stamp, client)
        if checked:
            status = dict(status, review=dict(status["review"], checked=checked))
    except _SKIP as exc:
        LOG.warning("上个交易日市场原价暂不可核实 (%s)，保留已有比较", type(exc).__name__)
    if client is not None and client.attempts and type(status.get("requests")) is int:
        return dict(status, requests=status["requests"] + client.attempts)
    return status
