"""SLBT's dated listing labels must neither change bar units nor authorize other shares."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

import numpy as np

from corporate_actions import Actions
import daily_sources as src
import market_cap
from market_sessions import session_close
from price_basis import checked_rows
import security_master as ids
from test_listing_continuity import BASE, MON, RECLASSIFIED, SHARES, SLBT, TUE, WED, edition
from test_screen_data import save_events
from verify_rules import adjusted_inputs


CLASS_B = RECLASSIFIED.replace("Class A", "Class B")
LOCAL = "合成中文名"
CODE = "SLBT.OQ"
ORIGINAL = [[TUE, "1", "1", "1", "1", "4000"], [WED, "20", "20", "20", "20", "4000"]]


def fields(day, display, english, code=CODE):
    price = "20" if day == WED else "1"
    result = [""] * 73
    for i, value in {0: "200", 1: display, 2: code, 3: price, 5: price, 6: "4000",
                     30: day + " 16:05:00", 33: price, 34: price, 35: "USD", 36: "4000",
                     46: english, 56: "GP"}.items():
        result[i] = value
    return result


class DatedSLBT(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        db = self.root / "updates/daily.sqlite3"
        original = ids.observe(db, BASE, *edition(BASE))[SLBT]
        with patch.object(ids, "_review_continuity", return_value={}):
            for day in (MON, TUE):
                ids.observe(db, day, *edition(day))
        self.assertIn(SLBT, ids.review_continuity(db, TUE)[TUE])
        self.before = ids.directory(db, TUE, exact=True)[1][SLBT]
        self.after = ids.observe(db, WED, *edition(WED))[SLBT]
        self.assertEqual((self.before.name, self.after.name), (SHARES, RECLASSIFIED))
        self.assertEqual({original.sid}, {self.before.sid, self.after.sid})
        self.feed = src.Feeds(Event(), self.root)
        self.addCleanup(self.feed.close)

    def daily(self, issue, day, display, english, *, code=CODE, raw=True, rows=ORIGINAL):
        # The qt header can describe Wednesday even when requesting Tuesday.
        key = "us" + CODE
        payload = {"qt": {key: fields(WED, display, english, code)}, "day": rows,
                   "qfqday": [[TUE, "20", "20", "20", "20", "200"]]}
        result = {"code": 0, "data": {key: payload}}
        self.feed.get = Mock(return_value=(json.dumps(result).encode(), {}))
        return self.feed.kline(SLBT, day, "Q", raw=raw, issue=issue)

    def close(self, issue, day, display, english, code=CODE):
        line = 'v_usSLBT="' + "~".join(fields(day, display, english, code)) + '"'
        return src.parse_quotes(line.encode("gb18030"), session_close(day),
                                {"SLBT": SLBT}, issues={SLBT: issue})[0]

    def test_late_daily_and_close_keep_the_requested_days_units(self):
        for day, issue, price in ((TUE, self.before, 1.), (TUE, self.after, 1.), (WED, self.after, 20.)):
            for label in (SHARES, RECLASSIFIED):
                for display in (LOCAL, SHARES, RECLASSIFIED, "SL Science Holding Limited"):
                    with self.subTest(day=day, issue=issue.name, display=display, label=label):
                        for method in ("close", "raw", "daily"):
                            with self.subTest(method=method):
                                if method == "close":
                                    bars = self.close(issue, day, display, label)
                                else:
                                    bars = self.daily(issue, day, display, label, raw=method == "raw")
                                    self.assertFalse(self.feed.rejected_daily)
                                self.assertEqual([(b.day, b.close, b.volume) for b in bars], [(day, price, 4000.)])
        self.assertFalse(self.daily(self.before, TUE, LOCAL, RECLASSIFIED, rows=ORIGINAL[1:]))
        self.assertFalse(self.feed.rejected_daily)

    def test_contradictory_class_symbol_or_market_never_authorizes_a_bar(self):
        for day, issue in ((TUE, self.before), (WED, self.after)):
            for display, english, code in ((LOCAL, CLASS_B, CODE), (SHARES, CLASS_B, CODE),
                                           (CLASS_B, RECLASSIFIED, CODE), (LOCAL, SHARES, "SLBT.N"),
                                           (LOCAL, RECLASSIFIED, "OTHER.OQ")):
                with self.subTest(day=day, display=display, english=english, code=code):
                    self.assertFalse(self.close(issue, day, display, english, code))
                    self.assertFalse(self.daily(issue, day, display, english, code=code))
                    self.assertEqual(self.feed.rejected_daily, {(SLBT, day)})

    def test_alias_is_scoped_to_the_conversion_dates_and_original_security(self):
        # A matching ID alone cannot prove the directory's decision took place.
        unreviewed = ids.make_issue(SLBT, edition(BASE)[0][SLBT], self.before.cik, start=self.before.start)
        self.assertEqual(unreviewed.sid, self.before.sid)
        for day, issue, label in (
            (MON, self.before, RECLASSIFIED), ("2026-12-31", self.after, SHARES),
            (TUE, unreviewed, RECLASSIFIED),
            (TUE, replace(self.before, status=ids.DIFFERENT), RECLASSIFIED),
            (TUE, replace(self.before, cik=12345), RECLASSIFIED),
            (WED, replace(self.after, sid="unrelated"), SHARES),
            (WED, ids.make_issue(SLBT, edition(WED)[0][SLBT], self.after.cik, start=WED), SHARES),
        ):
            for display in (LOCAL, label):
                with self.subTest(day=day, issue=issue, display=display):
                    self.assertFalse(src.quote_matches(issue, day, SLBT, "SLBT", "OQ", display, english=label))

    def test_nasdaq_explicit_class_conflict(self):
        for issue in (self.before, self.after):
            with self.subTest(label=issue.name):
                self.assertFalse(market_cap._same_listing(issue.name, CLASS_B))

    def test_same_issuer_different_instrument_cannot_use_the_class_a_exception(self):
        for day, issue in ((TUE, self.before), (WED, self.after)):
            for other in ("Class A-1", "Class AA", "Series A", "Class A Ordinary Shares Warrants"):
                remote = RECLASSIFIED.replace("Class A Ordinary Shares", other)
                with self.subTest(day=day, remote=remote):
                    self.assertFalse(self.close(issue, day, LOCAL, remote))
                    self.assertFalse(self.daily(issue, day, LOCAL, remote))
                    self.assertFalse(market_cap._same_listing(issue.name, remote))

    def test_only_the_effective_split_changes_the_lookback_window(self):
        save_events(self.root, splits=[("SLBT", WED, "1:20")], end=WED)
        book = Actions(self.root)
        rows = [[MON, 1., 1., 1., 1., 4000.], [TUE, 1., 1., 1., 1., 4000.],
                [WED, 20., 20., 20., 20., 4000.]]
        self.assertFalse(checked_rows(book, "SLBT", rows[:2], BASE).events)
        plan = checked_rows(book, "SLBT", rows, BASE)
        self.assertFalse(plan.issues)
        data = dict(zip("ohlcv", np.array([row[1:] for row in rows]).T, strict=True))
        prices, shares = plan.arrays(len(rows))
        independent, _ = adjusted_inputs(data, 0, len(rows), plan.events)
        for result in ((prices * data["c"], shares * data["v"]), (independent["C"], independent["VOL"])):
            self.assertEqual(list(result[0]), [20., 20., 20.])
            self.assertEqual(list(result[1]), [200., 200., 4000.])
        # A feed that has already restated Tuesday must not be adjusted again.
        rows[1] = [TUE, 20., 20., 20., 20., 200.]
        self.assertTrue(checked_rows(book, "SLBT", rows, BASE).issues)
