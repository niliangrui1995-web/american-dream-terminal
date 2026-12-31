"""Offline restarts between a missing directory and the first stock pass."""
from unittest import TestCase
from unittest.mock import patch

import daily_store as store
from daily_sources import Unavailable
from daily_update import DailyUpdater, SessionPlan
import security_master as ids
import test_close_review as staged
from test_updates import BASE, NEXT, utc


BOOK = {"s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
        "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}


class DirectoryWakeup(TestCase):
    def setUp(self):
        self.f = f = staged.StagedJob()
        f.setUp()
        self.addCleanup(f.doCleanups)
        ids.observe(f.path, BASE, BOOK)
        f.feed.market_ready = True

    def tick(self, when, directory=None, items=BOOK):
        f = self.f
        f.feed.calls.clear()

        def listings():
            self.assertIsNotNone(directory, "duplicate directory request")
            return directory, items

        f.feed.listings = listings
        f.refresh()
        self.job = DailyUpdater(f.snap, f.refresh, feeds=lambda *_: f.feed)
        self.job.run(utc(when))
        return self.job.status()

    def delayed(self):
        for t, asof in (("28T21:30", BASE), ("28T23:00", "2026-12-29"),
                        ("28T23:45", None), ("29T01:15", None)):
            state = self.tick("2026-12-" + t, asof)
            self.assertEqual(state["stocks"], 0)
            self.assertFalse({"market", "quotes"} & {c[0] for c in self.f.feed.calls})
        self.assertEqual(self.job.next_tick, utc("2026-12-29T02:00").timestamp())

    def test_first_eligible_pass_checks_market_without_advancing_review(self):
        self.delayed()
        state = self.tick("2026-12-29T02:00", NEXT)
        self.assertEqual(self.f.feed.calls, [("market", NEXT, set(BOOK))])
        self.assertEqual((state["stocks"], state["step"]), (2, 2))
        self.assertIsNone(state["review"]["market"])
        self.assertEqual(self.job.next_tick, self.f.night.timestamp())
        self.tick("2026-12-29T02:01")
        self.assertFalse(self.f.feed.calls)
        state = self.tick("2026-12-29T06:00")
        self.assertEqual((state["step"], state["review"]["market"], state["review"]["primary"]),
                         (3, "ready", 2))
        self.assertEqual(state["review"]["compared"], 0)
        self.assertFalse(self.f.feed.calls)

    def test_restart_after_directory_commit_resumes_once_even_when_market_is_late(self):
        self.delayed()
        with patch.object(SessionPlan, "stocks", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.tick("2026-12-29T02:00", NEXT)
        self.f.feed.market_ready = False
        state = self.tick("2026-12-29T02:05")
        self.assertEqual(self.f.feed.calls, [("market", NEXT, set(BOOK)), ("quotes", NEXT, set(BOOK))])
        self.assertEqual(state["stocks"], 2)
        self.tick("2026-12-29T02:06")
        self.assertFalse(self.f.feed.calls)
        self.f.feed.market_ready = True
        self.tick("2026-12-29T06:00")
        self.assertEqual(self.f.feed.calls, [("market", NEXT, set(BOOK))])

    def test_stock_wakeup_does_not_consume_or_postpone_index_retry(self):
        self.f.feed.fail = True
        self.delayed()
        self.f.feed.fail = False
        state = self.tick("2026-12-29T02:00", NEXT)
        self.assertEqual(self.f.feed.calls, [("market", NEXT, set(BOOK))])
        self.assertEqual((state["stocks"], state["indices"]), (2, 1))
        self.assertEqual(self.job.next_tick, utc("2026-12-29T04:15").timestamp())
        self.assertEqual(self.tick("2026-12-29T04:15")["indices"], 3)
        self.assertEqual([c[0] for c in self.f.feed.calls], ["cnyes", "tail"])

    def test_first_directory_during_cross_check_uses_the_file_immediately(self):
        self.tick("2026-12-29T06:00", BASE)
        state = self.tick("2026-12-29T08:30")
        self.assertEqual((state["review"]["market"], state["stocks"]), ("waiting", 0))
        self.assertFalse(self.f.feed.calls)
        state = self.tick("2026-12-29T09:00", NEXT)
        self.assertEqual((state["step"], state["review"]["market"], state["stocks"]), (3, "ready", 2))
        self.assertEqual(self.f.feed.calls, [("market", NEXT, set(BOOK))])
        self.tick("2026-12-29T09:30")
        self.assertFalse(self.f.feed.calls)

    def test_outage_after_wakeup_keeps_the_next_regular_opportunity(self):
        self.delayed()
        with patch.object(self.f.feed, "stocks", side_effect=Unavailable("offline")) as market, \
                patch.object(self.f.feed, "quotes", side_effect=Unavailable("offline")) as quotes:
            self.assertEqual(self.tick("2026-12-29T02:00", NEXT)["stocks"], 0)
            self.tick("2026-12-29T02:01")
            market.assert_called_once()
            quotes.assert_called_once()
        self.assertEqual(self.tick("2026-12-29T04:15")["stocks"], 2)
        self.assertEqual(self.f.feed.calls, [("quotes", NEXT, set(BOOK))])
        self.assertEqual(self.tick("2026-12-29T06:00")["review"]["compared"], 2)

    def test_new_year_weekend_waits_for_exact_directory_and_keeps_identity_holds(self):
        for day in (NEXT, "2026-12-29", "2026-12-30"):
            self.tick(day + "T21:30", day)
        day = "2026-12-31"
        for stamp, asof in (("2026-12-31T21:30", "2026-12-30"), ("2026-12-31T23:00", "2027-01-04"),
                            ("2026-12-31T23:45", None), ("2027-01-01T01:15", None)):
            self.assertEqual(self.tick(stamp, asof)["stocks"], 0)
        wrong = {**BOOK, "s:AAPL": dict(BOOK["s:AAPL"], name="Another Company Inc.")}
        state = self.tick("2027-01-01T02:00", day, wrong)
        self.assertEqual((state["day"], state["stocks"], state["identityHolds"]), (day, 1, ["s:AAPL"]))
        self.assertEqual(self.f.feed.calls, [("market", day, {"s:ABR$D"})])
        state = self.tick("2027-01-02T08:00")
        self.assertEqual((state["day"], state["step"]), (day, 3))
        self.assertFalse(self.f.feed.calls)
        self.assertEqual(self.tick("2027-01-04T13:30")["step"], 4)
        self.assertFalse(self.f.feed.calls)
        with store.connect(self.f.path) as db:
            self.assertEqual(dict(db.execute("SELECT day,count(*) FROM bars GROUP BY day")),
                             {NEXT: 5, "2026-12-29": 5, "2026-12-30": 5, day: 4})

    def test_existing_directory_and_real_stock_gap_keep_session_cooldown(self):
        self.f.feed.market_ready = False
        self.f.feed.gap = "s:AAPL"
        state = self.tick("2026-12-28T21:30", NEXT)
        self.assertEqual(state["stocks"], 1)
        self.f.feed.market_ready = True
        self.f.feed.gap = None
        state = self.tick("2026-12-28T21:31")
        self.assertEqual((state["stocks"], self.f.feed.calls), (1, []))
        self.assertEqual(self.job.next_tick, utc("2026-12-28T21:50").timestamp())
