"""A missing ex-date cannot leave older, cross-event ranks available to a formula."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from corporate_actions import Actions
import point_in_time
from price_basis import checked_rows
from screen_data import save_json
import screener
import test_missing_trade_screen as fixtures
from test_screen_data import save_events
import verify_screen

BASE, MON, TUE, WED, THU = ("2026-12-" + d for d in ("24", "28", "29", "30", "31"))


class HeldExDates(unittest.TestCase):
    def setUp(self):
        self.book = Actions(Path(self.enterContext(TemporaryDirectory())))
        self.book.through = THU
        self.rows = [[d, 10, 10, 10, 10, 100] for d in (BASE, MON, THU)]

    def plan(self, **kwargs):
        return checked_rows(self.book, "QA", self.rows, BASE, **kwargs)

    def test_cash_on_consecutive_absent_dates_requires_each_days_trade_evidence(self):
        self.book.cash["QA"].update({TUE: .5, WED: .2})
        ordinary = self.plan()
        self.assertEqual(ordinary.held_steps, ())
        self.assertFalse(ordinary.events)
        self.assertEqual([d for d, _ in ordinary.issues], [TUE, WED])
        self.assertEqual(self.plan(prior_days=[TUE]).held_steps, (TUE,))
        self.assertEqual(self.plan(missing_days=[WED]).held_steps, (WED,))
        mixed = self.plan(prior_days=[TUE, WED], missing_days=[WED])
        self.assertEqual(mixed.held_steps, (TUE, WED))
        self.assertEqual(mixed.response(), ordinary.response())
        self.assertEqual(self.plan(prior_days=["2026-12-25"]).held_steps, ())

    def test_ex_date_has_a_source_bar_and_cash_uses_the_previous_real_close(self):
        self.book.cash["QA"][THU] = .5
        for volume in (0, 100):
            self.rows[-1][5] = volume
            plan = self.plan(prior_days=[THU] if volume else [])
            self.assertEqual(plan.held_steps, ())
            self.assertEqual([(e[3], e[4]) for e in plan.events], [("cash", THU)])

    def test_reverse_split_with_missing_ex_date_cannot_be_shifted_to_the_next_open(self):
        self.book.splits["QA"][TUE] = 2.
        self.rows[-1][1:5] = [20]*4
        for cash in ({}, {TUE: .1}):
            self.book.cash["QA"] = cash
            self.assertEqual(self.plan().held_steps, ())
            for kwargs in (dict(prior_days=[TUE]), dict(missing_days=[TUE])):
                plan = self.plan(**kwargs)
                self.assertFalse(plan.events)
                self.assertEqual(plan.held_steps, (TUE,))


class ArchivedRanks(unittest.TestCase):
    def test_late_dividend_on_a_missing_trade_day_blocks_a_previously_verified_rank(self):
        f = fixtures.MissingTradeScreen()
        self.addCleanup(f.doCleanups)
        f.setUp()
        s = f.screen
        # The first publication predates both the trade receipt and the action.
        f.archive.unlink()
        first = f.advance()[0]
        f.fixture.days.append(first)
        f.publish_dates([])
        s.formula("C>0;", strict=False)
        clock = SimpleNamespace(time=lambda: point_in_time.end_of(first)-100,
                                gmtime=time.gmtime, strftime=time.strftime)
        with patch.object(screener, "time", clock):
            old = s.case.run_case()["rows"][2]["rps50"]
        self.assertIsNotNone(old)
        # Move beyond the recent-history guard. The old rank crosses the
        # missing ex-date, while the current 50-session return is unaffected.
        save_json(f.archive, {"ZZXC": f.print})
        day = f.advance(300)[-1]
        save_events(s.root, cash=[("ZZXC", f.gap, .5)], end=day)
        s.ready(day)
        s.formula("强度:=EXTDATA_USER(3,0); 跨除息:=REF(强度,300); 跨除息>=0;", strict=False)
        report = s.case.run_case()
        row = report["rows"][2]
        self.assertEqual(report["history"]["priorDays"], 1)
        self.assertIsNotNone(row["rps50"])
        self.assertEqual(row["values"], [row["rps50"] * 10, None, None])
        self.assertEqual(row["status"], "review")
        row["values"][1] = old * 10
        with self.assertRaisesRegex(ValueError, "ZZXC .*独立复算"):
            verify_screen.verify(s.snap, root=s.root, source=s.case.src, report=report)
