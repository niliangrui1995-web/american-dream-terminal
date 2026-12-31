"""A failed daily request must not discard a dated close at rollover."""
from datetime import timedelta
import unittest

import close_review
import daily_store as store
import test_historical_daily as historical
from test_updates import NEXT, make_bar


class GapHistory(unittest.TestCase):
    def setUp(self):
        self.case = case = historical.HistoricalDaily()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.f = f = case.f
        # No successful day response yet. Only the bound closing print and
        # the absence of a full quote are known.
        with f.db:
            f.db.execute("DELETE FROM checked WHERE day=? AND source IN ('daily','history')", (NEXT,))
        f.now = historical.ROLL - timedelta(minutes=10)

    def failed_request(self, volume=None):
        f, feed = self.f, self.case.feed
        if volume:
            f.write_nasdaq(volume)
        plan = f.plan(finalizing=True)
        plan.references = [make_bar(f.pref, NEXT)]
        feed.get.return_value = b'{"code":-1,"data":{}}', {}
        with self.assertLogs("daily", "WARNING"):
            plan.stock_history(feed, NEXT)
        review = dict(step=4, market="ready")
        f.job.review_day(f.db, NEXT, 4, review, int(f.now.timestamp()), False, plan, feed, live=True)
        plan.finish()
        receipts = f.plan().checked
        self.assertNotIn((f.key, "daily"), receipts)
        self.assertEqual(receipts[f.key, "daily_problem"][0], "failed")
        self.assertIsNone(f.job.next_fallback(f.db, int(f.now.timestamp()), f.schedule))
        self.assertFalse(close_review.read(f.db, NEXT).get("conflicts", {}).get(f.key))

    def roll(self):
        # The next close arrives before the old retry. Its Nasdaq file
        # replaces the previous day's file before the original bar returns.
        self.case.reply()
        self.case.run_at(historical.ROLL)
        self.f.write_nasdaq(12345, day="2026-12-29")
        self.case.run_at(historical.ROLL + timedelta(minutes=20))
        return store.read_rows(self.f.key, path=self.f.path)

    def test_first_request_failure_still_retains_the_dated_nasdaq_objection(self):
        self.failed_request(13000)
        self.assertFalse(self.roll())
        self.assertIn((self.f.key, "history_close"), self.f.plan().checked)
        self.assertIn(self.f.key, self.f.job.gaps(self.f.db, NEXT))

    def test_missing_independent_batch_does_not_invent_an_objection(self):
        self.failed_request()
        self.assertNotIn((self.f.key, "history_close"), self.f.plan().checked)
        self.assertEqual(self.roll()[0][-2:], (12345, "tencent"))

    def test_blocked_or_invalid_request_preserves_only_a_real_same_day_check(self):
        f = self.f
        plan = f.plan()
        sid = f.job.identities[f.key].sid
        for marker in ("blocked", "invalid"):
            with self.subTest(marker=marker), f.db:
                f.db.execute("DELETE FROM checked WHERE source='history_close'")
                plan.feed_problem([f.key], "daily", marker)
                f.job.remember_history_closes(f.db, "2026-12-29", {f.key: (11, 13000)}, f.stamp)
                self.assertNotIn((f.key, "history_close"), f.plan().checked)
                for delta, quantity in ((0, 13000), (1, 12345), (0, 13000)):
                    f.job.remember_history_closes(f.db, NEXT, {f.key: (11, quantity)}, f.stamp + delta)
                self.assertEqual(f.job._history_close(f.db, NEXT, f.key, sid, None, None), [11, 12345])
                self.assertNotIn((f.key, "daily"), f.plan().checked)
        plan.record([f.key], "daily", "mismatch", 1800)
        f.job.remember_history_closes(f.db, NEXT, {f.key: (11, 13000)}, f.stamp + 2)
        self.assertEqual(f.job._history_close(f.db, NEXT, f.key, sid, None, None), [11, 12345])
        self.assertEqual(f.plan().checked[f.key, "daily"][0], "mismatch")

    def test_unanswered_batch_never_certifies_an_absence_or_creates_a_trade(self):
        f = self.f
        with f.db:
            f.db.execute("DELETE FROM checked WHERE day=?", (NEXT,))
        plan = f.plan()
        for source in ("quote", "daily"):
            plan.feed_problem([f.key], source, "blocked")
        f.job.remember_history_closes(f.db, NEXT, {f.key: (11, 12345)}, f.stamp)
        self.assertEqual({src for key, src in f.plan().checked if key == f.key},
                         {"quote_problem", "daily_problem", "history_close"})
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))
        self.assertIsNone(f.job.next_fallback(f.db, f.stamp, f.schedule))
