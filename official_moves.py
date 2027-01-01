"""Display-only source returns across an independently priced, missing prior candle."""
from datetime import datetime, timezone
import json
import sqlite3

import duckdb

import daily_store as store
import intraday
import market_cap
import preview_closes
import preview_nasdaq
import preview_pairs
import preview_trail
import security_master as ids


_UNAVAILABLE = (ArithmeticError, AttributeError, IndexError, KeyError, OSError, RecursionError,
                TypeError, ValueError, sqlite3.Error, duckdb.Error)


def _clear(snapshot, pricing, quotes, key, anchor, day):
    """Never replace an actual price pair or release an adjustment hold."""
    item = snapshot.items[key]
    pair = quotes["quotes"][key]
    if (item["last"] != day or anchor not in item.get("missingTradeDays", ())
            or anchor in item.get("priorCloseDays", ()) or not store.bar_number(pair[1])
            or pair != [day, item["close"], None, None, "比较区间含缺失日线，涨跌待核"]):
        return False
    ledger = pricing.ledger(snapshot, key)
    return (ledger["revision"] == quotes["revision"] and ledger["securityId"] == item["securityId"]
            and ledger["pair"] == pair and ledger["usableFrom"] <= anchor and ledger["earningsFrom"] <= anchor
            and not any(anchor <= d <= day for d, _ in ledger["blocked"])
            and not any(anchor <= event[4] <= day for event in ledger["events"]))


def display(snapshot, pricing, update, quotes, *, now=None):
    """Keep the cached pricing basis independent of optional presentation evidence."""
    moves = collect(snapshot, pricing, update, quotes, now=now)
    return dict(quotes, officialMoves=moves) if moves else quotes


def collect(snapshot, pricing, update, quotes, *, now=None):
    """Recheck both prints on the published basis. Neither candles nor quote pairs are edited."""
    try:
        day = snapshot.asof
        gaps = snapshot.missing_trade_dates
        if (not gaps or day != update["day"] or day != snapshot.directory_day or pricing.error
                or quotes["version"] != snapshot.version or quotes["identityRevision"] != str(snapshot.issue_stamp)
                or quotes["priorRevision"] != snapshot.prior_revision or quotes["revision"] != pricing.generation
                or quotes["through"] != pricing.book.through or quotes["through"] < day):
            return {}
        now = now or datetime.now(timezone.utc)
        days = [d for d, *_ in intraday.schedule(day) if d <= day][-3:]
        if len(days) != 3 or days[-1] != day or not now.tzinfo:
            return {}
        anchor = days[-2]
        keys = [key for key, dates in gaps.items() if anchor in dates]
        if not keys:
            return {}
        dated, prior = ids.directory(snapshot.dbfile, anchor, exact=True)
        if dated != anchor or not prior:
            return {}
        root = market_cap._root(snapshot)
        with store.connect(snapshot.dbfile) as db:
            db.execute("BEGIN")
            _, review, veto = preview_trail._edition(db, snapshot, root, day, now.timestamp(),
                                                     directory=(day, snapshot.issues))
            seq = db.execute("SELECT max(seq) FROM bars WHERE day=? AND ticker LIKE 's:%'", (day,)).fetchone()[0]
            if (review["identity"] != snapshot.issue_stamp or review["seq"] != seq
                    or review.get("day", day) != day or review["step"] != update["step"]):
                return {}
            prints = preview_trail._quotes(db, snapshot, root, day, veto)
            table = store.snapshot_bars(db, snapshot)
            # A late candle supersedes this path even if the caller still holds the old catalog.
            today = {r[0]: store.DailyBar(*r) for r in db.execute(f"""
                SELECT ticker,day,open,high,low,close,volume,source FROM {table} AS b
                WHERE day=? AND seq<=? AND ticker IN (SELECT value FROM json_each(?))
                  AND NOT EXISTS (SELECT 1 FROM bars a WHERE a.ticker=b.ticker AND a.day=?)""",
                (day, snapshot.version, json.dumps(keys), anchor)) if r[0] not in veto}
        if not today:
            return {}
        batch = preview_nasdaq.read_batch(snapshot, day, anchor)
        # Use the same two-source checks and objection history as the preview.
        # Only the dated prior closing batch needs the third calendar date.
        current = preview_closes.collect(snapshot, days[-2:], today, {}, prior, (), review, prints, batch, now)
        if not current:
            return {}
        # There is no frozen prefix to ignore. Check every prior row at the snapshot cutoff.
        packet = dict(rows={}, isolatedCloses=current, baseVersion=0)
        pairs = preview_pairs.collect(snapshot, days, packet, today, prior, update, review, pricing.book, batch, now)
    except _UNAVAILABLE:
        return {}
    result = {}
    for key, pair in pairs.items():
        try:
            if pair[3] == "paired_close" and _clear(snapshot, pricing, quotes, key, anchor, day):
                result[key] = pair
        except _UNAVAILABLE:
            continue
    return result
