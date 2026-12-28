"""Adjacent trading days, approval gates and stock identity in the review panel."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np

import point_in_time as history
import screen_review as review


class ReviewTests(unittest.TestCase):
    days = ("2026-12-22", "2026-12-23", "2026-12-24", "2026-12-28")

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def report(self, day, statuses=("pass", "fail", "pass"), *, strategy="test", serial=1):
        return dict(day=day, generated=history.end_of(day)-20+serial, signature=str(serial),
                    preliminary=False, step=4, eventsThrough=day,
                    meta=dict(strategyId=strategy, branches={"MRGC": [], "SXHCG": []}),
                    rows=[dict(symbol=name, securityId="issue-"+name, first="2025-01-01",
                               last=day, status=status, volume=50, close=10, issues=[],
                               hits=[["MRGC"], ["SXHCG"], ["MRGC", "SXHCG"]][i] if status=="pass" else [],
                               rps50=[85., 95., 95.][i], rps120=97., rps250=None)
                          for i, (name, status) in enumerate(zip("ABC", statuses))])

    def save(self, r, *, legacy=False, fail=False):
        def commit(edition, db):
            r["history"] = edition
            review.record(db, r)
            if fail:
                raise ValueError("abort")

        pool = {row["symbol"]: dict(name=row["symbol"], securityId=row["securityId"]) for row in r["rows"]}
        return history.publish(self.root, SimpleNamespace(directory_day=r["day"]), pool, {}, r,
                               before_commit=None if legacy else commit)

    def build(self, r):
        days = self.days[:self.days.index(r["day"])+1]
        n = 250*len(r["rows"])
        x = dict(h=np.full(n, 20.), l=np.full(n, 16.), v=np.ones(n), c=np.full(n, 18.))
        return review.build(self.root, r, days, x, np.arange(0, n+1, 250))

    def test_adjacent_sessions_include_early_close_and_holiday_weekend(self):
        for day in self.days[:-1]:
            self.save(self.report(day))
        result = self.build(self.report(self.days[-1], ("pass", "pass", "fail")))
        self.assertEqual(result["priorDay"], "2026-12-24")
        self.assertTrue(result["comparable"])
        a, b, c = [result["items"]["issue-"+name] for name in "ABC"]
        self.assertEqual([a["streak"], b["streak"]], [4, 1])
        self.assertEqual([a["previousPath"], b["previousPath"], c["previousPath"]], [1, 0, 3])
        self.assertEqual(a["previousRanks"], [3, 1, None])
        self.assertEqual(b["ranks"], [1, 1, None])
        self.assertEqual(c["previousRps"], [950, 970, None])
        self.assertNotIn("streak", c)
        self.assertAlmostEqual(a["highGap"], -.1)
        self.assertAlmostEqual(a["drawdown"], .2)
        self.assertEqual(result["series"]["issue-C"][0][:5], [self.days[2], 3, 950, 970, None])
        self.assertEqual(result["seriesDigest"], history.checksum(result["series"]))

    def test_old_verdict_preview_import_and_same_day_are_never_backfilled(self):
        self.save(self.report(self.days[0]), legacy=True)
        preview = self.report(self.days[1])
        preview["preliminary"] = True
        self.save(preview)
        self.save(self.report(self.days[3]))
        result = self.build(self.report(self.days[3]))
        self.assertFalse(result["comparable"])
        self.assertEqual(result["series"], {})
        self.assertIsNone(result["items"]["issue-A"]["previousStatus"])

    def test_no_gap_bridging_and_no_comparison_across_strategies(self):
        self.save(self.report(self.days[1]))
        now = self.report(self.days[3])
        result = self.build(now)
        self.assertEqual(result["reason"], "missing")
        self.assertEqual(result["items"]["issue-A"]["streak"], 1)
        self.save(self.report(self.days[2], strategy="other"))
        result = self.build(now)
        self.assertFalse(result["comparable"])
        self.assertEqual(result["reason"], "strategy")
        self.assertEqual([x[0] for x in result["series"]["issue-A"]], [self.days[1]])

    def test_newest_known_verified_edition_only_once_and_no_future_leak(self):
        first = self.report(self.days[2])
        self.save(first)
        later = self.report(self.days[2], ("fail", "pass", "pass"), serial=2)
        self.save(later)
        self.save(dict(later, generated=later["generated"]+12))
        now = self.report(self.days[3])
        self.assertEqual(set(self.build(now)["series"]), {"issue-B", "issue-C"})
        previous = self.build(dict(now, generated=first["generated"]))
        self.assertEqual(set(previous["series"]), {"issue-A", "issue-C"})
        self.assertEqual(len(previous["series"]["issue-C"]), 1)
        self.assertFalse(self.build(dict(now, generated=first["generated"]-1))["comparable"])

    def test_identity_boundary_never_paints_a_reused_ticker(self):
        self.save(self.report(self.days[2]))
        r = self.report(self.days[3])
        r["rows"][0]["securityId"] = "replacement"
        r["rows"][2]["continuityFrom"] = self.days[3]
        result = self.build(r)
        self.assertEqual(result["series"], {})
        self.assertEqual(result["items"]["replacement"]["previousPath"], 0)
        self.assertEqual(result["departed"], [dict(securityId="issue-A", symbol="A", previousPath=1)])
        self.assertEqual(result["items"]["issue-C"]["streak"], 2)

    def test_archive_rollback_and_changed_signal_are_not_silently_accepted(self):
        r = self.report(self.days[2])
        with self.assertRaisesRegex(ValueError, "abort"):
            self.save(r, fail=True)
        self.assertFalse(self.build(self.report(self.days[3]))["comparable"])
        self.save(r)
        with closing(sqlite3.connect(history.path(self.root))) as db, db:
            db.execute("UPDATE review_editions SET picks='[]'")
        with self.assertRaisesRegex(ValueError, "信号校验"):
            self.build(self.report(self.days[3]))
        with self.assertRaisesRegex(ValueError, "信号不一致"):
            self.save(r)

    def test_no_same_day_drawdown_no_imputed_or_short_window(self):
        x = dict(h=np.ones(250)*10, l=np.ones(250)*10, c=np.ones(250)*10, v=np.ones(250))
        x["h"][-1] = 50.
        self.assertEqual(review._risks(x, 0, 250), dict(drawdown=0, highGap=-.8))
        self.assertEqual(review._risks(x, 131, 250), {})
        self.assertEqual(review._risks(x, 130, 250), dict(drawdown=0))
        x["v"][-3] = 0
        self.assertEqual(review._risks(x, 0, 250), {})
