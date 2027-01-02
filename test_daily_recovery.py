"""Negative receipts must not permanently suppress a genuine late trading day."""

from dataclasses import replace
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_review
from daily_sources import Feeds, Unavailable
import daily_store as store
from daily_update import DailyUpdater, SessionPlan, index_files, metadata, remember
import market_cap
from market_sessions import session_close
from market_snapshot import Snapshot
import screen_data
import screen_inputs
import security_master as ids
import session_evidence
from test_close_review import DelayedFeed
from test_market_cap import feed as market_feed, quote
from test_tencent_daily import ROW, packet
from test_updates import BASE, NEXT, fixture, make_bar, utc


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        fixture(self.root)
        self.path = self.root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(self.path, write=True))
        self.feed = DelayedFeed(self.root)
        self.day = NEXT
        self.close = session_close(NEXT)
        self.now = utc("2026-12-29T06:00")
        self.stamp = int(self.now.timestamp())
        self.schedule = {NEXT: self.close}
        self.key, self.pref = "s:AAPL", "s:ABR$D"
        names = {self.key: dict(name="Apple Inc.", exchange_code="Q", category="equity_candidate"),
                 self.pref: dict(name="Example D", exchange_code="N", category="preferred")}
        ids.observe(self.path, BASE, names)
        ids.observe(self.path, NEXT, names)
        snap = Snapshot(self.path, data_dir=self.root)
        self.job = DailyUpdater(snap, lambda: None)
        self.job.pass_start = time.monotonic()

    def plan(self, *, checkpoint=False, finalizing=False):
        return SessionPlan(self.job, self.db, self.day, self.close, self.now, {"attempts": 8},
                           checkpoint=checkpoint, finalizing=finalizing)

    def cap_batch(self, day, amounts):
        items = {k: {"securityId": issue.sid} for k, issue in self.job.identities.items()}
        market_cap.remember_recovery(SimpleNamespace(items=items, dbfile=self.path, directory_day=day),
                                     day, amounts)
        self.job = DailyUpdater(Snapshot(self.path, data_dir=self.root), lambda: None)

    def test_cap_recovery_keeps_daily_discovery_and_skips_small_stock_retries(self):
        self.cap_batch(BASE, {self.key: 5_000_000_000, self.pref: 4_999_999_999})
        self.assertEqual(self.job.repair_stocks, {self.key})
        first = SessionPlan(self.job, self.db, NEXT, self.close, self.now, None)
        self.assertEqual(first.want("quote"), {self.key, self.pref})
        self.assertEqual(first.want("daily"), {self.key})
        resumed = SessionPlan(self.job, self.db, NEXT, self.close, self.now, {"attempts": 1},
                              resume_stocks=True)
        self.assertEqual(resumed.want("quote"), {self.key, self.pref})
        p = self.plan(checkpoint=True, finalizing=True)
        self.assertEqual(p.want("quote"), {self.key})
        self.assertTrue(p.want("index", "i"))
        self.assertTrue(p.priority_gap(self.key))
        self.assertFalse(p.priority_gap(self.pref))
        p.missing = {self.pref}
        p.issues.add("quote")
        p.finish()
        self.assertEqual(tuple(self.db.execute("SELECT retry,message FROM runs WHERE day=?", (NEXT,)).fetchone()),
                         (None, ""))

    def test_cap_recovery_uses_current_corrections_and_only_the_last_trading_day_for_gaps(self):
        self.cap_batch(BASE, {self.key: 5_000_000_000, self.pref: 1})
        self.cap_batch(NEXT, {self.pref: 5_000_000_000})
        self.assertEqual(self.job.repair_stocks, {self.key, self.pref})
        self.assertEqual(market_cap.recovery_keys(self.path, "2026-12-29", self.job.identities), {self.pref})
        self.cap_batch(NEXT, {self.key: 4_999_999_999, self.pref: 5_000_000_000})
        self.assertEqual(self.job.repair_stocks, {self.pref})
        self.assertEqual(self.plan().want("daily"), {self.pref})
        book = self.job.identities.copy()
        book[self.pref] = replace(book[self.pref], sid="successor")
        self.assertEqual(market_cap.recovery_keys(self.path, NEXT, book), set())
        self.assertIsNone(market_cap.recovery_keys(self.path, "2026-12-30", self.job.identities))
        path = self.path.parent / "market_caps/recovery.json"
        path.write_bytes(path.read_bytes().replace(b"true", b"false"))
        self.assertIsNone(market_cap.recovery_keys(self.path, NEXT, self.job.identities))

    def test_cap_recovery_resumes_interrupted_market_batch_but_not_an_answered_small_stock(self):
        self.cap_batch(BASE, {self.key: 1_000_000_000, self.pref: 2_000_000_000})
        first = SessionPlan(self.job, self.db, NEXT, self.close, self.now, None)
        first.missing = {self.key, self.pref}
        first.feed_problem([self.key], "quote", "failed")
        first.defer([self.pref], "quote", first=self.key, limited=True)
        first.finish()
        run = self.db.execute("SELECT * FROM runs WHERE day=?", (NEXT,)).fetchone()
        self.assertIsNotNone(run["retry"])
        second = SessionPlan(self.job, self.db, NEXT, self.close, self.now, run)
        self.assertEqual(second.want("quote"), {self.key, self.pref})
        self.assertFalse(second.want("daily"))
        second.record([self.key, self.pref], "quote", "absent", 0)
        self.assertFalse(second.want("quote"))
        second.missing = {self.key, self.pref}
        second.finish()
        self.assertIsNone(self.db.execute("SELECT retry FROM runs WHERE day=?", (NEXT,)).fetchone()[0])

    def write_close(self, **changes):
        record = dict(price=11, volume=12345, time=NEXT + " 16:00:01", asof=NEXT, source="tencent_us",
                      securityId=self.job.identities[self.key].sid)
        screen_data.save_json(self.root / "screening/closing_quotes" / (NEXT + ".json"),
                              {"AAPL": dict(record, **changes)})

    def test_partial_quote_retries_only_once_in_scheduled_late_pass(self):
        self.now = self.close + timedelta(hours=2)
        p = self.plan()
        for source in ("quote", "daily"):
            p.record([self.key, self.pref], source, "absent", 6 * 3600)
        self.feed.kline = Mock(return_value=[])
        self.write_close()
        self.now = self.close + timedelta(hours=5, minutes=59)
        self.plan().stock_history(self.feed, NEXT)
        self.feed.kline.assert_not_called()
        self.now += timedelta(minutes=1)
        for changes in ({"securityId": "other"}, {"volume": 0}, {"asof": BASE}, {"time": NEXT + " 13:20:00"}):
            self.write_close(**changes)
            self.plan().stock_history(self.feed, NEXT)
        self.feed.kline.assert_not_called()
        self.write_close()
        self.plan().stock_history(self.feed, NEXT)
        self.now += timedelta(minutes=30)
        self.plan().stock_history(self.feed, NEXT)
        self.feed.kline.assert_called_once_with(self.key, NEXT, "Q")
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))

    def test_partial_close_cannot_substitute_for_an_earlier_or_inconsistent_bar(self):
        self.now = self.close + timedelta(hours=2)
        self.write_close(volume=31)
        self.feed.kline = Mock(return_value=[make_bar(self.key, NEXT)])
        for source in ("quote", "daily"):
            self.plan().record([self.key], source, "absent", 6 * 3600)
        self.now = self.close + timedelta(hours=7)
        p = self.plan()
        p.missing = {self.key}
        p.stock_history(self.feed, "2026-12-29")
        self.feed.kline.assert_not_called()
        p.stock_history(self.feed, NEXT)
        self.assertEqual(p.checked[self.key, "daily"][0], "mismatch")
        self.assertEqual(p.added, 0)
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        self.now = self.close + timedelta(hours=9)
        self.plan(checkpoint=True).stock_history(self.feed, NEXT)
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        self.write_close()
        self.plan(checkpoint=True).stock_history(self.feed, NEXT)
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))

    def test_late_pass_respects_regular_backoff_and_does_not_repeat_errors(self):
        self.now = self.close + timedelta(hours=2)
        p = self.plan()
        p.save([make_bar(self.pref, NEXT)])
        for source in ("quote", "daily"):
            p.record([self.key], source, "absent", 6 * 3600)
        self.write_close()
        self.feed.kline = Mock(side_effect=Unavailable())
        self.job.feeds = lambda *_: self.feed
        remember(self.db, "directory_day", NEXT)
        close_review.save(self.db, NEXT, dict(step=2))
        with self.db:
            self.db.execute("INSERT INTO runs VALUES(?,6,0,NULL,'',0)", (NEXT,))
        self.now = self.close + timedelta(hours=6, minutes=30)
        with self.assertLogs("daily", "WARNING"):
            self.job.run(self.now)
        self.job.run(self.now + timedelta(minutes=2))
        self.feed.kline.assert_called_once_with(self.key, NEXT, "Q")
        self.assertFalse([c for c in self.feed.calls if c[0] in ("quotes", "market")])
        self.assertEqual(tuple(self.db.execute("SELECT attempts,retry FROM runs WHERE day=?", (NEXT,)).fetchone()),
                         (6, None))
        self.feed.kline.side_effect = None
        self.feed.kline.return_value = [make_bar(self.key, NEXT)]
        self.job.run(self.close + timedelta(hours=9))
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))

    def test_nasdaq_evidence_first_available_in_final_pass_is_used_immediately(self):
        self.write_close()
        self.now = utc("2026-12-29T13:30")
        p = self.plan(checkpoint=True, finalizing=True)
        p.references = [replace(make_bar(self.pref, NEXT), source="marketparquet")]
        for source in ("quote", "daily"):
            p.record([self.key], source, "absent", 6 * 3600)
        feed = Mock(blocked=set(), closing_batches=[], cache=self.feed.cache)
        feed.kline.return_value = [replace(make_bar(self.key, NEXT), source="tencent")]
        prices = {}
        self.job.prepare_closes = lambda: prices.update({self.key: (11, 12345)})
        with patch("market_cap.cached_closes", return_value=prices):
            self.job.review_day(self.db, NEXT, 4, {}, int(self.now.timestamp()), True, p, feed, live=True)
        feed.kline.assert_called_once()
        self.assertTrue(feed.kline.call_args.kwargs["raw"])
        self.assertNotIn(self.key, p.missing)
        self.assertEqual(p.added, 1)
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))
        self.assertEqual(close_review.read(self.db, NEXT)["seq"], 1)

    def test_previous_session_only_rechecks_due_original_bars_before_directory_roll(self):
        self.now = utc("2026-12-29T13:30")
        p = self.plan(finalizing=True)
        p.save([make_bar(k, NEXT) for k in p.missing if k != self.key])
        for source in ("quote", "daily"):
            p.record([self.key], source, "absent", 3600)
        self.write_close()
        after = utc("2026-12-29T21:31")
        prices = {self.key: (11., 12345)}
        self.enterContext(patch("market_cap.cached_closes", return_value=prices))
        feed = Feeds(Event(), self.feed.cache)
        self.job.feeds = lambda *_: feed
        # The quote header can be newer. Only the target's dated original row is valid.
        data = packet("AAPL.OQ", "Apple Inc.", day=[[NEXT, 10, 11, 12, 9, 12345],
                                                   ["2026-12-29", 10, 11, 12, 9, 999]])
        data["qt"]["usAAPL.OQ"][30] = "2026-12-29 16:00:00"
        body = json.dumps({"code": 0, "data": {"usAAPL.OQ": data}}).encode()
        feed.get = Mock(return_value=(body, {}))

        def check(step=4):
            close_review.save(self.db, NEXT, {"step": step, "market": "ready"})
            self.job.finish_previous(NEXT, after)

        check()  # A stale ready flag without the dated market file is insufficient.
        feed.get.assert_not_called()
        feed.cache.mkdir(parents=True, exist_ok=True)
        with duckdb.connect() as con:
            con.execute("""COPY (SELECT 'ABR.D' AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                           10 AS open, 12 AS high, 9 AS low, 11 AS close, 12345 AS volume)
                           TO ? (FORMAT PARQUET)""", [NEXT, str(feed.cache / (NEXT + ".parquet"))])
        check(2)
        self.write_close(securityId="another")
        check()
        self.write_close(volume=12344)
        check()
        self.write_close()
        p.record([self.key], "raw", "unconfirmed", int((after - self.now).total_seconds()) + 1)
        check()
        feed.get.assert_not_called()
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        p.record([self.key], "raw", "unconfirmed", int((after - self.now).total_seconds()))
        check(3)
        feed.get.assert_called_once()
        self.assertIn(f"/kline/kline?param=usAAPL.OQ,day,{NEXT},2026-12-29,2,", feed.get.call_args.args[1])
        self.assertEqual(store.read_rows(self.key, path=self.path), [(NEXT, 10, 12, 9, 11, 12345, "tencent")])
        self.assertEqual(metadata(self.db, "halts:" + NEXT, ""), "")
        self.assertEqual(close_review.read(self.db, NEXT)["step"], 4)

    def test_previous_raw_budget_and_no_live_halt_or_close_requests(self):
        plan = self.plan()
        book = {f"s:QA{i:02d}": replace(self.job.identities[self.key], ticker=f"s:QA{i:02d}", sid=str(i))
                for i in range(35)}
        self.job.identities = book
        plan.missing = set(book)
        for source in ("quote", "daily"):
            plan.record(book, source, "absent", 3600)
        plan.record(["s:QA00"], "raw", "unconfirmed", 3600)
        plan.record(["s:QA01"], "quote", "mismatch", 3600)
        feed = Mock(blocked=set())
        feed.kline.return_value = []
        prices = {k: (11., 12345) for k in book}
        prints = {k: dict(price=11., volume=12345) for k in book}
        with patch.object(ids, "directory", return_value=(NEXT, book)), \
                patch("market_cap.cached_closes", return_value=prices), \
                patch.object(session_evidence, "dated_prints", return_value=prints):
            session_evidence.reconcile(plan, feed, raw_only=True)
        self.assertEqual([c.args[0] for c in feed.kline.call_args_list], sorted(book)[2:34])
        feed.halt_feed.assert_not_called()
        feed.quotes.assert_not_called()

    def test_ready_file_fills_only_the_gap_despite_existing_backoff(self):
        self.feed.market_ready = True
        self.feed.stocks(NEXT, self.job.universe["s"])
        self.feed.calls.clear()
        p = self.plan()
        p.save([make_bar(self.pref, NEXT, 42)])
        p.record([self.key], "quote", "absent", 86400)
        p.record([self.key], "daily", "absent", 86400)
        close_review.save(self.db, NEXT, dict(step=3, market="ready"))
        self.plan().stocks(self.feed, NEXT)
        self.assertFalse(self.feed.calls)
        rows = {r[0]: (r[1], r[2]) for r in self.db.execute("SELECT ticker,close,source FROM bars")}
        self.assertEqual(rows, {self.key: (11, "marketparquet"), self.pref: (42, "test")})
        self.assertFalse(self.db.execute("SELECT * FROM checked").fetchall())
        self.plan().stocks(self.feed, NEXT)
        self.assertFalse(self.feed.calls)

    def test_bad_cache_or_held_identity_never_authorizes_an_early_download(self):
        self.feed.market_ready = True
        self.feed.stocks(NEXT, self.job.universe["s"])
        self.feed.calls.clear()
        self.job.identities[self.key] = replace(self.job.identities[self.key], status=ids.DIFFERENT)
        self.plan().stocks(self.feed, NEXT)
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        (self.feed.cache / (NEXT + ".parquet")).write_bytes(b"invalid")
        self.job.identities[self.key] = replace(self.job.identities[self.key], status="")
        p = self.plan()
        p.record([self.key], "quote", "absent", 86400)
        p.stocks(self.feed, NEXT)
        self.assertFalse(self.feed.calls)
        self.assertIn(self.key, p.missing)

    def test_zero_daily_row_opens_fallback_without_certifying_no_trade(self):
        p = self.plan()
        p.record([self.key], "quote", "absent", 3600)
        self.feed.kline = Mock(return_value=[replace(make_bar(self.key, NEXT), volume=0)])
        p.stock_history(self.feed, NEXT)
        self.assertEqual(p.checked[self.key, "daily"][0], "absent")
        self.assertIn(self.key, p.missing)
        self.assertFalse(self.db.execute("SELECT * FROM bars").fetchall())
        self.assertEqual(self.job.next_fallback(self.db, self.stamp, self.schedule), (NEXT, self.key))
        self.feed.kline.return_value = [make_bar(self.key, NEXT)]
        p = self.plan(checkpoint=True)
        p.stock_history(self.feed, NEXT)
        self.assertEqual(p.added, 1)
        self.assertNotIn(self.key, p.missing)

    def test_wrong_day_wrong_issue_duplicates_and_negative_volume_are_not_absences(self):
        bar = make_bar(self.key, NEXT)
        for rows in [[replace(bar, day=BASE)], [replace(bar, ticker=self.pref)],
                     [replace(bar, volume=-1)], [bar, replace(bar, volume=33)]]:
            with self.subTest(rows=rows), self.assertLogs("daily", "WARNING"):
                p = self.plan()
                p.record([self.key], "quote", "absent", 3600)
                self.feed.kline = Mock(return_value=rows)
                p.stock_history(self.feed, NEXT)
                self.assertNotIn((self.key, "daily"), p.checked)
                self.assertEqual(p.added, 0)
                self.assertIn("个股日线", p.issues)

    def test_other_stock_remains_scheduled_after_eighth_pass(self):
        self.job.identities[self.key] = replace(self.job.identities[self.key], category="other")
        p = self.plan(finalizing=True)
        p.missing = {self.key}
        p.record([self.key], "daily", "absent", 7 * 86400)
        p.finish()
        self.assertEqual(p.checked[self.key, "daily"][1], self.stamp + 1800)
        self.assertEqual(self.db.execute("SELECT retry FROM runs WHERE day=?", (NEXT,)).fetchone()[0],
                         self.stamp + 1800)

    def test_plan_reads_absence_receipts_once_and_rechecks_next_pass(self):
        self.plan().record([self.key], "quote", "empty", 30 * 86400)
        self.assertNotIn(self.key, self.plan().disputed_empty)
        self.write_close()
        with (patch.object(close_review, "read", wraps=close_review.read) as read,
              patch.object(close_review, "prior_only", wraps=close_review.prior_only) as prior,
              patch.object(session_evidence, "confirmed_empty", wraps=session_evidence.confirmed_empty) as bound):
            plan = self.plan()
        self.assertEqual(plan.disputed_empty, {self.key})
        self.assertEqual((read.call_count, prior.call_count, bound.call_count), (1, 1, 1))
        self.write_close(securityId="previous issuer")
        self.assertNotIn(self.key, self.plan().disputed_empty)

    def test_index_tail_keeps_etag_and_retries_only_unfilled_dates(self):
        key, latest = "i:VIX", "2026-12-29"
        self.now = utc("2026-12-30T06:00")
        plans = [SessionPlan(self.job, self.db, day, session_close(day), self.now, None)
                 for day in (latest, NEXT)]
        for plan in plans:
            plan.missing = {key}
        remember(self.db, "etag:" + key, "old")
        self.feed.cboe = Mock(return_value=([make_bar(key, NEXT, 12)], "new"))
        self.feed.kaggle = Mock(return_value=[make_bar(key, latest, 15), make_bar(key, NEXT, 99)])
        index_files(plans, self.feed, self.db, latest)
        self.feed.cboe.assert_called_once_with(key, {p.day: p.close for p in plans}, latest, "old")
        self.feed.kaggle.assert_called_once_with(key, {latest}, latest)
        self.assertEqual(metadata(self.db, "etag:" + key), "new")
        rows = self.db.execute("SELECT day,close FROM bars WHERE ticker=? ORDER BY day", (key,))
        self.assertEqual(list(map(tuple, rows)), [(NEXT, 12), (latest, 15)])

    def test_bound_positive_reopens_retry_but_preserves_zero_for_independent_review(self):
        self.plan().record([self.key], "quote", "empty", 30 * 86400)
        self.write_close()
        p = self.plan(checkpoint=True, finalizing=True)
        p.missing = {self.key}
        self.assertTrue(p.priority_gap(self.key))
        self.assertEqual(p.want("quote"), {self.key})
        p.stocks(self.feed, NEXT)
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        self.assertEqual(self.db.execute("SELECT result FROM checked WHERE source='quote'").fetchone()[0],
                         "empty")
        p.finish()
        self.assertEqual(self.db.execute("SELECT retry FROM runs WHERE day=?", (NEXT,)).fetchone()[0],
                         self.stamp + 1800)

    def test_contradictory_target_rows_do_not_count_as_two_absent_sources(self):
        p = self.plan()
        p.record([self.key], "quote", "absent", 1800)
        feed = Feeds(Event(), self.feed.cache)
        self.addCleanup(feed.close)
        rows = [ROW, [NEXT, "10", "11", "12", "9", "114"]]
        packet_data = packet("AAPL.OQ", "Apple Inc.", day=rows)
        body = json.dumps({"code": 0, "data": {"usAAPL.OQ": packet_data}}).encode()
        feed.get = Mock(return_value=(body, {}))
        p.stock_history(feed, NEXT)
        self.assertEqual(p.checked[self.key, "daily"][0], "invalid")
        self.assertIsNone(self.job.next_fallback(self.db, self.stamp, self.schedule))
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        self.assertIn(self.key, self.plan(checkpoint=True).want("daily"))

    def test_priority_then_untried_then_oldest_while_honoring_request_limits(self):
        p = self.plan()
        p.record([self.key, self.pref], "daily", "absent", 3600)
        self.feed.history = Mock(side_effect=Unavailable())
        with self.assertLogs("daily", "WARNING"):
            for seconds in [0, 31, 60, 3601, 7202]:
                self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(seconds=seconds))
        self.assertEqual([c.args[0] for c in self.feed.history.call_args_list],
                         [self.key, self.pref, self.key])
        self.assertGreaterEqual(int(metadata(self.db, "next_preview")), self.stamp + 7202 + 300)

    def test_early_history_absence_can_be_retried_when_the_session_is_ready(self):
        self.plan().record([self.key], "daily", "absent", 3600)
        self.job.fill_one(self.db, self.feed, self.schedule, self.now)
        self.assertIsNone(self.job.next_fallback(self.db, self.stamp + 3600, self.schedule))
        self.assertEqual(self.job.next_fallback(self.db, self.stamp + 86400, self.schedule), (NEXT, self.key))
        self.feed.history = Mock(return_value=[make_bar(self.key, NEXT)])
        self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(days=1))
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))

    def test_history_after_publication_prioritizes_screen_gaps_over_untried_warrants(self):
        self.plan().record([self.key, self.pref], "daily", "absent", 3600)
        ready = int(utc("2026-12-29T12:00").timestamp())
        with self.db:
            self.db.execute("INSERT INTO checked VALUES(?,?,'history','absent',?)", (NEXT, self.key, ready))
        self.assertEqual(self.job.next_fallback(self.db, ready - 1, self.schedule), (NEXT, self.pref))
        self.assertEqual(self.job.next_fallback(self.db, ready, self.schedule), (NEXT, self.key))
        # Allow one more look if the first request falls just inside the approximate release hour.
        self.job.fill_one(self.db, self.feed, self.schedule, utc("2026-12-29T12:02"))
        self.assertEqual(self.job.next_fallback(self.db, ready + 3700, self.schedule), (NEXT, self.pref))
        self.assertEqual(self.job.next_fallback(self.db, ready + 3720, self.schedule), (NEXT, self.key))
        self.job.fill_one(self.db, self.feed, self.schedule, utc("2026-12-29T13:02"))
        self.assertEqual(self.job.next_fallback(self.db, ready + 7500, self.schedule), (NEXT, self.pref))

    def test_history_only_gap_wakes_at_release_not_a_second_early(self):
        self.plan().record([self.key], "daily", "absent", 3600)
        self.job.fill_one(self.db, self.feed, self.schedule, self.now)
        ready = int(utc("2026-12-29T12:00").timestamp())
        final = int(utc("2026-12-29T13:30").timestamp())
        self.job.report(self.db, NEXT, utc("2026-12-29T21:30"), self.now, 1,
                        (final,), schedule=self.schedule)
        self.assertEqual(self.job.next_tick, ready)
        self.assertIsNone(self.job.next_fallback(self.db, ready - 1, self.schedule))
        self.assertEqual(self.job.next_fallback(self.db, ready, self.schedule), (NEXT, self.key))

    def test_ready_equity_from_prior_session_is_not_starved_by_new_preferred_stock(self):
        later = "2026-12-29"
        when = int(utc("2026-12-30T03:00").timestamp())
        self.plan().record([self.key], "daily", "absent", 3600)
        self.job.identity_day = later
        with self.db:
            self.db.execute("INSERT INTO checked VALUES(?,?,'daily','absent',?)", (later, self.pref, when))
        self.schedule[later] = session_close(later)
        self.assertEqual(self.job.next_fallback(self.db, when, self.schedule), (NEXT, self.key))

    def test_history_does_not_overrule_open_dispute_or_reuse_other_security_receipts(self):
        p = self.plan()
        p.record([self.key], "daily", "absent", 3600)
        sid = self.job.identities[self.key].sid

        def candidate():
            return self.job.next_fallback(self.db, self.stamp, self.schedule)

        for value, allowed in [(sid, False), (None, False), ("retired", True)]:
            for report in (dict(zeroPending={self.key: {"securityId": value}}),
                           dict(conflicts={self.key: "price"}, conflictIds={self.key: value})):
                close_review.save(self.db, NEXT, report)
                self.assertEqual(candidate(), (NEXT, self.key) if allowed else None)
        close_review.save(self.db, NEXT, {})
        p.record([self.key], "quote", "mismatch", 300)
        self.assertIsNone(candidate())
        p.record([self.key], "quote", "empty", 86400)
        self.write_close()
        self.assertIsNone(candidate())  # The zero-volume review owns a bound, disputed absence.
        with self.db:
            self.db.execute("UPDATE checked SET result='retired' WHERE source='quote_sid'")
        self.assertEqual(candidate(), (NEXT, self.key))

    def test_history_checks_dated_closes_before_committing_even_one_share(self):
        self.plan().record([self.key], "daily", "absent", 3600)
        self.write_close()
        bar = replace(make_bar(self.key, NEXT), source="market_history")
        self.feed.history = Mock()
        with patch("daily_update.market_cap.cached_closes") as secondary:
            for rows, ref in [([replace(bar, close=10)], {}), ([replace(bar, volume=12344)], {}),
                              ([bar], {self.key: (11, 12346)}), ([bar], {self.key: (10, 12345)}),
                              ([bar, bar], {}), ([replace(bar, ticker=self.pref)], {}),
                              ([replace(bar, day=BASE)], {})]:
                self.feed.history.return_value = rows
                secondary.return_value = ref
                self.job.fill_one(self.db, self.feed, self.schedule, self.now)
                self.assertIn(self.key, self.job.gaps(self.db, NEXT))
                self.assertNotEqual(self.db.execute(
                    "SELECT result FROM checked WHERE source='history'").fetchone()[0], "absent")
                with self.db:
                    self.db.execute("DELETE FROM checked WHERE source='history'")
                remember(self.db, "next_preview", 0)
            self.feed.history.return_value = [bar]
            secondary.return_value = {self.key: (11.001, 12345)}
            self.job.fill_one(self.db, self.feed, self.schedule, self.now)
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))

    def test_history_rechecks_dated_security_and_live_edition_after_network(self):
        self.plan().record([self.key], "daily", "absent", 3600)
        bar = replace(make_bar(self.key, NEXT), source="market_history")
        self.feed.history = Mock(return_value=[bar])
        with patch.object(ids, "stamp", side_effect=[1, 2]):
            self.job.fill_one(self.db, self.feed, self.schedule, self.now)
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        self.job.identities[self.key] = replace(self.job.identities[self.key], sid="new")
        self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(days=1))
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))

    def write_nasdaq(self, volume, hour=22, day=NEXT, price="$11"):
        data = market_feed(quote("AAPL", "Apple Inc.", price, str(volume)), asof=day)
        screen_data.save_json(self.path.parent / "market_caps/source.json",
                              dict(day=day, payload=data.decode(), sha256=hashlib.sha256(data).hexdigest(),
                                   captured=f"{day}T{hour}:30:00+00:00", verified=True))

    def test_rotation_cannot_assign_the_next_capture_time_to_an_older_close(self):
        snap = Snapshot(self.path, data_dir=self.root)
        self.write_nasdaq(12345)
        first = utc(NEXT + "T22:30").timestamp()
        original = market_cap.screen_closes
        # Exercise a cache hit and a replacement between screening and comparison.
        self.assertEqual(original(snap, NEXT), {self.key: (11., 12345)})

        def rotate(*args, **kwargs):
            data = original(*args, **kwargs)
            self.write_nasdaq(12346, hour=23, price="$12")
            return data

        with patch.object(market_cap, "screen_closes", side_effect=rotate):
            current, captured = screen_inputs.current_prints(snap, NEXT, {}, {})
        self.assertEqual((current[self.key], captured), ((11., 12345), first))
        current, captured = screen_inputs.current_prints(snap, NEXT, {}, {})
        self.assertEqual((current[self.key], captured), ((12., 12346), first + 3600))
        snap.directory_day = BASE
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), ({}, None))
        snap.directory_day = NEXT
        snap.issue_stamp += 1
        snap.items[self.key]["securityId"] = "replacement"
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), ({}, None))

    def test_secondary_and_history_read_the_verified_envelope_once_each(self):
        self.write_nasdaq(12345)
        raw = (self.path.parent / "market_caps/source.json").read_bytes()
        prices = {self.key: (11., 12345)}
        stamp = utc(NEXT + "T22:30").timestamp()
        with patch.object(json, "loads", wraps=json.loads) as parse:
            self.assertEqual(self.job.secondary_closes(NEXT, {}), (prices, (prices, stamp, {})))
            self.assertEqual(sum(c.args[0] == raw for c in parse.call_args_list), 1)
            parse.reset_mock()
            self.assertEqual(session_evidence.recovery_closes(
                self.job, self.db, NEXT, self.job.identities, self.job.directory, strict=True), prices)
            self.assertEqual(sum(c.args[0] == raw for c in parse.call_args_list), 1)
        self.job.identity_day = BASE
        self.assertEqual(self.job.secondary_closes(NEXT, {}), (prices, None))
        self.write_nasdaq(0)
        self.assertEqual(self.job.secondary_closes(NEXT, {}), ({}, None))

    def test_bad_same_day_source_is_not_an_absence_during_strict_recovery(self):
        folder = self.path.parent / "market_caps"
        self.write_nasdaq(12345)
        original = (folder / "source.json").read_bytes()
        bad = original.replace(b'12345', b'12346')
        self.assertEqual(market_cap.cached_closes(folder, NEXT, self.job.directory, raw=bad), {})
        with self.assertRaisesRegex(ValueError, "原始收盘批次核验失败"):
            market_cap.cached_closes(folder, NEXT, self.job.directory, raw=bad, strict=True)
        self.assertEqual(market_cap.cached_closes(folder, BASE, self.job.directory, raw=bad, strict=True), {})

    def test_legacy_publication_cannot_rotate_between_cache_key_and_validation(self):
        snap = Snapshot(self.path, data_dir=self.root)
        self.write_nasdaq(12345)
        path = market_cap.cache_path(snap, NEXT)
        raw = path.with_name("source.json")
        batch = screen_data.read_json(raw)
        del batch["verified"]
        screen_data.save_json(raw, batch)
        invalid = dict(sourceSHA256="0" * 64)
        screen_data.save_json(path, invalid)
        read = market_cap.cached_closes

        def rotate(*args, **kwargs):
            screen_data.save_json(path, dict(sourceSHA256=batch["sha256"]))
            return read(*args, **kwargs)

        with patch.object(market_cap, "cached_closes", side_effect=rotate):
            self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), ({}, None))
        screen_data.save_json(path, invalid)
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), ({}, None))
        screen_data.save_json(path, dict(sourceSHA256=batch["sha256"]))
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {})[0][self.key], (11., 12345))

    def test_legacy_closes_keep_the_source_timestamp_only_for_a_matching_publication(self):
        snap = Snapshot(self.path, data_dir=self.root)
        self.write_nasdaq(12345)
        path = market_cap.cache_path(snap, NEXT)
        raw = path.with_name("source.json")
        batch = screen_data.read_json(raw)
        del batch["verified"]
        screen_data.save_json(raw, batch)
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), ({}, None))
        screen_data.save_json(path, dict(sourceSHA256=batch["sha256"]))
        prices = {self.key: (11., 12345)}
        stamp = utc(NEXT + "T22:30").timestamp()
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), (prices, stamp))
        # A price-only in-memory cache cannot supply a trusted capture time.
        snap._screen_closes = snap._screen_closes[0], {self.key: (99., 888)}
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), (prices, stamp))
        screen_data.save_json(raw, dict(batch, captured=NEXT + "T23:30:00+00:00"))
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), (prices, stamp + 3600))
        screen_data.save_json(path, dict(sourceSHA256="0" * 64))
        self.assertEqual(screen_inputs.current_prints(snap, NEXT, {}, {}), ({}, None))

    def test_history_retains_contrary_volume_after_nasdaq_rolls(self):
        self.plan().record([self.key], "daily", "absent", 300)
        self.write_close()
        self.feed.history = Mock(return_value=[replace(make_bar(self.key, NEXT), source="market_history")])
        for hours, volume, hour, day in [(0, 12346, 22, NEXT), (17, 12345, 22, "2026-12-29"),
                                         (24, 12345, 21, NEXT), (31, 12345, 22, NEXT)]:
            self.write_nasdaq(volume, hour, day)
            self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(hours=hours))
            self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        # A strictly newer correction for the original day can resolve it.
        self.write_nasdaq(12345, hour=23)
        self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(hours=38))
        self.assertEqual(self.feed.history.call_count, 5)
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))
        self.assertFalse(self.db.execute("SELECT * FROM checked WHERE ticker=?", (self.key,)).fetchall())

    def test_gap_summary_compares_dated_approved_closes_only_for_the_same_missing_issue(self):
        snap = Snapshot(self.path, data_dir=self.root)
        root = self.root / "screening"
        self.write_close()
        self.write_nasdaq(12346)
        current, _ = screen_inputs.current_prints(snap, NEXT, {}, {})
        self.assertEqual(screen_inputs.gap_volumes(snap, root, NEXT, ["AAPL"], current),
                         {"AAPL": {"tencent": 12345, "nasdaq": 12346}})
        self.assertFalse(screen_inputs.gap_volumes(snap, root, NEXT, ["OTHER"], current))
        self.assertFalse(screen_inputs.gap_volumes(snap, root, BASE, ["AAPL"], current))
        for changes in (dict(volume=12346), dict(volume=0), dict(securityId="other"),
                        dict(asof=BASE), dict(time=NEXT + " 10:00:00")):
            self.write_close(**changes)
            self.assertFalse(screen_inputs.gap_volumes(snap, root, NEXT, ["AAPL"], current), changes)
        self.write_close()
        self.write_nasdaq(12346, day="2026-12-29")
        current, _ = screen_inputs.current_prints(snap, NEXT, {}, {})
        self.assertFalse(screen_inputs.gap_volumes(snap, root, NEXT, ["AAPL"], current))

    def test_raw_requires_current_batch_and_newest_same_issue_countercheck(self):
        plan = self.plan(checkpoint=True, finalizing=True)
        for source in ("quote", "daily"):
            plan.record([self.key], source, "absent", 3600)
        self.write_close()
        self.write_nasdaq(12346)
        self.job.review_day(self.db, NEXT, 3, {}, self.stamp, True, plan, self.feed)
        feed = Mock(blocked=set(), closing_batches=[])
        feed.kline.return_value = [replace(make_bar(self.key, NEXT), source="tencent")]
        for hour, day in [(21, NEXT), (22, NEXT), (21, NEXT), (22, "2026-12-29")]:
            self.write_nasdaq(12345, hour, day)
            session_evidence.reconcile(plan, feed, raw_only=True)
            feed.kline.assert_not_called()
            self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        self.write_nasdaq(12345, hour=23)
        session_evidence.reconcile(plan, feed, raw_only=True)
        feed.kline.assert_called_once_with(self.key, NEXT, "Q", raw=True)
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))
        self.assertFalse(self.db.execute("SELECT * FROM checked WHERE ticker=?", (self.key,)).fetchall())

    def test_raw_rechecks_counterevidence_after_request(self):
        plan = self.plan(checkpoint=True)
        for source in ("quote", "daily"):
            plan.record([self.key], source, "absent", 3600)
        self.write_close()
        self.write_nasdaq(12345, hour=21)

        def contradict(*_, **kw):
            self.assertTrue(kw["raw"])
            self.job.remember_history_closes(self.db, NEXT, {self.key: (11, 12346)},
                                             utc(NEXT + "T22:30").timestamp())
            return [replace(make_bar(self.key, NEXT), source="tencent")]

        feed = Mock(blocked=set(), closing_batches=[])
        feed.kline.side_effect = contradict
        session_evidence.reconcile(plan, feed)
        feed.kline.assert_called_once()
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        session_evidence.reconcile(plan, feed)
        feed.kline.assert_called_once()

    def test_untried_history_candidate_keeps_only_its_own_dated_close(self):
        p = self.plan()
        p.record([self.key], "daily", "absent", 300)
        p.record([self.pref], "daily", "mismatch", 300)
        self.write_nasdaq(12346)
        self.job.review_day(self.db, NEXT, 3, {}, self.stamp, True, p, self.feed)
        changes = self.db.total_changes
        prices = {self.key: (11, 12346), self.pref: (4, 1)}
        self.job.remember_history_closes(self.db, NEXT, prices, utc(NEXT + "T22:30").timestamp())
        self.assertEqual(self.db.total_changes, changes)
        self.assertEqual(self.job.next_fallback(self.db, self.stamp, self.schedule), (NEXT, self.key))
        self.write_nasdaq(12345, day="2026-12-29")
        self.feed.history = Mock(return_value=[replace(make_bar(self.key, NEXT), source="market_history")])
        self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(hours=17))
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        # A receipt from a retired issuer must not decide the next issue.
        with self.db:
            self.db.execute("UPDATE checked SET result=replace(result,?,'retired') WHERE source='history_close'",
                            (self.job.identities[self.key].sid,))
        self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(hours=24))
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))

    def partial_close(self, price=11, volume=12345):
        fields = packet("AAPL.OQ", "Apple Inc.")["qt"]["usAAPL.OQ"]
        fields[0], fields[3], fields[5], fields[33], fields[34] = 'v_usAAPL="200', str(price), "0", "0", "0"
        fields[6] = fields[36] = str(volume)
        return ("~".join(fields) + '";').encode()

    def test_corrected_close_reopens_raw_only_after_a_matching_recheck(self):
        self.write_close(volume=12344)
        batch = self.partial_close()
        feed = Mock(blocked=set(), closing_batches=[batch])
        feed.kline.return_value = []
        p = self.plan()
        p.record([self.key], "quote", "absent", 300)
        p.record([self.pref], "quote", "empty", 300)
        p.stock_history(feed, NEXT)
        feed.kline.assert_not_called()
        self.assertIsNone(self.job.next_fallback(self.db, self.stamp, self.schedule))
        # Neither an archived print alone nor a wrong day, a different SID
        # or two different in-flight prints can clear a previous disagreement.
        for batches, changes in [([], {}), ([batch.replace(NEXT.encode(), BASE.encode())], {}),
                                 ([batch], {"securityId": "retired"}),
                                 ([batch, self.partial_close(volume=12344)], {})]:
            self.write_close(**changes)
            feed.closing_batches = batches
            p = self.plan(checkpoint=True)
            p.stock_history(feed, NEXT)
            self.assertNotEqual(p.checked[self.key, "daily"][0], "absent")
            self.assertIsNone(self.job.next_fallback(self.db, self.stamp, self.schedule))
        self.now += timedelta(hours=7, minutes=30)
        feed.closing_batches = [batch]
        feed.kline.side_effect = [[], [replace(make_bar(self.key, NEXT), source="tencent")]]
        p = self.plan(checkpoint=True, finalizing=True)
        p.stock_history(feed, NEXT)
        self.assertEqual(p.checked[self.key, "daily"][0], "absent")
        with patch("market_cap.cached_closes", return_value={self.key: (11, 12345)}):
            session_evidence.reconcile(p, feed)
        self.assertTrue(feed.kline.call_args.kwargs["raw"])
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))

    def test_close_revision_never_downgrades_a_real_daily_mismatch(self):
        self.write_close(volume=12344)
        p = self.plan()
        p.record([self.key], "quote", "absent", 300)
        p.record([self.pref], "quote", "empty", 300)
        self.feed.kline = Mock(return_value=[make_bar(self.key, NEXT)])
        p.stock_history(self.feed, NEXT)
        self.assertEqual(p.checked[self.key, "daily"][0], "mismatch")
        self.feed.closing_batches = [self.partial_close()]
        self.plan(checkpoint=True).stock_history(self.feed, NEXT)
        self.write_close()
        self.feed.kline.return_value = []
        p = self.plan(checkpoint=True)
        p.stock_history(self.feed, NEXT)
        self.assertEqual(p.checked[self.key, "daily"][0], "mismatch")
        self.assertIsNone(self.job.next_fallback(self.db, self.stamp, self.schedule))
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))

    def test_fresh_partial_closes_veto_different_daily_prices_before_archive(self):
        # The updater receives an incomplete trade print before the screener
        # writes it to disk. Both recovery routes must see that same evidence.
        body = self.partial_close(10, 120)
        self.feed.closing_batches = [body]
        bar = replace(make_bar(self.key, NEXT, value=4), volume=1)
        self.feed.kline = Mock(return_value=[bar])
        self.feed.history = Mock(return_value=[bar])
        p = self.plan()
        p.record([self.key], "quote", "absent", 300)
        p.record([self.pref], "quote", "empty", 300)
        p.stock_history(self.feed, NEXT)
        self.assertEqual(p.checked[self.key, "daily"][0], "mismatch")
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        p.record([self.key], "daily", "absent", 300)
        self.job.fill_one(self.db, self.feed, self.schedule, self.now)
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        self.write_close(price=4, volume=1)
        self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(hours=7))
        self.assertIn(self.key, self.job.gaps(self.db, NEXT))
        self.feed.closing_batches = [body.replace(b"2026-12-28", b"2026-12-29")]
        self.job.fill_one(self.db, self.feed, self.schedule, self.now + timedelta(hours=14))
        self.assertNotIn(self.key, self.job.gaps(self.db, NEXT))

    def test_old_six_month_wait_is_recovered_only_for_premature_absences(self):
        self.plan().record([self.key], "daily", "absent", 3600)
        ready = int(utc("2026-12-29T12:00").timestamp())
        for result, attempted, expected in [("absent", self.stamp, (NEXT, self.key)),
                                            ("failed", self.stamp, None), ("absent", ready + 120, None)]:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,'history',?,?)",
                                (NEXT, self.key, result, attempted + 180 * 86400))
            self.assertIsNone(self.job.next_fallback(self.db, ready - 1, self.schedule))
            self.assertEqual(self.job.next_fallback(self.db, ready, self.schedule), expected)

    def test_restart_after_approved_identity_before_scheduler_commit_wakes_only_once(self):
        remember(self.db, "directory_day", NEXT)
        with self.db:
            self.db.executemany("INSERT INTO runs VALUES(?,9,0,NULL,'',0)", [(BASE,), (NEXT,)])
        with patch.object(ids, "review_continuity", return_value={}), \
                patch.object(ids, "reviewed_continuity", return_value={NEXT: (self.key,)}):
            self.job.new_listings(self.db, self.feed, NEXT, self.stamp)
            self.assertEqual(dict(self.db.execute("SELECT day,retry FROM runs")),
                             {BASE: None, NEXT: self.stamp})
            with self.db:
                self.db.execute("UPDATE runs SET retry=NULL")
            self.job.new_listings(self.db, self.feed, NEXT, self.stamp + 1)
            self.assertEqual(dict(self.db.execute("SELECT day,retry FROM runs")), {BASE: None, NEXT: None})
        self.assertFalse(self.feed.calls)

    def test_refreshed_directory_is_used_for_closing_evidence_immediately(self):
        day = "2026-12-29"
        directory = {self.key: dict(name="APPLE INC.", exchange_code="Q", category="equity_candidate"),
                     self.pref: dict(name="Example D", exchange_code="N", category="preferred")}
        self.feed.listings = Mock(return_value=(day, directory))
        self.job.new_listings(self.db, self.feed, day, self.stamp)
        self.assertFalse(self.job.directory_error)
        self.assertEqual(self.job.directory[self.key]["name"], "APPLE INC.")
        self.assertEqual(self.job.directory[self.key]["name"], self.job.identities[self.key].name)
