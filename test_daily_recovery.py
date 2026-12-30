"""Negative receipts must not permanently suppress a genuine late trading day."""

from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_review
from daily_sources import Feeds, Unavailable
import daily_store as store
from daily_update import DailyUpdater, SessionPlan, metadata, remember
from market_sessions import session_close
from market_snapshot import Snapshot
import screen_data
import security_master as ids
import session_evidence
from test_close_review import DelayedFeed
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
