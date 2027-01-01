"""Verified unadjusted sessions over a frozen, authenticated market publication."""
from decimal import Decimal, ROUND_HALF_UP
from functools import partial
import logging
import re
import sqlite3
from typing import NamedTuple

import duckdb

import close_review
import cloud_blocks as blocks
import cta_review
import daily_store as store
from daily_sources import market_file
import gap_reasons
from listing_continuity import CHANGES, SLBT
from market_paths import DATA
from market_sessions import calendar, DELAY
from market_snapshot import encode
import preview_adjustments
import preview_closes
import preview_nasdaq
import preview_notes
import preview_pairs
import preview_source
import preview_trail
from quote_identity import valid_print
from screen_inputs import quality
import security_master as ids


def _when_issued(db, snapshot, prior, base, version, day, review, inputs):
    # Both sessions must have an approved receipt for this exact listing.
    if review.get("step") not in (3, 4):
        return set()
    def confirmed(key, date, limit, details, issue, expected=None):
        stored = db.execute("""SELECT close,volume FROM bars WHERE day=? AND ticker=? AND seq<=?
                               AND source='cta_nyse' AND volume>0""", (date, key, limit)).fetchone()
        return (stored is not None and (expected is None or stored[0] == expected)
                and cta_review.confirmed_when_issued(details.get("cta"), date, key, issue, shares=stored[1]))

    keys = {key for key in cta_review.WI.keys() & prior.keys() & snapshot.issues.keys()
            if confirmed(key, day, snapshot.version, review, snapshot.issues[key])}
    if not keys:
        return set()
    anchor = inputs.review(base, db)
    if anchor.get("step") not in (3, 4):
        return set()
    keys.difference_update(close_review.conflicts(anchor, book=prior), anchor.get("empty", ()))
    return {key for key in keys
            if snapshot.items.get(key, {}).get("prev") is not None
            and confirmed(key, base, version, anchor, prior[key], snapshot.items[key]["prev"])}


def _row(snapshot, bar, prior, base, quotes, when_issued):
    key, day = bar.ticker, bar.day
    item = snapshot.items.get(key)
    if (not item or item["last"] != day or not store.bar_number(item.get("prev"))
            or not item["prev"] or item["count"] < 2
            or item["close"] != bar.close or item.get("identityIssue")
            or not store.valid_identity(key, base) or not bar.valid()):
        return None
    sid, volume = item.get("securityId"), bar.volume
    if key.startswith("s:"):
        if (not sid or key not in snapshot.issues or key not in prior
                or any(base <= d <= day for d in item.get("priorCloseDays", ()))
                or any(base <= d <= day for d in item.get("missingTradeDays", ()))
                or prior[key].sid != sid or snapshot.issues[key].sid != sid
                or ids.blocked(prior, key, base) or ids.blocked(snapshot.issues, key, day)
                or not ids.same_market(prior[key], snapshot.issues[key], base)
                or item.get("exchange") != ids.EXCHANGES[snapshot.issues[key].exchange_code]
                or not 0 < volume < 2**53 or int(volume) != volume):
            return None
        if bar.source == "cta_nyse":
            if key not in when_issued:
                return None
        elif bar.source not in ("tencent_close", "tencent", "marketparquet", "market_history"):
            return None
        trades = snapshot.trades.get(key, ())
        if [(d, c) for d, c, _ in trades] != [(base, item["prev"]), (day, bar.close)]:
            return None
        # A print, when present, may veto a full daily bar, never create one.
        symbol = key[2:]
        if symbol in quotes:
            ref = quotes[symbol]
            if (not valid_print(ref, day) or ref.get("securityId") != sid
                    or quality(ref, bar.close, volume, day)):
                return None
            if bar.source == "cta_nyse" and (ref["volume"] != volume or abs(ref["price"] - bar.close) > .0101):
                return None
        volume = int(volume)
    else:
        previous = snapshot.tails.get(key, ())[:-1]
        last = previous[-1][0] if previous else snapshot.original.get(key, {}).get("last")
        if (last != base or item["category"] != "index" or sid
                or bar.source not in ("cnyes", "cboe", "benjaminpo", "tencent")):
            return None
    # The client must independently match this anchor to its published catalog.
    return [sid, item["first"], item["count"] - 1, item["prev"],
            bar.open, bar.high, bar.low, bar.close, volume, bar.source]


def _split(snapshot, day, base, key, row, review, comparison, *, inputs):
    """Check the dated exchange notice without importing an action into the ledger.

    https://www.nasdaqtrader.com/TraderNews.aspx?id=ECA2026-998
    Both raw market files must agree with the listing's actual traded sessions.
    """
    if (key != SLBT.ticker or (base, day) != (SLBT.observed, SLBT.effective)
            or review.get("step") not in (3, 4) or review.get("market") != "ready"):
        return None
    try:
        current = snapshot.issues[key]
        if (current.status or current.ticker != key or current.sid != row[0]
                or current.name != SLBT.after or current.category != "equity_candidate"
                or current.cik != SLBT.cik or current.exchange_code != SLBT.venue
                or key not in ids.reviewed_continuity(snapshot.dbfile, day).get(base, ())):
            return None
        cache = snapshot.dbfile.parent / "incoming"
        previous, = market_file(cache / (base + ".parquet"), base, [key], read=inputs.market)
        latest, = market_file(cache / (day + ".parquet"), day, [key], read=inputs.market)
        exact = Decimal(str(previous.close))
        if (not previous.volume or not float(previous.volume).is_integer()
                or Decimal(str(row[3])) not in (exact, exact.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
                or comparison != exact * 20
                or list(row[4:9]) != [latest.open, latest.high, latest.low, latest.close, latest.volume]):
            return None
        return 20
    except (OSError, ArithmeticError, ValueError, KeyError, TypeError, sqlite3.Error, duckdb.Error):
        return None


def _dates(base, day, now, before):
    sessions, latest, _ = calendar(base, now)
    days = list(sessions)
    deadlines = before["update"].get("deadlines")
    required = [[d, int((sessions[d] + DELAY).timestamp())] for d in days[1:]]
    if (latest != day or len(days) < 2 or days[0] != base or days[-1] != day
            or not isinstance(deadlines, list) or deadlines[:len(required)] != required
            or (len(deadlines) > len(required) and deadlines[len(required)][1] <= now.timestamp())):
        raise ValueError("收盘预览必须与正式行情后的交易日历逐日一致")
    return days


def _listing_changes(snapshot, days, prior, *, inputs=None):
    """Annotate a frozen catalog only after an effective, proven same-issue change."""
    rules = {r.ticker: r for r in CHANGES if r.effective in days[1:] and r.before != r.after
             and r.ticker in snapshot.issues and r.ticker in snapshot.items}
    if not rules:
        return {}
    try:
        approved = ids.reviewed_continuity(snapshot.dbfile, days[-1])
        for key, rule in list(rules.items()):
            try:
                current, item = snapshot.issues[key], snapshot.items[key]
                listed = (any(key in keys for keys in approved.values())
                          and preview_closes._listed(snapshot, days, key)
                          and item.get("issueStart") == current.start and current.cik == rule.cik)
            except (AttributeError, LookupError, TypeError, ValueError):
                listed = False
            if not listed:
                del rules[key]
        for when in days:
            if not rules:
                return {}
            if when == days[-1]:
                book = snapshot.issues
            elif when == days[-2]:
                book = prior
            else:
                dated, book = inputs.directory(when) if inputs else ids.directory(snapshot.dbfile, when, exact=True)
                if dated != when:
                    return {}
            for key, rule in list(rules.items()):
                current, issue = snapshot.issues[key], book.get(key)
                before = when < rule.effective
                if (not issue or issue.status or issue.ticker != key or issue.sid != current.sid
                        or issue.category != "equity_candidate" or not issue.start == current.start <= when
                        or issue.name != (rule.before if before else rule.after)
                        or issue.exchange_code != (rule.venue if before else rule.destination or rule.venue)
                        or not ids.same_market(issue, current, when)
                        or issue.cik != rule.cik and not (rule.destination and before and issue.cik is None)):
                    del rules[key]
        if ids.stamp(snapshot.dbfile) != snapshot.issue_stamp:
            return {}
        return {key: [snapshot.issues[key].sid, rule.effective, rule.before, ids.EXCHANGES[rule.venue],
                      rule.after, ids.EXCHANGES[rule.destination or rule.venue]]
                for key, rule in sorted(rules.items())}
    except (AttributeError, LookupError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        logging.getLogger("daily").warning("预览证券名称核对不可用 (%s)", type(exc).__name__)
        return {}


def _window(snapshot, status, pending, before, now):
    base, day = before.get("asof"), pending.day
    previous = before.get("closing", {})
    previous_day = previous.get("day", day)
    original = previous.get("baseSource", before.get("source", ""))
    if (not base or before.get("layout") != 2 or not re.fullmatch("[a-f0-9]{40}", original)
            or not base <= pending.through < day or not day == snapshot.asof == status["day"]
            or snapshot.directory_day != day or snapshot.version <= before["version"]
            or previous_day > day or previous.get("version", 0) > snapshot.version
            or previous.get("ledgerThrough", "") > pending.through
            or (previous_day < day and previous.get("version", 0) == snapshot.version)
            or (previous_day == day and previous.get("step", 0) > status["step"])
            or type(status["step"]) is not int or status["step"] not in range(1, 5)):
        raise ValueError("无法将收盘预览与正式行情匹配")
    return _dates(base, day, now, before), original


class _Session(NamedTuple):
    prior: dict
    review: dict
    qualified: set
    today: dict
    rows: dict


def _session(db, inputs, days, before, pending, status, *, when_issued, keep_today):
    """Bind source bars and optional isolated closes to the same review and issue directory."""
    snapshot = inputs.snapshot
    base, anchor, day = days[0], days[-2], days[-1]
    prior_day, prior = inputs.directory(anchor)
    review = inputs.review(day, db)
    if (prior_day != anchor or review.get("step") != status["step"]
            or review.get("checked", 0) < before.get("closing", {}).get("checked", 0)
            or review.get("identity") != snapshot.issue_stamp):
        raise ValueError("预览缺少相邻交易日证券目录或当日核验记录")
    excluded = set(close_review.conflicts(review, items=snapshot.items)) | set(review.get("empty", ()))
    excluded.update(close_review.prior_only(review, items=snapshot.items))
    rows = {}
    today = {}
    checked = db.execute("SELECT max(seq) FROM bars WHERE day=? AND ticker LIKE 's:%'", (day,)).fetchone()[0]
    if checked != review.get("seq"):
        raise ValueError("当日日线已变化，等待重新核验")
    cutoff = before["version"] if anchor == base else snapshot.version
    qualified = _when_issued(db, snapshot, prior, anchor, cutoff, day, review, inputs) if when_issued else set()
    table = store.snapshot_bars(db, snapshot)
    for row in db.execute(f"""SELECT ticker,day,open,high,low,close,volume,source, NOT EXISTS (
                              SELECT 1 FROM bars AS late WHERE late.ticker=b.ticker
                              AND late.day<=? AND late.seq>? AND late.seq<=?)
                            FROM {table} AS b WHERE day=? AND seq>? AND seq<=? ORDER BY ticker""",
                          (base, before["version"], snapshot.version, day, before["version"], snapshot.version)):
        bar = store.DailyBar(*row[:-1])
        if keep_today and bar.ticker.startswith("s:"):
            today[bar.ticker] = bar
        if row[-1] and bar.ticker not in excluded:
            record = _row(snapshot, bar, prior, anchor, pending.quotes, qualified)
            if record:
                rows[bar.ticker] = record
    return _Session(prior, review, qualified, today, rows)


def _history(inputs, days, before, status, rows, book, *, strict_anchor_volume, original_pricing):
    snapshot = inputs.snapshot
    trail = []
    history = None
    if len(days) > 2:
        root = (getattr(snapshot, "data_dir", None) or DATA) / "screening"
        if book is not None and not original_pricing:
            history = preview_adjustments.History(snapshot, days, rows, book)
        rows, trail = preview_trail.reconstruct(
            snapshot, before, days, rows, root=root, history=history, inputs=inputs,
            inactive=set(status.get("haltedSymbols", ())) | set(status.get("emptySymbols", ())),
            strict_anchor_volume=strict_anchor_volume or original_pricing or book is None)
        if ([entry["day"] for entry in trail] != days[1:-1]
                or any(entry["rows"].keys() != rows.keys() for entry in trail)):
            raise ValueError("收盘预览缺少连续的历史日线")
    return rows, trail, history


def _provider_moves(inputs, packet, days, before, pending, review, *, remember_quotes, legacy_cents):
    snapshot, rows = inputs.snapshot, packet["rows"]
    anchor, day = days[-2:]
    batch = preview_nasdaq.read_batch(snapshot, day, anchor, remember=remember_quotes, inputs=inputs)
    try:
        precise = {}
        # Only a single-day comparison uses the frozen publication itself.
        # An intermediate anchor is already projected in this packet's trail.
        verified = preview_nasdaq.moves(snapshot, day, anchor, rows, review, precise=precise,
                                        split=partial(_split, inputs=inputs), inputs=inputs,
                                        frozen=before if anchor == before["asof"] else None, batch=batch,
                                        legacy_cents=legacy_cents, prints=pending.quotes)
    except (OSError, ArithmeticError, ValueError, KeyError, TypeError, sqlite3.Error, duckdb.Error) as exc:
        logging.getLogger("daily").warning("收盘涨跌证据不可用，保留逐股日线 (%s)", type(exc).__name__)
    else:
        if verified:
            packet["moves"] = verified
        if precise:
            packet["preciseMoves"] = precise
    return batch


def _book_moves(inputs, packet, days, before, pending, review, book, history, batch, *, original_pricing):
    snapshot, rows, day = inputs.snapshot, packet["rows"], days[-1]
    if book.through != pending.through:
        raise ValueError("收盘预览期间公司行动版本发生变化")
    adjustments = preview_adjustments.pending(snapshot, before, days, rows, packet.get("trail", []), book,
                                              history=history, inputs=inputs)
    if adjustments:
        packet["pendingAdjustments"] = adjustments
    # A contradictory action plan may not qualify for a badge. Still
    # never compare incompatible share units as an ordinary 1x move.
    for group in ("moves", "preciseMoves"):
        if group in packet:
            for key, move in list(packet[group].items()):
                if move[6] == 1 and preview_source.different_units(book, key, day, packet):
                    del packet[group][key]
            if not packet[group]:
                del packet[group]
    raw = preview_source.comparisons(snapshot, before, days, packet, review, book, batch, pending.quotes,
                                     inputs=inputs)
    if raw:
        packet["sourceMoves"] = raw
    prices = preview_nasdaq.price_moves(snapshot, before, days, packet, review, book, batch, pending.quotes,
                                        supplements=not original_pricing, inputs=inputs)
    if prices:
        packet["priceMoves"] = prices


def _isolated(inputs, packet, days, session, pending, status, book, batch, now, *,
              original_pricing, strict_anchor_volume, pair_supplements):
    """These observations may only supply display prices, never candles or screening inputs."""
    snapshot = inputs.snapshot
    isolated = preview_closes.collect(
        snapshot, days, session.today, packet["rows"], session.prior, session.qualified, session.review,
        pending.quotes, batch, now, coverage=packet.get("coverage"), original_pricing=original_pricing, inputs=inputs)
    if not isolated:
        return
    packet["isolatedCloses"] = isolated
    if len(days) >= 3 and not original_pricing and not strict_anchor_volume:
        pairs = preview_pairs.collect(snapshot, days, packet, session.today, session.prior, status, session.review,
                                      book, batch, now, supplements=pair_supplements, inputs=inputs)
        if pairs:
            packet["isolatedMoves"] = pairs


def _annotations(inputs, packet, days, coverage, prior):
    snapshot, rows = inputs.snapshot, packet["rows"]
    if coverage:
        notes = preview_notes.collect(snapshot, days, rows, coverage, inputs=inputs)
        for key in packet.get("isolatedCloses", ()):
            notes.pop(key, None)
        if notes:
            packet["sessionNotes"] = notes
    changes = _listing_changes(snapshot, days, prior, inputs=inputs)
    if changes:
        packet["listingChanges"] = changes


def build(snapshot, status, pending, before, now, *, moves=True, when_issued=True, book=None,
          original_pricing=False, strict_anchor_volume=False, remember_quotes=False, pair_supplements=True,
          legacy_cents=False):
    """No skipping missing sessions or silently advancing the adjusted market."""
    days, original = _window(snapshot, status, pending, before, now)
    base, day = days[0], days[-1]
    # One retry after a concurrent update. Never publish a mixture of editions.
    for _ in range(2):
        with store.connect(snapshot.dbfile) as db:
            inputs = preview_trail.Inputs(snapshot, db)
            session = _session(db, inputs, days, before, pending, status,
                               when_issued=when_issued, keep_today=moves and book is not None)
            review = session.review
            rows, trail, history = _history(inputs, days, before, status, session.rows, book if moves else None,
                                            strict_anchor_volume=strict_anchor_volume,
                                            original_pricing=original_pricing)
            stocks = sum(key.startswith("s:") for key in rows)
            if not stocks:
                raise ValueError("没有可核实身份并连续成交的股票日线")
            packet = dict(day=day, baseDay=base, baseVersion=before["version"], baseIdentity=before["identity"],
                          version=snapshot.version, rows=rows)
            if trail:
                packet["trail"] = trail
            if moves:
                coverage = gap_reasons.coverage(status)
                if coverage:
                    packet["coverage"] = coverage
                batch = _provider_moves(inputs, packet, days, before, pending, review,
                                        remember_quotes=remember_quotes, legacy_cents=legacy_cents)
                if book is not None:
                    _book_moves(inputs, packet, days, before, pending, review, book, history, batch,
                                original_pricing=original_pricing)
                    _isolated(inputs, packet, days, session, pending, status, book, batch, now,
                              original_pricing=original_pricing, strict_anchor_volume=strict_anchor_volume,
                              pair_supplements=pair_supplements)
                if not original_pricing:
                    _annotations(inputs, packet, days, coverage, session.prior)
            if inputs.stable(db):
                break
    else:
        raise ValueError("预览期间收盘原件或核验记录持续变化")
    payload = blocks.frame({"bars": blocks.pack(encode(packet))})
    summary = dict(day=day, baseDay=base, baseSource=original, step=status["step"],
                   version=snapshot.version, stocks=stocks, indices=len(rows) - stocks,
                   stages=status["stages"], checked=review["checked"],
                   ledgerThrough=pending.through, digest=blocks.digest(payload))
    if trail:
        summary["trail"] = days[1:-1]
    return summary, payload, review
