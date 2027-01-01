"""Identify outstanding actions for display only. Never change a preview price or return."""
from collections import Counter
from math import isfinite
import sqlite3

import numpy as np

import daily_store as store
from listing_continuity import SLBT
from price_basis import checked_plan
import security_master as ids
from universe import source_symbol


_ERRORS = (ArithmeticError, AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, sqlite3.Error)


def _candidates(keys, days, book):
    if not book or not book.through:
        return
    for key in keys:
        if not key.startswith("s:"):
            continue
        name = source_symbol(key[2:])
        try:
            if any(day in table.get(name, ()) for table in (book.splits, book.cash) for day in days):
                yield key
        except _ERRORS:
            continue


def _unique(directory, keys):
    counts = Counter(source_symbol(k[2:]) for k in directory)
    return {k: directory[k] for k in keys if k in directory and counts[source_symbol(k[2:])] == 1}


class History:
    """Carry only dated listing checks and independently verified earlier trades."""

    def __init__(self, snapshot, days, rows, book):
        self.editions, self.headers, self.packets = {}, {}, []
        self.keys = set(_candidates(rows, days[1:], book))
        notice = SLBT.effective in days[1:] and SLBT.ticker in snapshot.items
        if notice:
            self.keys.add(SLBT.ticker)
        # A missing or disputed final session must not erase an earlier
        # action. Never use today's bar to establish its price or volume.
        absent = (k for k in snapshot.items if k not in rows)
        for key in _candidates(absent, days[1:-1], book):
            if notice and key == SLBT.ticker:
                continue  # Keep the separately authenticated notice unchanged.
            try:
                item = snapshot.items[key]
                if (item["last"] not in days[-2:] or type(item["count"]) is not int
                        or not item.get("securityId") or not isinstance(item["first"], str)):
                    continue
                count = item["count"] - int(item["last"] == days[-1])
                price = item["prev"] if item["last"] == days[-1] else item["close"]
                if (count >= len(days) - 1 and type(price) in (int, float) and isfinite(price) and price > 0
                        and any(d == days[-2] and c == price for d, c, _ in snapshot.trades[key])):
                    self.headers[key] = item["securityId"], item["first"], count, price
            except _ERRORS:
                continue
        self.keys.update(self.headers)

    def observe(self, day, directory):
        if self.keys:
            self.editions[day] = _unique(directory, self.keys)


def _series(item, days, packets, *, earlier=False):
    """The first prior is the checked positive-trade anchor, not an invented candle."""
    key = item["id"]
    opens, closes = [np.nan], [packets[0][key][3]]
    newer = earlier and item["last"] > days[-1]
    if ((not newer and item["last"] != days[-1]) or type(closes[0]) not in (int, float)
            or not isfinite(closes[0]) or closes[0] <= 0 or item["first"] > days[0]
            or any(days[0] <= d <= days[-1] for field in ("priorCloseDays", "missingTradeDays")
                   for d in item.get(field, ()))):
        return None
    for i, (day, packet) in enumerate(zip(days[1:], packets, strict=True)):
        sid, first, count, prior, o, h, low, c, volume, source = packet[key]
        if (sid != item["securityId"] or first != item["first"] or type(count) is not int or count < 1
                or count + len(packets) - i != item["count"] - int(newer) or prior != closes[-1]
                or not all(type(x) in (int, float) for x in (prior, o, h, low, c))
                or type(volume) is not int or not 0 < volume < 2**53
                or source not in ("tencent_close", "tencent", "marketparquet", "market_history")
                or not store.DailyBar(key, day, o, h, low, c, volume, source).valid()):
            return None
        opens.append(o)
        closes.append(c)
    expected = [item["prev"]] if newer else [item["prev"], item["close"]]
    if closes[-len(expected):] == expected:
        return np.asarray(opens), np.asarray(closes, dtype=float)


def _notice(snapshot, days, editions, prices, book):
    # ECA2026-998 independently documents the 1-for-20 reverse split. The
    # listing decision authenticates the issue even without a Nasdaq move.
    i = days.index(SLBT.effective)
    issue = editions[i][SLBT.ticker]
    key = ("SLBT", SLBT.effective)
    if (days[i-1] != SLBT.observed or editions[i-1][SLBT.ticker].name != SLBT.before
            or (issue.name, issue.cik, issue.exchange_code, issue.category)
            != (SLBT.after, SLBT.cik, SLBT.venue, "equity_candidate")
            or issue.sid != ids.issue_id(SLBT.ticker, SLBT.before, issue.category, SLBT.venue, issue.start)
            or SLBT.ticker not in ids.reviewed_continuity(snapshot.dbfile, days[-1]).get(SLBT.observed, ())):
        return False
    if book and (key in book.adjusted or book.splits.get("SLBT", {}).get(SLBT.effective, 20) != 20
                 or book.ratios.get(key, 20) != 20 or book.segments.get("SLBT")
                 or any(flag["day"] == SLBT.effective or flag.get("severity") == "hold" and
                        flag["day"] <= SLBT.effective < (flag.get("first_safe_date") or "9999-12-31")
                        for flag in book.flags.get("SLBT", ()))):
        return False
    # Use the action plan's fourfold jump guard only as a veto. The notice,
    # not the ratio between quotes, is the evidence for this split.
    if prices is not None:
        opens, closes = prices
        return .25 <= opens[i] / closes[i-1] / 20 <= 4
    trades = {d: (c, o) for d, c, o in getattr(snapshot, "trades", {}).get(SLBT.ticker, ())}
    if SLBT.observed in trades and SLBT.effective in trades:
        return .25 <= trades[SLBT.effective][1] / trades[SLBT.observed][0] / 20 <= 4
    return True


def _events(snapshot, key, days, packets, editions, book, notice, *, earlier=False):
    item, issue = snapshot.items[key], snapshot.issues[key]
    sid, symbol = item["securityId"], key[2:]
    if (not sid or item["id"] != key or item["symbol"] != symbol or item.get("identityIssue")
            or item["name"] != issue.name or item["category"] != ids.trading_category(issue)
            or item["category"] not in ("equity_candidate", "preferred", "etf")
            or item["exchange"] != ids.EXCHANGES[issue.exchange_code] or item.get("issuerCik") != issue.cik
            or not store.valid_identity(key, days[0])
            or any(ed[key].ticker != key or ed[key].sid != sid or ed[key].category != issue.category
                   or not ids.same_market(ed[key], issue, day) or ids.blocked(ed, key, day)
                   for ed, day in zip(editions, days, strict=True))):
        return []
    prices = None
    if earlier:
        days = days[:-1]
    if key in packets[-1]:
        prices = _series(item, days, packets, earlier=earlier)
        if prices is None:
            return []
    elif not notice or any(key in packet for packet in packets[:-1]):
        return []

    if notice:
        if not _notice(snapshot, days, editions, prices, book):
            return []
        # Until this specific split reaches the ledger, its raw price gap
        # would trip the generic plan's jump guard. Do not infer any cash.
        if prices is None or not book or not book.through or SLBT.effective not in book.splits.get(symbol, {}):
            return [[SLBT.effective, "split"]]
    events = set()
    if prices is not None and book and book.through:
        # The preview builder has already verified positive trades on both
        # sides. The plan needs only their presence, not the share counts.
        plan = checked_plan(book, symbol, days, *prices, np.ones(len(days), dtype=bool),
                            snapshot.baseline["s"], issue_start=issue.start)
        # A file can already contain a specific ex-date even while global
        # coverage lags. Generic coverage is neither proof nor a veto.
        if (plan.usable_from > days[0] or plan.warnings or
                any(d != days[-1] or msg != "公司行动清单尚未覆盖当日" for d, msg in plan.issues)):
            return []
        for _, factor, _, kind, day, amount in plan.events:
            if kind == "cash" or (kind == "split" and factor != 1 and amount != 1):
                events.add((day, kind))
    return [list(event) for event in sorted(events)]


def pending(snapshot, before, days, rows, trail, book=None, *, history=None, inputs=None):
    """Return only dated, SID-bound actions beyond the frozen market's last bar."""
    if (len(days) < 2 or days[0] != before["asof"] or days[-1] != snapshot.asof
            or days[-1] != snapshot.directory_day or any(a >= b for a, b in zip(days, days[1:]))
            or [part["day"] for part in trail] != days[1:-1]):
        return {}
    packets = [part["rows"] for part in trail] + [rows]
    earlier = history.packets[-1] if history and history.packets else {}
    candidates = (history.keys.intersection(rows) | earlier.keys() if history
                  else set(_candidates(rows, days[1:], book)))
    notice = SLBT.effective in days[1:] and SLBT.ticker in snapshot.items
    if notice:
        candidates.add(SLBT.ticker)
    if not candidates:
        return {}
    editions = []
    for day in days:
        if day == days[-1]:
            directory = _unique(snapshot.issues, candidates)
        elif history:
            directory = history.editions.get(day, {})
        else:
            dated, directory = inputs.directory(day) if inputs else ids.directory(snapshot.dbfile, day, exact=True)
            if dated != day:
                return {}
            directory = _unique(directory, candidates)
        candidates.intersection_update(directory)
        if not candidates:
            return {}
        editions.append({k: directory[k] for k in candidates})
    result = {}
    for key in sorted(candidates):
        try:
            source = history.packets if key in earlier else packets
            events = _events(snapshot, key, days, source, editions, book, notice and key == SLBT.ticker,
                             earlier=key in earlier)
            if events:
                result[key] = [snapshot.issues[key].sid, events]
        except _ERRORS:
            continue
    return result
