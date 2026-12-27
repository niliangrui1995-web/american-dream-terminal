"""Regression cases for trusted starter dates, duplicate records and finite-window arithmetic."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from daily_update import DailyUpdater
from daily_store import DailyBar
import init_data
import security_master
import terminal
from tdx_engine import compile_rules, evaluate
from test_updates import BASE, NEXT, FakeFeeds, utc


class SourceDateTests(unittest.TestCase):
    def initialize(self, root, date):
        class Feed(FakeFeeds):
            asof=date
            def listings(self):
                return self.asof, {"s:AAPL":dict(name="Apple Inc.",category="equity_candidate",exchange_code="Q")}
        init_data.bootstrap(root,3,utc("2026-12-27T11:00"),Feed)
        folder=root/"data"
        dbfile=folder/"updates/daily.sqlite3"
        snapshot=terminal.Snapshot(dbfile,data_dir=folder)
        updater=DailyUpdater(snapshot,lambda:None,directory=Feed(None,folder).listings()[1],feeds=Feed)
        updater.run(utc("2026-12-28T13:30"))
        return dbfile, updater, Feed

    def test_exact_initial_directory_is_usable_before_the_following_open(self):
        with TemporaryDirectory() as tmp:
            dbfile, updater, _ = self.initialize(Path(tmp),BASE)
            self.assertEqual(updater.status()["step"],4)
            self.assertEqual(security_master.directory(dbfile,BASE,exact=True)[0],BASE)

    def test_the_first_increment_does_not_backdate_a_directory_for_a_different_session(self):
        for original in ("2026-12-23",NEXT):
            with self.subTest(original=original), TemporaryDirectory() as tmp:
                try:
                    dbfile, updater, feed = self.initialize(Path(tmp),original)
                except ValueError:
                    continue
                feed.asof=NEXT
                updater.run(utc("2026-12-28T21:30"))
                self.assertEqual(security_master.directory(dbfile,BASE,exact=True),("",{}))

    def test_duplicate_conflicting_prices_cannot_depend_on_insertion_order(self):
        rows=[DailyBar("s:QA",BASE,10,12,9,10,100,"QA"),DailyBar("s:QA",BASE,10,12,9,11,100,"QA"),
              DailyBar("i:SPX",BASE,120,120,120,120,None,"QA")]
        directory={"s:QA":dict(name="QA Inc.",category="equity_candidate",exchange_code="Q"),
                   "i:SPX":dict(name="Index",category="index",exchange_code="")}
        with TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                init_data.save(Path(tmp),directory,rows)


class FiniteWindowTests(unittest.TestCase):
    def test_expired_high_prices_do_not_invert_a_moving_average_signal(self):
        last=[1.,.9,1.2]
        # A smooth synthetic descent with no daily ratios outside [0.75,1.11].
        prior=np.random.default_rng(0).uniform(.9,1.1,(425,400))[-1]*np.geomspace(1e16,1,400)
        rules=compile_rules("A1:=MA(C,3);C>A1;")
        for history in ([],prior[:3],prior):
            with self.subTest(history=len(history)):
                close=np.asarray([list(history)+last])
                result=evaluate(rules,{"C":close},{})
                self.assertAlmostEqual(result["A1"][0],sum(last)/3,places=12)
                self.assertEqual(result[""][0],1.)


if __name__=="__main__":
    unittest.main()
