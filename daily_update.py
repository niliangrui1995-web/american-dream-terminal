"""Post-close updates owned by the running local terminal, with restart catch-up."""

import csv
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import logging
from math import isfinite
import sqlite3
import threading
import time

import duckdb

import close_review
import cta_review
import gap_reasons
import late_print
import market_cap
import market_late
import market_recovery
from daily_sources import (CBOE, CNYES, KAGGLE, ET, BatchDeferred, Feeds, Paused, Unavailable,
                           fetch_ciks, mh_code, qq_code)
import daily_store as store
from listing_history import LISTINGS
from market_sessions import DELAY, calendar, session_close, session_hours, sessions as sessions
import security_master as identities
import session_evidence
import volume_review
import zero_review

UTC = timezone.utc
LOG = logging.getLogger("daily")
RETRIES = (20 * 60, 45 * 60, 90 * 60, 3 * 3600, 6 * 3600, 12 * 3600, 24 * 3600)
DAILY_BACKOFF = 6 * 3600
RECHECK = ("absent", "mismatch", "invalid", "close_conflict")
ISSUES = (Unavailable, KeyError, ValueError, TypeError, IndexError, OverflowError, duckdb.Error)
INDIVIDUAL_FEEDS = {"收盘报价", "个股日线"}
INDEX_FEEDS = {"指数日线", "备用指数", "Cboe", "Kaggle"}


def recovery_start(stamp):
    return (datetime.fromtimestamp(stamp, ET).date() - timedelta(days=30)).isoformat()


def scattered_gaps(count, stocks):
    # Same boundary used to retain the retry budget for a broad outage.
    return 0 < count <= max(1, stocks // 3) and count < stocks


def checkpoints(first, now, last_close, next_due):
    opening = next(opening for _, opening, close in session_hours(first, now.astimezone(ET).year)
                   if close + DELAY == next_due)
    return close_review.timetable(last_close, opening)


def metadata(db, name, default=""):
    row = db.execute("SELECT value FROM metadata WHERE name=?", (name,)).fetchone()
    return row[0] if row else default


def remember(db, name, value):
    with db:
        db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (name, str(value)))


def priority_stock(owner, key, *, issue=None):
    # The screen also admits ordinary issuers with an ambiguous description.
    issue = issue or getattr(owner, "identities", {}).get(key)
    category = identities.trading_category(issue) if issue else owner.directory[key]["category"]
    return category in ("equity_candidate", "other")


def _gap_message(day, missing, empty, held, disputed):
    if not day:
        message = "尚无已收盘交易日"
    elif missing:
        message = f"{len(missing):,} 个标的暂无有效日线"
    elif empty:
        message = "已核对可用日线"
    else:
        message = "日线已更新至最近收盘"
    if held:
        message += f" · 其中 {len(held):,} 个证券身份待核实，已暂停写入"
    if disputed:
        message += f" · 零成交待核 {len(disputed):,} 个"
    return message


def recheck_absences(snapshot, status, root):
    """The screen can archive a trade after report(), even in an offline migration."""
    day = status.get("day")
    empty, halted = set(status.get("emptySymbols", ())), set(status.get("haltedSymbols", ()))
    groups = status.get("gapReasons")
    open_keys = set(status.get("missingSymbols", ())) if groups is not None else set()
    if not (empty or halted or open_keys) or not day or day != snapshot.directory_day:
        return status
    if empty or halted:
        prints = session_evidence.dated_prints(root, day, snapshot.issues, empty | halted | open_keys)
    else:
        prints = gap_reasons.dated_receipts(root, day, snapshot.issues, open_keys)
    traded = {k for k, row in prints.items() if row["volume"] > 0}
    partial = set()
    if groups is not None and (open_keys or traded or empty or halted):
        # The archive may now corroborate, contradict or supersede a retained
        # Nasdaq close. Use the same reasons online and on a cold restart.
        try:
            with store.connect(snapshot.dbfile) as db:
                traded.update(session_evidence.retained_trades(db, day, snapshot.issues, empty | halted))
                if empty or halted:
                    partial = session_evidence.quantity_objections(db, day, snapshot.issues, empty | halted)
                reasons = gap_reasons.from_status(db, dict(status, missingSymbols=open_keys | traded | partial),
                                                   snapshot.issues, root, prints=prints)
        except sqlite3.Error:
            LOG.warning("%s 缺项原因复核暂不可用，保留原有分组", day)
            reasons = gap_reasons.refresh(groups, open_keys | traded, traded)
            if partial - traded:
                reasons = dict(reasons, invalid=sorted(set(reasons.get("invalid", ())) | (partial - traded)))
        status = dict(status, gapReasons=reasons)
    disputed = (traded | partial) & (empty | halted)
    if not disputed:
        return status
    # Reopen only disputed absences. There is still no bar. Do not change the
    # run timestamp, retry budget, coverage, or any other updater diagnostics.
    missing = sorted(set(status["missingSymbols"]) | disputed)
    empty -= disputed
    message = _gap_message(day, missing, empty, status.get("identityHolds"),
                           (status.get("review") or {}).get("zeroPending"))
    return dict(status, emptySymbols=sorted(empty), empty=len(empty), haltedSymbols=sorted(halted - disputed),
                missingSymbols=missing, missing=len(missing), message=message,
                phase="partial" if status["phase"] == "current" else status["phase"])


@lru_cache(maxsize=64)
def history_release(day):
    # https://getmarkethistory.com/docs/guides/historical-stock-market-data/
    # This is a retry hint, never a reason to accept a different session.
    midnight = datetime.fromisoformat(day).replace(tzinfo=UTC)
    return int((midnight + timedelta(days=1, hours=12)).timestamp())


class SessionPlan:
    """Delivery receipts for one session. Never use 'latest day' as a global success marker."""

    def __init__(self, owner, db, day, close, now, previous, *, checkpoint=False, finalizing=False,
                 resume_stocks=False):
        self.db = db
        self.owner = owner
        self.day, self.close, self.now = day, close, now
        self.age = (now - close).total_seconds()
        self.stamp = int(now.timestamp())
        self.attempt = (previous["attempts"] if previous else 0) + 1
        self.issues = set()
        self.index_checks = {}
        self.added = 0
        self.checkpoint = checkpoint
        self.finalizing = finalizing
        self.resume_stocks = resume_stocks
        self.references = []
        self.universe = owner.universe
        self.missing = owner.gaps(db, day)
        absences = session_evidence.absences(
            db, day, owner.identities, root=owner.data_root / "screening")
        self.halted = absences.halted & self.missing
        self.prior_only = absences.prior_only
        # Keep the original receipt for independent zero-volume review.
        # A later positive close still reopens the retry and reporting path.
        self.disputed_empty = (absences.bound_empty - absences.empty) & self.missing
        self.checked = {
            (r["ticker"], r["source"]): (r["result"], r["retry"])
            for r in db.execute("SELECT * FROM checked WHERE day=?", (day,))
        }
        empty = {k for (k, source), (result, _) in self.checked.items()
                 if source == "quote" and result == "empty"}
        for key in empty - absences.bound_empty:
            # Retry this listing immediately. The previous issuer's zero
            # is not a conflicting observation of the current security.
            self.checked[key, "quote"] = ("unbound", 0)

    def unfinished_batch(self, key):
        # A transport outage before the first dated response is not evidence
        # about today's cap. Resume that batch, even for yesterday's small caps.
        return (key.startswith("s:") and self.owner.identity_day == self.day
                and (key, "quote") not in self.checked
                and self.checked.get((key, "quote_problem"), ("",))[0] in ("blocked", "failed"))

    def want(self, source, kind="s"):
        def due(key):
            # Keep initial whole-market collection intact so a crossing can
            # be discovered. Only targeted follow-ups spend the repair budget.
            discovery = source == "quote" and (self.attempt == 1 or self.resume_stocks or self.unfinished_batch(key))
            if not discovery and not market_cap.needs_repair(self.owner, key):
                return False
            if key in self.disputed_empty:
                return source == "quote" and self.checkpoint
            result, retry = self.checked.get((key, source), ("", 0))
            return retry <= self.stamp or (self.checkpoint and result in RECHECK)

        return {key for key in self.missing - self.halted - self.prior_only
                if key[0] == kind and due(key) and not self.owner.blocked(key, self.day)}

    def equity_candidate(self, key):
        return priority_stock(self.owner, key)

    def priority_gap(self, key):
        return (self.finalizing and market_cap.needs_repair(self.owner, key)
                and key not in self.halted and key not in self.prior_only
                and not self.owner.blocked(key, self.day) and
                (key.startswith("i:") or self.equity_candidate(key))
                and (key in self.disputed_empty or self.checked.get((key, "quote"), ("",))[0] != "empty"))

    def quote_retry(self):
        return 3600 if self.age < 8 * 3600 else 12 * 3600

    def record(self, keys, source, result, seconds, *, refusals=None, differences=None):
        keys = set(keys) & self.missing
        if source == "quote":
            keys -= self.disputed_empty
        receipts = []
        for k in keys:
            value, retry = result, seconds
            if source == "quote" and result != "mismatch":
                # An incomplete reply cannot resolve contradictory trades.
                # Keep the dispute on the quote schedule, even after a zero.
                prior = self.checked.get((k, "quote_rejection"))
                issue = self.owner.identities.get(k)
                if prior and issue and issue.sid and session_evidence.rejected_conflicts(prior[0], issue.sid):
                    value, retry = "mismatch", min(seconds, self.quote_retry())
            if value in RECHECK and self.priority_gap(k):
                retry = min(retry, 1800)
            receipts.append((self.day, k, source, value, self.stamp + retry))
        # No price or volume is retained from a rejected line. Preserve a
        # same-issue contradiction across a restart or a later wrong symbol.
        details = []
        for day, k, _, _, _ in receipts if refusals else ():
            item = self.owner.identities.get(k)
            if not item or not item.sid or not refusals.get(k):
                continue
            reasons = set(refusals[k])
            previous = self.checked.get((k, "quote_rejection"), ("",))[0]
            prior = session_evidence.rejected_conflicts(previous, item.sid)
            reasons.update(prior)
            details.append((day, k, "quote_rejection", json.dumps([item.sid, sorted(reasons)]), 0))
            if "price_or_size" in refusals[k]:
                # Retain earlier price objections across restarts. A legacy
                # unsplit disagreement is not proof of a volume-only change.
                fields = set((differences or {}).get(k) or {"unclassified"})
                if "price_or_size" in prior:
                    raw = self.checked.get((k, "quote_difference"), ("",))[0]
                    fields.update(session_evidence.quote_differences(raw, item.sid) or {"unclassified"})
                details.append((day, k, "quote_difference", json.dumps([item.sid, sorted(fields)]), 0))
        if source == "daily" and result == "mismatch" and differences:
            for day, k, _, _, _ in receipts:
                issue = self.owner.identities.get(k)
                if not issue or not issue.sid or not differences.get(k):
                    continue
                fields = set(differences[k])
                if self.checked.get((k, "daily"), ("",))[0] == "mismatch":
                    raw = self.checked.get((k, "daily_difference"), ("",))[0]
                    fields.update(session_evidence.daily_differences(raw, issue.sid) or {"unclassified"})
                details.append((day, k, "daily_difference", json.dumps([issue.sid, sorted(fields)]), 0))
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO checked VALUES(?,?,?,?,?)",
                receipts,
            )
            if details:
                self.db.executemany("INSERT OR REPLACE INTO checked VALUES(?,?,?,?,?)", details)
            if source == "quote" and result != "mismatch":
                stale = [(d, k) for d, k, _, value, _ in receipts
                         if value != "mismatch" and (k, "quote_rejection") in self.checked]
                self.db.executemany("DELETE FROM checked WHERE day=? AND ticker=? "
                                    "AND source IN ('quote_rejection','quote_difference')", stale)
                for _, k in stale:
                    del self.checked[k, "quote_rejection"]
                    self.checked.pop((k, "quote_difference"), None)
            if source == "quote" and result == "empty":
                # The companion uses the same key, expiry and transaction. A
                # real bar clears both rows through the existing receipt cleanup.
                self.db.executemany("INSERT OR REPLACE INTO checked VALUES(?,?,'quote_sid',?,?)",
                                    [(d, k, getattr(self.owner.identities.get(k), "sid", ""), at)
                                     for d, k, _, value, at in receipts if value == "empty"])
        for _, k, tag, reason, _ in details:
            self.checked[k, tag] = reason, 0
        for _, k, _, value, at in receipts:
            self.checked[k, source] = value, at
            if source == "quote" and value == "empty":
                self.checked[k, "quote_sid"] = getattr(self.owner.identities.get(k), "sid", ""), at

    def save(self, rows, *, before_commit=None):
        return self._append((r for r in rows if r.ticker not in self.prior_only), before_commit)

    def _append(self, rows, before_commit):
        n = store.append(self.db, self.day,
                         (r for r in rows if r.ticker not in self.disputed_empty
                          and not self.owner.blocked(r.ticker, self.day)
                          and (r.volume is None or r.volume > 0)), self.missing,
                         book=self.owner.identities, before_commit=before_commit)
        self.added += n
        if n:
            self.owner.show(added=self.owner.info["added"] + n)
            self.owner.refresh()
        return n

    def failed(self, name, exc):
        if name not in self.issues:
            LOG.warning("%s %s %s", self.day, name, type(exc).__name__)
        self.issues.add(name)

    def feed_problem(self, keys, source, issue=None):
        # Diagnostic markers never supersede an existing zero, disagreement
        # or retry timer. Remove them after a successful response for that key.
        marker = source + "_problem"
        if issue:
            self.record(keys, marker, issue, 0)
            return
        stale = [key for key in keys if (key, marker) in self.checked]
        if stale:
            with self.db:
                self.db.executemany("DELETE FROM checked WHERE day=? AND ticker=? AND source=?",
                                    [(self.day, key, marker) for key in stale])
            for key in stale:
                del self.checked[key, marker]

    def request_order(self, keys, source):
        order = sorted(keys)
        problems = {k: self.checked.get((k, source + "_problem"), ("",))[0] for k in order}
        if source == "quote" and not any(p in ("failed", "blocked") for p in problems.values()):
            # Leave the original full-market batches intact.
            return order
        company, other = [], []
        for key in order:
            (company if self.equity_candidate(key) else other).append(key)
        # Never rotate one class of security behind an entire unrelated class.
        # An older installation has only the first cursor. Ignore stale hints
        # when a receipt is cooling down, a different source filled the gap, or
        # the request was actually sent.
        name = f"resume:{source}:{self.day}"
        if "blocked" in problems.values():
            hints = metadata(self.db, name), metadata(self.db, name + ":second")
            for group in (company, other):
                blocked = [k for k in group if problems[k] == "blocked"]
                if blocked:
                    first = next((k for k in hints if k in blocked), blocked[0])
                    start = group.index(first)
                    group[:] = group[start:] + group[:start]
        if (company and other and not self.checkpoint
                and any(p in ("failed", "blocked") for p in problems.values())
                and metadata(self.db, name + ":turn") == "other"):
            return other + company
        return company + other

    def defer(self, keys, source, *, first, limited):
        # A checkpoint starts with companies. On regular retries a persistently
        # bad prefix must not monopolize the first available request. A provider
        # cooldown or a local skip is not a turn, even across restarts.
        if first and (keys or limited):
            name = f"resume:{source}:{self.day}"
            head = keys[0] if keys else ""
            second = ""
            if head:
                priority = self.equity_candidate(head)
                second = next((k for k in keys if self.equity_candidate(k) != priority), "")
            with self.db:
                self.db.executemany("INSERT OR REPLACE INTO metadata VALUES(?,?)", [
                    (name, head), (name + ":second", second),
                    (name + ":turn", "other" if self.equity_candidate(first) else "company"),
                ])
        if keys:
            self.feed_problem(keys, source, "blocked")
            self.issues.add("收盘报价" if source == "quote" else "个股日线")

    def stocks(self, client, latest, *, audit=False, next_check=None):
        targets = self.want("quote")
        cached = (self.day > self.owner.baseline["s"] and bool(self.missing & self.universe["s"])
                  and (client.cache / (self.day + ".parquet")).is_file())
        if not targets and not audit and not cached:
            return
        eligible = {k for k in self.universe["s"] if not self.owner.blocked(k, self.day)
                    and self.owner.first_seen.get(k, "") <= self.day}
        # A successful file can predate a reviewed identity or a newly listed
        # symbol. Reuse the full mapping, even during a quote retry cooldown.
        request_file = audit or (targets == eligible and (self.attempt == 1 or self.resume_stocks))
        if eligible and (request_file or cached):
            try:
                self.references = market_recovery.primary_references(
                    self, client, eligible, latest,
                    download=request_file and self.day > self.owner.baseline["s"])
                if self.references:
                    market_recovery.save_primary(self, self.references, latest, cached=cached)
            except ISSUES + (OSError,) as exc:
                self.failed("市场日文件", exc)
        if self.day != latest:
            return
        pending = self.request_order(self.want("quote"), "quote")
        if not pending:
            return
        # Verify the full directory, including symbols outside this request.
        # Two distinct securities can share a vendor code across batch boundaries.
        stamp = identities.stamp(self.owner.path)
        book = self.owner.identities
        if self.owner.full_directory:
            dated, book = identities.directory(self.owner.path, self.day, exact=True)
            if dated != self.day or self.owner.identity_day != self.day or stamp != identities.stamp(self.owner.path):
                self.failed("收盘证券目录", ValueError())
                return
        codes = Counter(qq_code(k) for k in self.universe["s"] | book.keys())
        options = {}
        if isinstance(client, Feeds):
            options["archived"] = session_evidence.dated_prints(
                self.owner.data_root / "screening", self.day, book, pending)
        deferred, problems = [], []
        first = None
        initial = client.attempts if isinstance(client, Feeds) else None

        def record_problem(start, keys, batch=None):
            if not isinstance(client, Feeds):
                return
            info = client.request_info("腾讯收盘") if batch is None else client.request_info()
            if info["kind"] == "ok":
                info["kind"] = "validation"
            # Counts are for the attempted slice, not the subsequently
            # published gap list. Never log response text, URLs or prices.
            problems.append(dict(info, offset=start, count=len(keys),
                                 mapped=sum(bool(qq_code(k)) for k in (batch or ()))))

        for i in range(0, len(pending), 75):
            keys = pending[i : i + 75]
            if "腾讯收盘" in client.blocked:
                record_problem(i, pending[i:])
                deferred.extend(pending[i:])
                break
            batch = {}
            try:
                batch = {key: book.get(key) for key in keys if codes[qq_code(key)] == 1 and
                         (not self.owner.full_directory or
                          (not identities.blocked(book, key, self.day)
                           and book.get(key) == self.owner.identities.get(key)))}
                if isinstance(client, Feeds):
                    held = {k for k, issue in batch.items() if issue and issue.sid
                            and self.checked.get((k, "quote_positive"), ("",))[0] == issue.sid}
                    options["veto_zero"] = held.copy()
                rows, empty = client.quotes(batch, self.close, **options) if batch else ([], set())
                if stamp != identities.stamp(self.owner.path):
                    raise ValueError("收盘复核期间证券身份已变化")
                self.feed_problem(batch, "quote")
                self.save(rows)
                if isinstance(client, Feeds):
                    # Persist only a dated SID, never an unverified price or
                    # quantity. A real bar clears it with all gap receipts.
                    fresh = (options["veto_zero"] - held - self.disputed_empty) & self.missing
                    if fresh:
                        with self.db:
                            self.db.executemany("INSERT OR REPLACE INTO checked VALUES(?,?,'quote_positive',?,0)",
                                                [(self.day, k, batch[k].sid) for k in fresh])
                            # If interrupted before recording the next retry,
                            # the prior zero must no longer certify absence.
                            self.db.executemany("DELETE FROM checked WHERE day=? AND ticker=? "
                                                "AND source='quote' AND result='empty'",
                                                [(self.day, k) for k in fresh])
                        for k in fresh:
                            self.checked[k, "quote_positive"] = batch[k].sid, 0
                            if self.checked.get((k, "quote"), ("",))[0] == "empty":
                                del self.checked[k, "quote"]
                self.record(empty, "quote", "empty", 6 * 3600 if self.age < 10 * 3600 else 30 * 86400)
                unresolved = (set(keys) & self.missing) - empty
                retry = self.quote_retry()
                rejected = (unresolved - batch.keys()) | (unresolved & getattr(client, "rejected_quotes", set()))
                # No answer for this date can only defer an existing, paired
                # receipt. Never bind an old unverified zero to today's issuer.
                retained = set()
                if isinstance(client, Feeds):
                    incomplete = unresolved - rejected - client.unanswered_quotes
                    if incomplete:
                        self.feed_problem(incomplete, "quote", "invalid")
                    for k in ((unresolved & client.unanswered_quotes) | rejected) & batch.keys():
                        result, at = self.checked.get((k, "quote"), ("", 0))
                        if result == "mismatch":
                            rejected.add(k)
                        elif (result == "empty" and batch[k] and batch[k].sid
                              and self.checked.get((k, "quote_sid")) == (batch[k].sid, at)
                              and (k not in rejected or
                                   session_evidence.refused_prints(client, k, batch[k], self.day) == [])):
                            # A different exchange gave no new evidence for this listing.
                            rejected.discard(k)
                            retained.add(k)
                if retained:
                    # An unanswered call is not a new zero. Keep the next
                    # scheduled opportunity to receive a real correction.
                    delay = min(retry, next_check - self.stamp) if next_check else retry
                    self.record(retained, "quote", "empty", delay)
                self.record(rejected, "quote", "mismatch", retry, refusals=getattr(client, "refusals", None),
                            differences=getattr(client, "quote_differences", None))
                self.record(unresolved - rejected - retained, "quote", "absent", retry)
            except BatchDeferred:
                record_problem(i, keys, batch)
                deferred.extend(keys)
            except ISSUES as exc:
                record_problem(i, keys, batch)
                self.feed_problem(keys, "quote", "failed" if isinstance(exc, Unavailable) else "invalid")
                self.failed("收盘报价", exc)
            finally:
                if first is None and initial is not None and client.attempts > initial:
                    first = next((key for key in batch if qq_code(key)), None)
        self.defer(deferred, "quote", first=first, limited="腾讯收盘" in client.blocked)
        if problems:
            summary = dict(stamp=self.stamp, targets=len(pending), failures=problems)
            remember(self.db, "quote_problems:" + self.day, json.dumps(summary, separators=(",", ":")))
            LOG.info("%s 收盘报价 · 失败请求 %d · 延后标的 %d · 原因 %s", self.day,
                     sum(p["sent"] for p in problems), len(deferred),
                     sorted({(p["kind"], p["http"] or 0) for p in problems}))

    def late_candidates(self, latest):
        """Allow one earlier retry for partial closes as the provider rolls to historical bars."""
        if (self.day != latest or not 6 * 3600 <= self.age < 9 * 3600
                or self.owner.identity_day != self.day or self.checkpoint):
            return set()
        # Restrict the extra look to an absence recorded before close + 6h.
        # Any new negative receipt will already be outside this window.
        cutoff = int(self.close.timestamp()) + 6 * 3600
        return {k for (k, source), (result, retry) in self.checked.items()
                if source == "daily" and result in ("absent", "invalid") and k in self.missing
                and market_cap.needs_repair(self.owner, k)
                and self.stamp < retry < cutoff + DAILY_BACKOFF
                and self.checked.get((k, "late_daily"), ("", 0))[1] <= self.stamp
                and self.checked.get((k, "quote"), ("",))[0] in ("absent", "mismatch", "unbound")
                and k not in self.halted and not self.owner.blocked(k, self.day)}

    def _hold_daily(self, client, key, previous, refreshed):
        """An unrelated venue cannot confirm a trade or clear a real objection."""
        if key in refreshed:
            # A new positive print already agreed with the same dated archive.
            return False
        issue = self.owner.identities.get(key)
        raw = self.checked.get((key, "quote_rejection"), ("",))[0]
        if issue and issue.sid and raw and session_evidence.rejected_conflicts(raw, issue.sid):
            return True
        if previous != "close_conflict":
            return False
        # Older versions used close_conflict even for the wrong exchange.
        # Require fresh, fully parseable evidence that *every* refusal was
        # for a different venue. The daily response must prove its own ID.
        if (not isinstance(client, Feeds) or self.day != self.owner.identity_day
                or not issue or not issue.sid or client.refusals.get(key) != {"market"}
                or self.checked.get((key, "quote_positive"), (None,))[0] == issue.sid):
            return True
        return session_evidence.refused_prints(client, key, issue, self.day) != []

    def stock_history(self, client, latest, *, late_only=False, expected=None):
        # Older sessions require explicitly dated bars. No prior day may stand in for this day.
        if self.day == latest and self.age < 2 * 3600:
            return
        keys = set() if late_only else self.want("daily")
        late = self.late_candidates(latest)
        if not keys and not late:
            return
        refreshed, daily_ranges = set(), {}
        try:
            prints, disputes = session_evidence.recovery_prints(
                self.owner, client, self.day, self.owner.identities, keys | late, refreshed=refreshed,
                daily_ranges=daily_ranges)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            if self.day == latest:
                raise
            self.failed("历史收盘凭据", exc)
            return
        keys.update(k for k in late & prints.keys() if prints[k]["volume"] > 0)
        historical = keys & self.owner.identities.keys() if self.day != latest else set()
        if historical and expected is None:
            # A rollover can have one last ordinary sweep before runs.retry
            # clears. Retain available evidence before the rolling file changes.
            guarded = self.owner.past_checks(self.db, self.day, historical, prints=prints)
            keys.difference_update(historical - guarded.keys())
        pending_rows = {}
        eligible = []
        for key in keys:
            if expected is not None and prints.get(key) != expected:
                continue
            if self.checked.get((key, "quote"), ("", 0))[0] == "empty":
                continue
            if (
                self.day == latest
                and (key, "quote") not in self.checked
                and "收盘报价" not in self.issues
            ):
                continue
            eligible.append(key)
        eligible = self.request_order(eligible, "daily")
        deferred = []
        stamp = identities.stamp(self.owner.path)
        codes = Counter(qq_code(k) for k in self.universe["s"] | self.owner.identities.keys())
        first = None
        initial = client.attempts if isinstance(client, Feeds) else None
        for pos, key in enumerate(eligible):
            if "腾讯日线" in client.blocked:
                deferred.extend(eligible[pos:])
                break
            try:
                previous = self.checked.get((key, "daily"), ("",))[0]
                collision = qq_code(key) and codes[qq_code(key)] != 1
                if collision or key in disputes or self._hold_daily(client, key, previous, refreshed):
                    # A disagreement between closing prints can clear on a
                    # later pass. Never downgrade an actual daily mismatch.
                    result = "mismatch" if collision or previous == "mismatch" else "close_conflict"
                    self.record([key], "daily", result, DAILY_BACKOFF)
                    continue
                # A transfer keeps the SID and changes the vendor suffix.
                # past_checks verifies the original directory for this day.
                issue = identities.listing_at(self.owner.identities.get(key), self.day)
                venue = issue.exchange_code if issue else self.owner.directory[key]["exchange_code"]
                kwargs = {"issue": issue} if issue and isinstance(client, Feeds) else {}
                rows = client.kline(key, self.day, venue, **kwargs)
                if stamp != identities.stamp(self.owner.path):
                    self.failed("个股日线", ValueError("个股日线复核期间证券身份已变化"))
                    break
                if rows and (len(rows) != 1 or rows[0].ticker != key or rows[0].day != self.day
                             or not rows[0].valid()):
                    raise ValueError("个股日线与请求的证券或日期不符")
                self.feed_problem([key], "daily")
                # A zero-volume placeholder is neither a trade nor proof of
                # an empty session. Allow the other sources to check it.
                if previous == "mismatch" and (key not in prints or not rows or not rows[0].volume):
                    self.record([key], "daily", "mismatch", DAILY_BACKOFF)
                elif not rows and isinstance(client, Feeds) and (key, self.day) in client.rejected_daily:
                    self.record([key], "daily", "invalid", DAILY_BACKOFF)
                elif not rows or rows[0].volume == 0:
                    self.record([key], "daily", "absent", DAILY_BACKOFF if self.age < 10 * 3600 else 7 * 86400)
                elif fields := session_evidence.compare_daily(rows[0], prints.get(key), daily_ranges.get(key)):
                    self.record([key], "daily", "mismatch", DAILY_BACKOFF, differences={key: fields})
                elif key in historical:
                    pending_rows[key] = rows[0]
                else:
                    self.save(rows)
            except BatchDeferred:
                deferred.append(key)
            except ISSUES as exc:
                self.feed_problem([key], "daily", "failed" if isinstance(exc, Unavailable) else "invalid")
                if key in late or expected is not None:
                    # Do not replace the original absence with a network error
                    # or let frequent background ticks repeatedly hit the source.
                    self.record([key], "late_daily", "failed", DAILY_BACKOFF)
                self.failed("个股日线", exc)
            finally:
                if first is None and initial is not None and client.attempts > initial:
                    first = key
        self.defer(deferred, "daily", first=first, limited="腾讯日线" in client.blocked)
        if pending_rows:
            # Recheck once per batch, not once per symbol. An ordinary active
            # sweep may lack an archived print, so compare the actual bar too.
            checks = self.owner.past_checks(self.db, self.day, pending_rows, stopped=expected is not None)
            if stamp != identities.stamp(self.owner.path):
                self.failed("个股日线", ValueError("历史日线核对期间证券身份已变化"))
                return
            accepted = []
            for key, (trade, ref) in checks.items():
                bar = pending_rows[key]
                if trade == prints.get(key) and not close_review.nasdaq_fields(bar.close, bar.volume, ref):
                    accepted.append(bar)
            if accepted:
                self.save(accepted)
            if expected is not None and not accepted:
                self.record(pending_rows, "late_daily", "failed", DAILY_BACKOFF)
                self.failed("个股日线", ValueError("历史日线复核期间收盘凭据已变化"))

    def index_result(self, key, provider, error=None):
        # Track only calls actually made. An alternative may still fill
        # this exact key, even if another independent index remains absent.
        failures = self.index_checks.setdefault(key, set())
        if error is not None:
            failures.add(provider)
            LOG.warning("%s %s %s %s", self.day, provider, key, type(error).__name__)

    def indices(self, client):
        for key in sorted(self.want("index", "i")):
            symbol = key[2:]
            if symbol not in CNYES:
                continue
            try:
                rows = client.cnyes(key, self.day)
            except ISSUES as exc:
                self.index_result(key, "指数日线", exc)
            else:
                self.save(rows)
                self.index_result(key, "指数日线")
            if key in self.missing and symbol in ("SPX", "IXIC", "DJI", "NBI", "NDX"):
                try:
                    rows = client.kline(key, self.day)
                except ISSUES as exc:
                    self.index_result(key, "备用指数", exc)
                else:
                    self.save(rows)
                    self.index_result(key, "备用指数")

    def finish(self, *, deferred=None):
        # Store the final outcome per index only after all providers ran.
        # The marker is diagnostic. The normal session retry controls timing.
        checked = self.index_checks.keys() & self.missing
        failed = {key for key in checked if self.index_checks[key]}
        for key in failed:
            self.issues.update(self.index_checks[key])
        if failed:
            self.feed_problem(failed, "index", "failed")
        if checked - failed:
            self.feed_problem(checked - failed, "index", "absent")
        # CTA and zero-volume reviews can invalidate a no-trade receipt
        # between plan construction and this pass's summary.
        empty, halted = session_evidence.no_trade(
            self.db, self.day, self.owner.identities, root=self.owner.data_root / "screening")
        no_trade = len((empty | halted) & self.missing)
        count = len(self.missing) - no_trade
        follow_up = {k for k in self.missing if market_cap.needs_repair(self.owner, k)
                     or (self.attempt < 8 and self.unfinished_batch(k))}
        if deferred:
            # Completing the stock half of a blocked pass is not a new index
            # attempt. Preserve the other half's errors and retry deadline.
            self.attempt = deferred["attempts"]
            self.issues.update(INDEX_FEEDS.intersection(deferred["message"].split("、")))
        message = "、".join(sorted(self.issues)) if follow_up - empty - halted else ""
        retry = None
        if follow_up:
            delay = RETRIES[min(self.attempt - 1, len(RETRIES) - 1)]
            # Keep retrying transport failures. Illiquid instruments may never trade.
            if self.attempt < 8 or message or len(follow_up - empty - halted) > max(1, len(self.universe["s"]) // 3):
                retry = self.stamp + delay
            # Do not let a long weekend exhaust retries before late stock/index
            # prints arrive. The next close restores the historical backoff.
            if any(self.priority_gap(k) for k in follow_up):
                retry = self.stamp + min(1800, delay)
            if deferred and deferred["retry"]:
                retry = min(retry or deferred["retry"], deferred["retry"])
        with self.db:
            if self.resume_stocks:
                self.db.execute("DELETE FROM metadata WHERE name='directory_pending' AND value=?", (self.day,))
            self.db.execute(
                "INSERT OR REPLACE INTO runs VALUES(?,?,?,?,?,?)",
                (self.day, self.attempt, self.stamp, retry, message, self.added),
            )
        LOG.info(
            "%s 新增 %d 条，未取得 %d，源报无成交 %d，异常 %s",
            self.day,
            self.added,
            count,
            no_trade,
            message or "无",
        )


def _save_index_rows(plans, key, source, rows):
    by_day = {}
    for bar in rows:
        by_day.setdefault(bar.day, []).append(bar)
    for day, plan in plans.items():
        plan.save(by_day.get(day, []))
        plan.index_result(key, source)


def index_files(plans, client, db, latest):
    """Coalesce multiple offline days into one tail request per missing index."""
    for key in sorted(set().union(*(p.want("index", "i") for p in plans))):
        symbol = key[2:]
        todo = {p.day: p for p in plans if key in p.missing}
        if symbol in CBOE:
            try:
                tag_name = "etag:" + key
                rows, tag = client.cboe(
                    key, {d: p.close for d, p in todo.items()}, latest, metadata(db, tag_name)
                )
            except ISSUES as exc:
                for p in todo.values():
                    p.index_result(key, "Cboe", exc)
            else:
                _save_index_rows(todo, key, "Cboe", rows)
                if tag:
                    remember(db, tag_name, tag)
        todo = {d: p for d, p in todo.items() if key in p.missing}
        if todo and symbol in KAGGLE:
            try:
                rows = client.kaggle(key, set(todo), latest)
            except ISSUES as exc:
                for p in todo.values():
                    p.index_result(key, "Kaggle", exc)
            else:
                _save_index_rows(todo, key, "Kaggle", rows)


class _UpdateWindow:
    """Keep the calendar, recovery dates and checkpoint cutoffs on one clock."""

    def __init__(self, first, now):
        self.now = now
        self.stamp = int(now.timestamp())
        self.schedule, self.latest, self.next_close = calendar(first, now)
        self.times = (checkpoints(first, now, self.schedule[self.latest], self.next_close)
                      if self.latest in self.schedule else ())
        self.step = sum(t <= self.stamp for t in self.times)


class DailyUpdater:
    """A single in-process worker. The web server never waits for an upstream provider."""

    def __init__(self, snapshot, on_change, *, feeds=Feeds, directory=None,
                 after_close=None, prepare_closes=None):
        self.path = snapshot.dbfile
        self.base_file = getattr(snapshot, "files", {}).get("s", (None,))[0]
        self.on_change = on_change
        self.after_close = after_close
        self.prepare_closes = prepare_closes
        self.checkpoint = None
        self.baseline = snapshot.baseline
        self.universe = {p: {k for k in snapshot.original if k.startswith(p + ":")} for p in ("s", "i")}
        self.covered = {
            p: {k for k in keys if snapshot.original[k]["last"] == self.baseline[p]}
            for p, keys in self.universe.items()
        }
        self.universe["s"].update(k for k, _ in getattr(snapshot, "repaired", ()))
        self.data_root = getattr(snapshot, "data_dir", None) or self.path.parent.parent
        if directory is None:
            with (self.data_root / "reports/stocks.csv").open(encoding="utf-8-sig", newline="") as f:
                directory = {"s:" + r["symbol"]: r for r in csv.DictReader(f)}
            if not directory or not all(row.get("name") for row in directory.values()):
                raise ValueError("本地证券目录为空或名称缺失，无法确认证券身份")
        self.directory = directory
        self.identity_day, self.identities = identities.directory(self.path)
        self.repair_stocks = market_cap.recovery_keys(self.path, self.identity_day, self.identities)
        self.full_directory = bool(self.identities) or bool(directory) and all(
            row.get("name") for row in directory.values())
        self.identity_missing = False
        self.first_seen = {}
        self.directory_error = False
        self._load_symbols()
        self.feeds = feeds
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.running = threading.Lock()
        self.info = dict(
            running=False,
            queued=False,
            day="",
            checked=None,
            next=None,
            retry=None,
            message="正在核对美股交易日历",
            error="",
            added=0,
            phase="starting",
            stocks=0,
            indices=0,
            stockTotal=len(self.universe["s"]),
            indexTotal=len(self.universe["i"]),
            empty=0,
            missing=0,
            delay=30,
            missingSymbols=[],
            emptySymbols=[],
            requests=0,
            backlog=0,
            stages=[], step=0, review=None,
        )
        self.last_refresh = 0
        self.thread = None
        self.next_tick = 0

    def _load_symbols(self):
        for key, row in store.listings(self.path).items():
            self.first_seen[key] = row["first_seen"]
            self.directory[key] = row
            self.universe[key[0]].add(key)

    def blocked(self, key, day):
        if not key.startswith("s:") or day <= self.baseline["s"]:
            return False
        if self.full_directory and (self.identity_missing or self.identity_day < day):
            return True
        return identities.blocked(self.identities, key, day)

    def _apply_directory(self):
        # New observations and previously installed listings can name the same
        # security differently. Always use the effective, reviewed edition.
        for key, rec in self.identities.items():
            if key in self.directory and not rec.status:
                self.directory[key] = dict(self.directory[key], name=rec.name,
                                           category=rec.category, exchange_code=rec.exchange_code)
                if rec.start > self.baseline["s"]:
                    self.universe["s"].add(key)
                    self.first_seen[key] = rec.start

    def new_listings(self, db, client, day, stamp, *, checkpoint=False):
        self.directory_error = False
        if not day or day <= self.baseline["s"]:
            return
        if self.full_directory:
            identities.review_continuity(self.path, day)
            # The identity and bar ledgers are separate databases. Replay an
            # approved transition after a crash, then acknowledge its retry
            # atomically with the scheduling change, never on every launch.
            for when, keys in identities.reviewed_continuity(self.path, day).items():
                name = "identity_retry:" + when
                value = ",".join(keys)
                if metadata(db, name) != value:
                    with db:
                        db.execute("UPDATE runs SET retry=? WHERE day=?", (stamp, when))
                        db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (name, value))
        self.identity_day, self.identities = identities.directory(self.path)
        self.identity_missing = self.full_directory and self.identity_day < day
        self._apply_directory()
        completed = metadata(db, "directory_day")
        if completed >= day and not self.identity_missing:
            return
        if not checkpoint and int(metadata(db, "directory_retry", "0")) > stamp:
            self.directory_error = True
            return
        try:
            asof, items = client.listings()
            if asof < day or (self.full_directory and asof != day):
                raise Unavailable("交易所目录与收盘日期不符")
            if self.full_directory:
                if not self.identities:
                    self.identity_day, self.identities = identities.seed(self.path, self.data_root)
                refs = fetch_ciks(client) if hasattr(client, "get") else {}
                self.identities = identities.observe(self.path, asof, items, refs, installed=self.directory)
                self.identity_day, self.identity_missing = asof, False
            new = items.keys() - self.universe["s"]
            if self.full_directory:
                # A new issue with a documented boundary can reuse an old code.
                # Preserve its first eligible date even when the directory is newer.
                new = {k for k in new if not self.identities[k].status}
                new |= {k for k, rec in self.identities.items() if k in items and not rec.status
                        and rec.start > self.baseline["s"] and k in self.universe["s"]
                        and self.first_seen.get(k, "") < rec.start}
            with db:
                db.executemany(
                    "INSERT OR REPLACE INTO listings VALUES (?,?,?,?,?)",
                    [
                        (
                            key,
                            self.identities[key].start if self.full_directory else day,
                            items[key]["name"],
                            items[key]["category"],
                            items[key]["exchange_code"],
                        )
                        for key in new
                    ],
                )
            if new:
                self._load_symbols()
                with db:
                    db.execute("UPDATE runs SET retry=? WHERE day=?", (stamp, day))
                LOG.info("交易所目录新增 %d 个代码", len(new))
            self._apply_directory()
            # The session timer can already be hours into index retries while
            # no stock could be requested. Commit the handoff with the directory
            # receipt so a restart still runs the first eligible stock pass.
            receipts = [("directory_day", day)]
            if self.full_directory and completed < day and db.execute("""
                SELECT 1 FROM runs r WHERE r.day=?
                  AND NOT EXISTS(SELECT 1 FROM bars WHERE day=r.day AND ticker LIKE 's:%')
                  AND NOT EXISTS(SELECT 1 FROM checked WHERE day=r.day AND ticker LIKE 's:%')
            """, (day,)).fetchone():
                receipts.append(("directory_pending", day))
            with db:
                db.executemany("INSERT OR REPLACE INTO metadata VALUES(?,?)", receipts)
        except ISSUES:
            self.directory_error = True
            self.identity_missing = self.full_directory
            remember(db, "directory_retry", stamp + 3 * 3600)
            LOG.info("交易所目录尚不可用，暂停未确认的股票写入")

    def gaps(self, db, day):
        remaining = set()
        for prefix, keys in self.universe.items():
            boundary = self.baseline[prefix]
            if day >= boundary:
                remaining.update(keys - self.covered[prefix] if day == boundary else keys)
        remaining.difference_update(
            r[0] for r in db.execute("SELECT ticker FROM bars WHERE day=?", (day,))
        )
        remaining.difference_update(key for key, start in self.first_seen.items() if start > day)
        if self.identity_day == day:
            remaining.difference_update(k for k, rec in self.identities.items() if rec.status == identities.ABSENT)
        remaining.difference_update(
            "s:" + symbol for symbol, (start, _, _) in LISTINGS.items() if start > day
        )
        return remaining

    def status(self):
        with self.lock:
            return self.info.copy()

    def show(self, **info):
        with self.lock:
            self.info.update(info)

    def request(self):
        with self.lock:
            if self.info["running"] or self.info["queued"]:
                return False
            self.info.update(queued=True, message="正在检查缺失的日线")
            self.wake.set()
            return True

    def refresh(self, now=False):
        if now or time.monotonic() - self.last_refresh > 12:
            self.on_change()
            self.last_refresh = time.monotonic()

    def start(self):
        self.thread = threading.Thread(target=self.loop, name="daily-close", daemon=True)
        self.thread.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=4)

    def loop(self):
        while not self.stop.is_set():
            try:
                force = self.status()["queued"]
                if force or time.time() >= self.next_tick:
                    self.run(datetime.now(UTC), force=force)
                else:
                    self.refresh()
            except Paused:
                break
            except Exception:
                LOG.exception("行情更新未完成")
                self.next_tick = time.time() + 300
                self.show(
                    error="更新中断，5 分钟后重试",
                    message="保留已下载的行情",
                    phase="error",
                    running=False,
                    queued=False,
                    retry=int(self.next_tick),
                )
            self.wake.wait(timeout=max(0.1, min(30, self.next_tick - time.time())))
            self.wake.clear()

    def finish_previous(self, day, now):
        """Before advancing the directory, use only dated evidence for a missed final."""
        schedule, latest, _ = calendar(min(self.baseline.values()), now)
        if day not in schedule or day >= latest or self.identity_day != day:
            raise ValueError("补核需要原交易日的证券目录")
        with store.writer_lock(self.path) as locked:
            if not locked:
                raise RuntimeError("另一进程正在更新行情")
            if identities.directory(self.path)[0] != day:
                raise ValueError("补核前证券目录已切换")
            with store.connect(self.path, write=True) as db:
                review = close_review.read(db, day)
                if not review:
                    raise ValueError("缺少原交易日的收盘检查记录")
                # Don't query the current directory or today's closing feed
                # under yesterday's date. The file is keyed by trading day.
                client = self.feeds(self.stop, self.path.parent / "incoming")
                try:
                    plan = SessionPlan(self, db, day, schedule[day], now, None, finalizing=True)
                    audit = review.get("market") not in ("ready", "installed")
                    cta_review.check(plan, client, review, 4, dated_only=True)
                    attempt = market_recovery.due(self, db, client, day, review, plan.stamp)
                    if attempt:
                        market_recovery.supplement(plan, client, review, attempt)
                    plan.stocks(client, latest, audit=audit)
                    # This is the last pass with the original directory and
                    # cached closes. Never ask today's RSS to certify yesterday.
                    if review.get("step", 0) >= 3 and plan.references and plan.missing:
                        session_evidence.reconcile(plan, client, raw_only=True)
                    zero_review.reconcile(self, db, day, review, client, int(now.timestamp()))
                    self.review_day(db, day, 4, review, int(now.timestamp()), audit, plan, client)
                finally:
                    client.close()

    @staticmethod
    def _current_review(db, window):
        latest, times = window.latest, window.times
        review = close_review.read(db, latest) if times else {}
        if times and not review:
            # Historical gaps can be filled, but today's directory and caps
            # cannot certify a previous session's point-in-time screen.
            prior = db.execute("""SELECT name FROM metadata WHERE name LIKE 'close:%'
                                  AND name < ? ORDER BY name DESC LIMIT 1""",
                               ("close:" + latest,)).fetchone()
            if prior:
                day = prior[0].removeprefix("close:")
                if close_review.read(db, day).get("step", 0) < 4:
                    LOG.warning("%s 未完成开盘前终核，保留原核验状态，继续处理 %s", day, latest)
        return review

    def _session_plans(self, db, client, window, runs, *, force, advance, audit, resume_stocks):
        """Schedule eligible sessions without consuming the cooldown of deferred work."""
        latest, now, step = window.latest, window.now, window.step
        plans = []
        current_plan = None
        deferred = None
        oldest = recovery_start(window.stamp)
        for day, close in reversed(window.schedule.items()):
            previous = runs.get(day)
            checkpoint = day == latest and advance
            check_file = day == latest and audit
            if previous and not (checkpoint or check_file):
                retry = previous["retry"]
                override = force and (day == latest or retry)
                if not override and (not retry or retry > now.timestamp()):
                    if day == latest and resume_stocks:
                        deferred = previous
                    else:
                        if day == latest and step == 2 and now >= close + timedelta(hours=6):
                            # Keep the regular session's cooldown intact. Only
                            # revisit partial quotes with a bound closing trade.
                            late = SessionPlan(self, db, day, close, now, previous)
                            late.stock_history(client, latest, late_only=True)
                        continue
            if (not force and previous and day < oldest and day != latest
                    and previous["attempts"] >= 8 and previous["message"]
                    and set(previous["message"].split("、")) <= INDIVIDUAL_FEEDS):
                # A few persistently unavailable symbols must not
                # wake the entire old session forever. Keep every
                # receipt and the actual last check time for audit.
                gaps = self.gaps(db, day)
                if gaps <= self.universe["s"] and scattered_gaps(len(gaps), len(self.universe["s"])):
                    with db:
                        db.execute("UPDATE runs SET retry=NULL WHERE day=?", (day,))
                    continue
            p = SessionPlan(self, db, day, close, now, previous, checkpoint=checkpoint,
                            finalizing=day == latest and step == 4,
                            resume_stocks=day == latest and resume_stocks)
            if day == latest:
                current_plan = p
            if p.missing or check_file:
                plans.append(p)
            elif not previous or previous["retry"] or p.resume_stocks:
                p.finish()
        return plans, current_plan, deferred

    def _market_checks(self, db, client, window, runs, review, current_plan):
        latest, now, step, stamp = window.latest, window.now, window.step, window.stamp
        # A full vendor table can still contain carried-forward prices.
        # Retry the dated check even if no symbol needs a new row.
        if current_plan and step >= 3:
            cta_review.check(current_plan, client, review, step)
        elif cta_review.upgrade_due(db, latest, review, step, stamp):
            # A parser upgrade can revisit the dated tape while
            # every ordinary vendor and session remains on cooldown.
            probe = SessionPlan(self, db, latest, window.schedule[latest], now, runs.get(latest))
            cta_review.check(probe, client, review, step)
        if step == 4:
            attempt = market_recovery.due(self, db, client, latest, review, stamp)
            if attempt:
                # An upgraded installation may already have exhausted
                # ordinary session retries. Do not wake the full sweep.
                probe = current_plan or SessionPlan(
                    self, db, latest, window.schedule[latest], now, runs.get(latest), finalizing=True)
                market_recovery.supplement(probe, client, review, attempt)

    def run(self, now, force=False):
        if not self.running.acquire(blocking=False):
            return False
        client = None
        self.pass_start = time.monotonic()
        try:
            self.show(
                running=True,
                queued=False,
                added=0,
                requests=0,
                error="",
                phase="checking",
                message="正在核对美股交易日历",
            )
            window = _UpdateWindow(min(self.baseline.values()), now)
            schedule, latest, next_close = window.schedule, window.latest, window.next_close
            times, stamp, step = window.times, window.stamp, window.step
            stages = [dict(name=name, at=at) for name, at in zip(close_review.STEPS, times)]
            if latest != self.status()["day"]:
                self.show(step=0, review=None, gapReasons={}, missingSymbols=[], emptySymbols=[],
                          haltedSymbols=[], identityHolds=[], missing=0, empty=0)
            self.show(day=latest or "", next=int(next_close.timestamp()), stages=stages)
            with store.writer_lock(self.path) as locked:
                if not locked:
                    self.next_tick = now.timestamp() + 45
                    self.show(phase="busy", message="另一窗口正在更新，稍后自动核对")
                    return False
                with store.connect(self.path, write=True) as db:
                    client = self.feeds(self.stop, self.path.parent / "incoming")
                    self._load_symbols()
                    review = self._current_review(db, window)
                    self.show(step=review.get("step", 0))
                    advance = step > review.get("step", 0)
                    audit = step >= 3 and (
                        not review.get("market") or
                        (review["market"] == "waiting" and (advance or stamp >= review["retry"])))
                    self.new_listings(db, client, latest, stamp, checkpoint=advance)
                    self.repair_stocks = market_cap.recovery_keys(self.path, latest, self.identities)
                    resume_stocks = (self.full_directory and self.identity_day == latest
                                     and not self.directory_error and not self.identity_missing
                                     and metadata(db, "directory_pending") == latest)
                    self.show(stockTotal=len(self.universe["s"]))
                    runs = {r["day"]: r for r in db.execute("SELECT * FROM runs")}
                    plans, current_plan, deferred = self._session_plans(
                        db, client, window, runs, force=force, advance=advance, audit=audit, resume_stocks=resume_stocks)
                    if current_plan and step >= 3 and resume_stocks and review.get("market") == "waiting":
                        audit = True
                    self._market_checks(db, client, window, runs, review, current_plan)
                    index_plans = []
                    for p in plans:
                        self.show(phase="loading", message=f"{p.day} · 检查股票和指数")
                        p.stocks(client, latest, audit=audit and p.day == latest,
                                 next_check=times[step] if step < len(times) else None)
                        if not deferred or p is not current_plan:
                            index_plans.append(p)
                            p.indices(client)
                    if plans:
                        self.show(message="正在核对指数发布情况")
                        index_files(index_plans, client, db, latest)
                        self.refresh(True)
                    self.retry_market(db, client, schedule, latest, now, runs, plans)
                    for p in plans:
                        self.show(message=f"{p.day} · 核对缺失的个股日线")
                        p.stock_history(client, latest)
                        if p is not current_plan or not times:
                            p.finish()
                    daily_retry = self.retry_daily(db, client, schedule, latest, now, next_close)
                    self.fill_one(db, client, schedule, now)
                    if times:
                        repaired = zero_review.retry_previous(self, db, latest, client, stamp)
                        if repaired:
                            self.show(added=self.info["added"] + repaired)
                    self.refresh(True)
                    if times:
                        self.review_day(db, latest, step, review, stamp, audit, current_plan, client,
                                        live=True)
                        if current_plan in plans:
                            current_plan.finish(deferred=deferred)
                    self.report(db, latest, next_close, now, client.attempts, times, review,
                                schedule=schedule, daily_retry=daily_retry)
            if self.after_close and times:
                self.after_close(tuple(getattr(client, "closing_batches", ())))
            return True
        finally:
            if client:
                client.close()
            self.show(running=False)
            self.running.release()

    def past_checks(self, db, day, keys, *, stopped=False, prints=None):
        """Check the original listing and closing evidence before and after a late request."""
        try:
            if prints is None:
                prints = session_evidence.dated_prints(self.data_root / "screening", day, self.identities, keys)
            items = {k: {"securityId": self.identities[k].sid} for k in keys
                     if not stopped or (k in prints and prints[k]["volume"] > 0)}
            if not items:
                return {}
            pending = items.keys() - close_review.conflicts(close_review.read(db, day), items=items).keys()
            if not pending:
                return {}
            dated, book = identities.directory(self.path, day)
            if dated != day:
                if stopped or not dated:
                    return {}
                # A skipped session can reuse its own receipt. Never infer a
                # transfer from neighbouring editions, even after a restore
                # has removed the evidence from the current master.
                eligible = set()
                for key in pending:
                    old, current = book.get(key), self.identities[key]
                    if (old and not old.status and old.sid == current.sid
                            and old.exchange_code == current.exchange_code
                            and identities.same_market(old, current, day)):
                        eligible.add(key)
                pending = eligible
                closes = {k: self._history_close(db, day, k, items[k]["securityId"], None, None)
                          for k in pending}
            else:
                pending -= session_evidence.confirmed(db, day, book)
                names = {}
                for key in pending:
                    issue, current = book.get(key), self.identities[key]
                    if (issue and not issue.status and issue.start <= day and issue.sid == current.sid
                            and identities.same_market(issue, current, day)
                            and (not stopped or priority_stock(self, key, issue=issue))):
                        names[key] = {"name": issue.name}
                if not names:
                    return {}
                pending = names.keys()
                # A late or pre-upgrade file can still veto a retained receipt.
                closes = session_evidence.recovery_closes(self, db, day, book, names, strict=True)
        except (OSError, KeyError, ValueError, TypeError, AttributeError, OverflowError):
            LOG.warning("%s 历史收盘凭据不可读，保留缺项", day)
            return {}
        # Past sessions no longer get review_day. Keep the same main-source
        # tolerance and never clear an unresolved equal-time disagreement.
        checks = {}
        for key in pending:
            trade, prior = prints.get(key), closes.get(key)
            if prior == [] or (trade and close_review.nasdaq_fields(trade["price"], trade["volume"], prior)):
                continue
            checks[key] = trade, prior
        return checks

    def retry_market(self, db, client, schedule, latest, now, runs, plans):
        """One overdue historical market file per existing run, after the latest session."""
        if (not latest or not isinstance(client, Feeds) or not self.full_directory
                or self.identity_day != latest or self.identity_missing or self.directory_error):
            return
        stamp = int(now.timestamp())
        oldest = recovery_start(stamp)
        pending = []
        # Avoid decoding every full-market review on each individual fallback tick.
        waiting = db.execute("SELECT name FROM metadata WHERE name>=? AND name<? AND instr(value,'waiting')",
                             ("close:" + oldest, "close:" + latest))
        for name, in waiting:
            day = name.removeprefix("close:")
            if day not in runs or day not in schedule or day <= self.baseline["s"]:
                continue
            try:
                slot = market_recovery.historical_slot(db, day, schedule[day], stamp)
            except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
                LOG.warning("%s 历史市场文件补查回执不可读，保留原核验", day)
            else:
                if slot:
                    pending.append(slot)
        active = {p.day: p for p in plans}
        for slot in sorted(pending):
            day = slot[2]
            before = client.attempts
            try:
                plan = active.get(day) or SessionPlan(self, db, day, schedule[day], now, runs[day])
                if any(market_cap.needs_repair(self, k) for k in plan.missing & self.universe["s"]):
                    market_recovery.historical_file(plan, client, latest, slot)
            except BatchDeferred:
                continue
            except ISSUES + (OSError, AttributeError, RecursionError) as exc:
                LOG.warning("%s 历史市场日文件暂不可用 (%s)，保留原核验", day, type(exc).__name__)
            if client.attempts > before:
                return

    def retry_daily(self, db, client, schedule, latest, now, next_close):
        """A stopped full-session sweep need not abandon a dated, positive closing print."""
        if (not latest or self.identity_day != latest or self.identity_missing or self.directory_error
                or not self.identities):
            return
        first = recovery_start(now.timestamp())
        # Do not revive the entire session or scan beyond the next scheduled
        # close. The original retry times also cover installations upgraded
        # after their session-level retry was cleared.
        pending = {}
        until = int(next_close.timestamp())
        for day, key, at in db.execute("""
            SELECT d.day,d.ticker,max(d.retry,coalesce(l.retry,0)) FROM checked d
            JOIN runs r ON r.day=d.day AND r.retry IS NULL
            JOIN checked q ON q.day=d.day AND q.ticker=d.ticker AND q.source='quote' AND q.result='absent'
            LEFT JOIN checked l ON l.day=d.day AND l.ticker=d.ticker AND l.source='late_daily'
            LEFT JOIN bars b ON b.day=d.day AND b.ticker=d.ticker
            WHERE d.day>=? AND d.day<? AND d.source='daily' AND d.result='absent'
              AND b.seq IS NULL AND d.retry<=?
        """, (first, latest, until)):
            if (day in schedule and day > self.baseline["s"] and key in self.universe["s"]
                    and market_cap.needs_repair(self, key)
                    and not self.blocked(key, day) and at <= until
                    and recovery_start(at) <= day):
                pending.setdefault(day, {})[key] = at
        slots = []
        stamp = int(now.timestamp())
        for day, keys in pending.items():
            checks = self.past_checks(db, day, keys, stopped=True)
            if not checks:
                continue
            for key in checks.keys() & self.gaps(db, day):
                trade, _ = checks[key]
                at = keys[key]
                # A temporarily closed venue cannot consume the single
                # historical request while another venue is still available.
                if at <= stamp and isinstance(client, Feeds) and client.batch_deferred(
                        "腾讯日线", identities.listing_at(self.identities[key], day).exchange_code):
                    at = stamp + 1800
                slots.append((at, day, key, trade))
        if not slots:
            return
        slots.sort()
        at, day, key, trade = slots[0]
        if at > stamp:
            return at
        if "腾讯日线" in client.blocked:
            return stamp + 1800
        plan = SessionPlan(self, db, day, schedule[day], now, None)
        plan.missing.intersection_update({key})
        plan.stock_history(client, latest, expected=trade)
        # One extra ordinary day request per pass. A successful append clears
        # all receipts. An absence retains the normal seven-day delay.
        retry = max(stamp + 60, slots[1][0]) if len(slots) > 1 else None
        if plan.issues:
            retry = min(retry or stamp + DAILY_BACKOFF, stamp + DAILY_BACKOFF)
        return retry

    @staticmethod
    def _history_close(db, day, key, sid, quote, captured, *, exact=False):
        """Retain a dated Nasdaq countercheck while this bar is missing."""
        def certify(raw):
            # Only a strict share-class check may authorize recovery after
            # a rejected quote. Any change to the stored receipt expires it.
            db.execute("""INSERT INTO checked VALUES(?,?,'history_exact',?,0)
                          ON CONFLICT(day,ticker,source) DO UPDATE SET result=excluded.result
                          WHERE checked.result<>excluded.result""", (day, key, raw))

        row = db.execute("SELECT result FROM checked WHERE day=? AND ticker=? AND source='history_close'",
                         (day, key)).fetchone()
        if row:
            # A malformed receipt is neither an absence nor permission to
            # replace it with a possibly older batch. Isolate only this ticker.
            try:
                prior_sid, when, prior = json.loads(row[0])
                if (not isinstance(prior_sid, str) or not prior_sid
                        or type(when) not in (int, float) or not isfinite(when) or when <= 0
                        or not isinstance(prior, list) or len(prior) not in (0, 2)
                        or any(type(v) not in (int, float) or not 0 < v <= market_cap.MAX_USD for v in prior)
                        or prior and not float(prior[1]).is_integer()):
                    raise ValueError("历史收盘凭据格式不符")
            except (TypeError, ValueError, OverflowError):
                LOG.warning("%s %s 历史收盘比对记录不可读，保留缺项", day, key)
                return []
            if prior_sid == sid:
                if captured is None or captured < when:
                    return prior
                if captured == when:
                    if not prior or prior == list(quote):
                        if exact and prior:
                            certify(row[0])
                        return prior
                    # Equal-time disagreement needs a strictly newer batch.
                    quote = []
        if captured is not None:
            # No retry timer. store.append deletes the receipt with the gap.
            raw = json.dumps([sid, captured, quote])
            db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,'history_close',?,0)",
                       (day, key, raw))
            if exact and quote:
                certify(raw)
        return quote

    def remember_history_closes(self, db, day, closes, captured):
        """Preserve evidence even for gaps still waiting their turn in the queue."""
        if self.identity_day != day or self.identity_missing or self.directory_error or not closes:
            return
        # A failed first request has no daily verdict. Keep the independent
        # close before the file rotates, without inventing an absence or
        # letting a later diagnostic supersede a real daily disagreement.
        candidates = db.execute("""
            SELECT d.ticker,q.result FROM checked d
            LEFT JOIN checked q ON q.day=d.day AND q.ticker=d.ticker AND q.source='quote'
            WHERE d.day=? AND (
                (q.result='mismatch' AND d.source='daily' AND d.result IN ('absent','close_conflict'))
                OR (coalesce(q.result,'absent')='absent' AND (
                    (d.source='daily' AND d.result='absent')
                    OR (d.source='daily_problem' AND d.result IN ('failed','blocked','invalid')
                        AND NOT EXISTS (SELECT 1 FROM checked p WHERE p.day=d.day
                                        AND p.ticker=d.ticker AND p.source='daily')))))
        """, (day,)).fetchall()
        rejected = {k for k, result in candidates if result == "mismatch" and k in closes
                    and k in self.identities and not self.blocked(k, day)}
        exact = market_recovery.exact_closes(self, day, rejected, captured=captured)
        with db:
            for key, result in candidates:
                issue = self.identities.get(key)
                if key in closes and issue and issue.sid and not self.blocked(key, day):
                    if result == "mismatch" and exact.get(key) != closes[key]:
                        continue
                    self._history_close(db, day, key, issue.sid, closes[key], captured, exact=result == "mismatch")

    def history_matches(self, db, client, key, day, rows, *, witness=None):
        """A fallback cannot supersede the issue or the closing prints of this session."""
        if len(rows) != 1 or self.blocked(key, day):
            return False
        bar = rows[0]
        if (bar.ticker != key or bar.day != day or not bar.valid() or not bar.volume
                or isinstance(bar.volume, bool) or not float(bar.volume).is_integer()):
            return False
        book = self.identities
        if self.full_directory and day > self.baseline["s"]:
            dated, book = identities.directory(self.path, day, exact=True)
            current, issue = self.identities.get(key), book.get(key)
            if (dated != day or not current or not issue or issue.status or issue.start > day
                    or issue.sid != current.sid or not identities.same_market(issue, current, day)):
                return False
        code = mh_code(key)
        if any(other != key and mh_code(other) == code for other in book.keys() | self.universe["s"]):
            return False
        if witness:
            if bar.source != "market_history" or (bar.close, bar.volume) != witness:
                return False
            tape = close_review.read(db, day).get("cta", {})
            regular = tape.get("regular", {}).get(key)
            if (regular and regular.get("securityId") == book[key].sid
                    and not cta_review.market_match(tape, bar, book[key])):
                return False
            # A market file can arrive while the independent query is in
            # flight. Keep a contradictory row out of the price series.
            for ref in close_review.references(self, client, day, {key}, download=False):
                if (ref.ticker == key and (bar.open, bar.high, bar.low, bar.close, bar.volume)
                        != (ref.open, ref.high, ref.low, ref.close, ref.volume)):
                    return False
        prints, disputes = session_evidence.recovery_prints(self, client, day, book, {key},
                                                            independent=bool(witness))
        if key in disputes:
            return False
        trade = prints.get(key)
        if trade and (trade["volume"] != bar.volume or abs(trade["price"] - bar.close) > .0101):
            return False
        issue = book.get(key)
        name = issue.name if issue else self.directory[key].get("name")
        quote = session_evidence.recovery_closes(self, db, day, book, {key: {"name": name}},
                                                 strict=bool(witness)).get(key)
        if witness:
            return bool(quote and tuple(quote) == witness
                        and (not trade or (trade["price"], trade["volume"]) == witness)
                        and session_evidence.independent_history(self, db, day, {key}).get(key) == witness)
        return quote is None or bool(quote and quote[1] == bar.volume and abs(quote[0] - bar.close) <= .0101)

    def fill_one(self, db, client, schedule, now):
        """Date-limited fallback for thinly traded securities, at most one query per 31 s."""
        stamp = int(now.timestamp())
        if int(metadata(db, "next_preview", "0")) > stamp:
            return
        slot = self.next_fallback(db, stamp, schedule, with_witness=True)
        if not slot:
            return
        day, key, witness = slot
        self.show(message=f"补查 {key[2:]} · {day}")
        requested = stamp + int(time.monotonic() - self.pass_start)
        remember(db, "next_preview", requested + 32)
        try:
            identity = identities.stamp(self.path)
            rows = client.history(key, day)
            if not rows:
                result = "absent"
            elif (not self.history_matches(db, client, key, day, rows, witness=witness)
                  or identity != identities.stamp(self.path)
                  or not store.append(db, day, rows, {key}, book=self.identities)):
                result = "unconfirmed"
            else:
                self.show(added=self.info["added"] + 1)
                return
        except ISSUES as exc:
            result = "failed"
            LOG.warning("备用日线 %s %s %s", day, key, type(exc).__name__)
            remember(db, "next_preview", requested + 300)
        # A provider can publish the day long after its first negative reply.
        # Retry within the 30-day recovery window, never in a tight loop.
        ready = history_release(day)
        if result == "failed":
            retry = requested + 3600
        elif result == "unconfirmed":
            retry = requested + DAILY_BACKOFF
        elif requested < ready or (requested < ready + 3600 and priority_stock(self, key)):
            retry = max(ready, requested + 3600)
        else:
            retry = requested + 7 * 86400
        with db:
            db.execute(
                "INSERT OR REPLACE INTO checked VALUES(?,?,?,?,?)", (day, key, "history", result, retry)
            )

    def next_fallback(self, db, stamp, schedule, *, with_witness=False):
        """Return the due day and ticker, optionally retaining the same read's evidence."""
        slot = self._history_slot(db, stamp, schedule)
        if not slot or slot[0] > stamp:
            return None
        return slot[1:] if with_witness else slot[1:3]

    def _history_slot(self, db, stamp, schedule):
        # Use exactly the same eligibility check for waking and fetching. A
        # suspended issue must not block later symbols or cause a one-second loop.
        candidates = db.execute(
            """
            SELECT c.day,c.ticker,h.retry,h.result,q.result,i.result FROM checked c
            LEFT JOIN checked h ON h.day=c.day AND h.ticker=c.ticker AND h.source='history'
            LEFT JOIN checked q ON q.day=c.day AND q.ticker=c.ticker AND q.source='quote'
            LEFT JOIN checked i ON i.day=c.day AND i.ticker=c.ticker AND i.source='quote_sid' AND i.retry=q.retry
            LEFT JOIN bars b ON b.day=c.day AND b.ticker=c.ticker
            WHERE c.source='daily' AND b.seq IS NULL AND c.day>=?
              AND ((c.result='absent' AND coalesce(q.result,'') NOT IN ('invalid','mismatch'))
                   OR (q.result='mismatch' AND c.result IN ('absent','close_conflict')
                       AND EXISTS (SELECT 1 FROM checked x WHERE x.day=c.day AND x.ticker=c.ticker
                                   AND x.source='history_exact')))
        """,
            (recovery_start(stamp),),
        )
        ranked, rejected = [], {}
        for day, key, due, result, quote, empty_sid in candidates:
            if (day not in schedule or key not in self.universe["s"] or self.blocked(key, day)
                    or not market_cap.needs_repair(self, key)):
                continue
            issue = self.identities.get(key)
            if quote == "mismatch":
                rejected.setdefault(day, set()).add(key)
            if quote == "empty" and (not empty_sid or not issue or issue.sid == empty_sid):
                # A disputed zero belongs to zero_review, unless the binding
                # positively identifies a different, retired security.
                continue
            ready = history_release(day)
            if due and due > stamp and result == "absent" and schedule[day]:
                # Older clients kept even pre-publication misses for 180 days,
                # longer than the entire recovery window. Honor all other waits.
                attempted = due - 180 * 86400
                if schedule[day].timestamp() <= attempted < ready:
                    due = max(ready, attempted + 3600)
            priority = priority_stock(self, key)
            # A pre-release miss shouldn't strand a tradable stock behind
            # hundreds of warrants that have never been queried. Within each
            # group retain the newest session, untried names and oldest retry.
            at = max(stamp, due or 0)
            ranked.append((at, not (priority and at >= ready), -ready,
                           due is not None, due or 0, not priority, key, day))
        eligible, witnesses = {}, {}
        for at, *_, key, day in sorted(ranked):
            if day not in eligible:
                review = close_review.read(db, day)
                _, halted = session_evidence.no_trade(db, day, self.identities, review, root=self.data_root / "screening")
                disputed = close_review.conflicts(review).keys()
                items = {k: {"securityId": self.identities[k].sid} for k in disputed if k in self.identities}
                eligible[day] = self.gaps(db, day) - halted - close_review.conflicts(review, items=items).keys()
                if day in rejected:
                    witnesses[day] = session_evidence.independent_history(self, db, day, rejected[day])
                    eligible[day] -= rejected[day] - witnesses[day].keys()
            if key in eligible[day]:
                return at, day, key, witnesses.get(day, {}).get(key)
        return None

    def secondary_closes(self, day, review):
        """Never sign a receipt for a retained dispute or a different issuer's quote."""
        folder = self.path.parent / "market_caps"
        path = close_review.late_path(self.data_root / "screening", day)
        receipts, entries = review.get("screenReceipts", {}), {}
        if path.is_file():
            try:
                entries = close_review.late_entries(close_review.read_late(path), day, receipts)
            except (OSError, ValueError, TypeError, KeyError, OverflowError):
                LOG.warning("%s 补充收盘证据暂不可确认，保留争议", day)
        try:
            raw = (folder / "source.json").read_bytes()
        except OSError:
            return {}, None
        fresh = market_cap.cached_closes(folder, day, self.directory, raw=raw)
        captured = getattr(fresh, "captured", None)
        if not fresh or captured is None:
            return {}, None
        fresh = close_review.current_observations(
            fresh, captured, entries, receipts, lambda k: getattr(self.identities.get(k), "sid", None))
        return fresh, (fresh, captured, entries) if self.identity_day == day else None

    def review_day(self, db, day, step, review, stamp, audit, plan, client, *, live=False):
        prior = review.copy()
        final = step == 4 and review.get("step") != 4
        refs = []
        if audit or review.get("market") in ("ready", "installed"):
            refs = plan.references if plan else []
            if not refs and not audit:
                refs = close_review.references(self, client, day, self.universe["s"], download=False)
        if live:
            ranges = volume_review.PendingRanges(review)
            if refs and step >= 3:
                confirmed = volume_review.checkpoint(self, db, day, refs, client, stamp, ranges, step, audit or final)
                if confirmed:
                    LOG.info("%s 复核了 %d 条收盘后补报成交量，原始快照已保留", day, confirmed)
                    self.refresh(True)
                if confirmed is not None:
                    review["volumeConfirmed"] = db.execute(
                        "SELECT count(*) FROM volume_proofs WHERE day=?", (day,)).fetchone()[0]
            # The cap feed has a reserved final attempt. Give it this pass's
            # stage and volume verdict without publishing a premature final.
            self.checkpoint = dict(day=day, step=step, market="ready" if refs else review.get("market"),
                                   volumeConfirmed=review.get("volumeConfirmed", 0))
            try:
                if self.prepare_closes:
                    self.prepare_closes()
                    self.repair_stocks = market_cap.recovery_keys(self.path, day, self.identities)
                # The independent batch can arrive in this very pass. Check it
                # once, after refreshing the evidence and before sealing the
                # stage, so the last check need not wait for another run.
                added = 0
                requests = client.attempts if isinstance(client, Feeds) else 0
                if plan and plan.missing:
                    plan.missing.intersection_update(self.gaps(db, day))
                    if step >= 3 and refs and plan.missing:
                        before = plan.added
                        attempts = session_evidence.reconcile(plan, client) or 0
                        if (audit or final) and plan.missing:
                            late_print.reconcile(plan, client, refs, session_evidence.RAW_LIMIT - attempts)
                        added = plan.added - before
                if (refs and step >= 3 and isinstance(client, Feeds) and market_late.due(db, day, step, stamp)):
                    # A new recovery path must not disturb a completed pass's
                    # retry times. Share the existing raw-query limit.
                    probe = plan or SessionPlan(self, db, day, session_close(day),
                                                datetime.fromtimestamp(stamp, UTC), None)
                    left = session_evidence.RAW_LIMIT - (client.attempts - requests)
                    added += market_late.reconcile(probe, client, refs, step, left)
                repaired = zero_review.reconcile(self, db, day, review, client, stamp)
                if repaired or added:
                    if plan and repaired:
                        plan.missing.intersection_update(self.gaps(db, day))
                    self.show(added=self.info["added"] + repaired)
                    self.refresh(True)
                    if self.prepare_closes:
                        self.prepare_closes()
                wider = ranges.confirm(self, db, day)
                if wider:
                    review["volumeConfirmed"] += wider
                    self.checkpoint["volumeConfirmed"] = review["volumeConfirmed"]
                    LOG.info("%s 双源核实 %d 条扩大日内高低范围的补报，原记录已保留", day, wider)
                    self.refresh(True)
                    if self.prepare_closes:
                        self.checkpoint["cachedOnly"] = True
                        self.prepare_closes()
            finally:
                self.checkpoint = None
        seq = db.execute("SELECT coalesce(max(seq),0) FROM bars WHERE day=? AND ticker LIKE 's:%'",
                         (day,)).fetchone()[0]
        identity = identities.stamp(self.path)
        changed = seq != review.get("seq") or identity != review.get("identity")
        secondary, fresh_late = {}, {}
        if refs or audit or review.get("market") in ("ready", "installed") or review.get("conflicts"):
            secondary, fresh_late = self.secondary_closes(day, review)
            if fresh_late:
                self.remember_history_closes(db, day, *fresh_late[:2])
            secondary = close_review.retain_disputes(self, review, secondary)
        if refs or secondary:
            version = close_review.evidence_version(refs, secondary, store.volume_version(db))
            revisit = fresh_late and (fresh_late[2] or review.get("screenReceipts"))
            if audit or changed or final or revisit or version != review.get("evidence"):
                review.update(close_review.compare(self, db, day, refs, secondary=secondary, prior=review,
                                                   fresh_late=fresh_late),
                              evidence=version)
                if refs:
                    review.update(market="ready", retry=0)
        if not refs and (audit or ((changed or final) and review.get("market") in ("ready", "installed"))):
            if day <= self.baseline["s"]:
                # Never re-fetch an installed historical day.
                review.update(market="installed", retry=0)
            else:
                review.update(market="waiting", retry=stamp + 3600)
        # A late "no trade" confirmation clears a pending constituent without
        # inserting a new bar or incrementing the price sequence.
        empty, halted = session_evidence.no_trade(db, day, self.identities, review, root=self.data_root / "screening")
        empty.update(halted & self.gaps(db, day))
        if step > review.get("step", 0):
            skipped = range(review.get("step", 0) + 1, step)
            review["combined"] = [*review.get("combined", []), *skipped]
        review.update(step=step, seq=seq, identity=identity, empty=sorted(empty))
        if review != prior or (step == 4 and market_recovery.later_prices(self, db, day, prior.get("checked"), stamp)):
            review["checked"] = stamp
            close_review.save(db, day, review)
            LOG.info("%s %s · 市场日文件 %s · 已对照 %d · 分歧 %d", day, close_review.STEPS[step-1],
                     review.get("market", "pending"), review.get("compared", 0),
                     len(review.get("conflicts", {})))

    def report(self, db, latest, next_close, now, requests, times=(), review=None, *, schedule, daily_retry=None):
        stamp = int(now.timestamp())
        latest = latest or ""
        missing = self.gaps(db, latest) if latest else set()
        if review is None:
            review = close_review.read(db, latest)
        empty, halted = session_evidence.no_trade(db, latest, self.identities, review, root=self.data_root / "screening")
        empty &= missing
        disputed = close_review.zero_pending(review, book=self.identities)
        conflicts = set(close_review.conflicts(review, book=self.identities))
        halted = (halted & missing) - empty
        open_keys = (missing - empty - halted) | disputed
        held = sorted(k for k in open_keys if self.blocked(k, latest))
        prior = close_review.prior_only(review, book=self.identities, confirmed=True)
        reasons = gap_reasons.classify(db, latest, self.identities, self.data_root / "screening",
                                       open_keys, held, prior, conflicts)
        inactive = {k for k, rec in self.identities.items() if rec.status == identities.ABSENT
                    and self.identity_day == latest}
        retry = db.execute("SELECT min(retry) FROM runs WHERE retry IS NOT NULL").fetchone()[0]
        if daily_retry:
            retry = min(retry or daily_retry, daily_retry)
        backlog = db.execute(
            "SELECT count(*) FROM runs WHERE day<? AND retry IS NOT NULL", (latest,)
        ).fetchone()[0]
        # An old day's provider outage belongs in the backlog, not today's
        # health indicator. Keep a live retry even for an isolated failure.
        issues = [r[0] for r in db.execute(
            "SELECT message FROM runs WHERE day=? AND message!='' AND retry IS NOT NULL", (latest,))]
        stock_count = len(self.universe["s"] - missing - inactive - disputed)
        stock_total = len(self.universe["s"] - inactive)
        notice = ""
        if issues and stock_count and open_keys:
            providers = set(issues[0].split("、"))
            stock_gaps = open_keys & self.universe["s"]
            index_gaps = open_keys & self.universe["i"]
            if (providers <= (INDIVIDUAL_FEEDS | INDEX_FEEDS) and (stock_gaps | index_gaps) == open_keys
                    and (not stock_gaps or scattered_gaps(len(stock_gaps), stock_total))
                    and (not index_gaps or scattered_gaps(len(index_gaps), len(self.universe["i"])))):
                notice = " · 部分行情请求待重试" if index_gaps else " · 部分个股请求待重试"
                issues.clear()
        if self.directory_error:
            issues.append("代码目录")
            directory_retry = int(metadata(db, "directory_retry", "0"))
            retry = min(retry or directory_retry, directory_retry)
        slot = self._history_slot(db, stamp, schedule)
        if slot:
            preview = max(stamp + 1, slot[0], int(metadata(db, "next_preview", "0")))
            retry = min(retry or preview, preview)
        next_time = int(next_close.timestamp())
        for at in (review.get("retry"), review.get("zeroNext")):
            if at:
                at = max(at, stamp + 60)
                retry = min(retry or at, at)
        upcoming = next((t for t in times if t > stamp), next_time)
        self.next_tick = min(upcoming, retry or next_time)
        self.show(
            day=latest,
            checked=stamp,
            retry=retry if retry and retry < next_time else None,
            phase="error" if issues else "partial" if open_keys else "current",
            error="、".join(issues[:3]) + " 暂不可用" if issues else "",
            message=_gap_message(latest, open_keys, empty, held, disputed) + notice,
            empty=len(empty),
            missing=len(open_keys),
            stocks=stock_count,
            stockTotal=stock_total,
            indices=len(self.universe["i"] - missing),
            missingSymbols=sorted(open_keys),
            gapReasons=reasons,
            identityHolds=held, directoryDay=self.identity_day,
            emptySymbols=sorted(empty),
            haltedSymbols=sorted(halted),
            requests=requests,
            backlog=backlog,
            step=review.get("step", 0),
            review=dict(market=review.get("market"), compared=review.get("compared", 0),
                        comparison=review.get("comparison"),
                        volumeConfirmed=review.get("volumeConfirmed", 0),
                        combined=review.get("combined", []), primary=review.get("primary", 0),
                        zeroPending=sorted(disputed), conflicts=sorted(conflicts),
                        priorCloseOnly=sorted(prior),
                        checked=review.get("checked")),
        )
