"""Cross-session tests with independent source rows, identities and CTA receipts."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import close_review
import daily_store as store
from market_snapshot import Snapshot
import point_in_time
from price_basis import QuoteBasis
from read_daily import bars
import security_master as ids
import test_market_integrity as integrity
from test_screen_data import save_events
from test_updates import fixture
from universe import source_symbol

DAY, BEFORE, AFTER = "2026-12-29", "2026-12-28", "2026-12-30"
KEY = "s:EX.A"


class PriorSessions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        fixture(self.root)
        self.path = self.root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(self.path, write=True))
        self.directory = {
            KEY: dict(name="Example Inc Class A", category="equity_candidate", exchange_code="N"),
            "s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
            "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}
        ids.observe(self.path, BEFORE, self.directory)
        self.book = ids.observe(self.path, DAY, self.directory)
        self.append(KEY, BEFORE, 5.015)
        self.append("s:AAPL", DAY, 11)
        self.home = self.root / "screening"
        self.home.mkdir()
        save_events(self.home, end=AFTER)
        self.basis = QuoteBasis(self.home)

    def append(self, key, when, price):
        row = store.DailyBar(key, when, price, price, price, price, 6, "tencent")
        self.assertEqual(store.append(self.db, when, [row], {key}), 1)

    def record(self, when=DAY):
        proof = dict(securityId=self.book[KEY].sid, previous=BEFORE, symbol="EX.A",
                     line=15, last="5.015", volume="6.2")
        close_review.save(self.db, when, dict(step=3, cta=dict(day=when, previous={KEY: proof})))

    def test_same_version_evidence_arrives_then_is_corrected(self):
        self.append(KEY, DAY, 5)
        old = Snapshot(self.path, data_dir=self.root)
        self.assertEqual(self.basis.quotes(old)["quotes"][KEY][:3], [DAY, 5, 5.015])
        self.record()
        snap = old.refreshed()
        self.assertEqual(snap.version, old.version)
        self.assertEqual(snap.issue_stamp, old.issue_stamp)
        self.assertEqual(snap.volume_revision, old.volume_revision)
        self.assertIs(snap.refreshed(), snap)
        self.assertNotIn("priorCloseDays", old.items[KEY])
        self.assertEqual(snap.items[KEY]["priorCloseDays"], [DAY])
        self.assertNotIn("priorCloseDays", snap.items["s:AAPL"])
        self.assertTrue(snap.prior_revision)
        self.assertEqual(json.loads(snap.catalog[0])["priorRevision"], snap.prior_revision)
        quote = self.basis.quotes(snap)
        self.assertEqual(quote["priorRevision"], snap.prior_revision)
        self.assertEqual(quote["quotes"][KEY][:4], [DAY, None, None, None])
        self.assertEqual(json.loads(snap.bars(KEY)[0])["rows"][-1][4:6], [5, 6])
        close_review.save(self.db, DAY, dict(step=3))
        corrected = snap.refreshed()
        self.assertEqual(corrected.prior_revision, "")
        self.assertNotIn("priorCloseDays", corrected.items[KEY])
        self.assertEqual(self.basis.quotes(corrected)["quotes"][KEY][:3], [DAY, 5, 5.015])
        self.assertIsNone(self.basis.quotes(snap)["quotes"][KEY][1])

    def test_a_day_without_a_row_is_not_an_unchanged_price(self):
        self.record()
        snap = Snapshot(self.path, data_dir=self.root)
        self.assertEqual(snap.items[KEY]["priorCloseDays"], [DAY])
        self.assertEqual(self.basis.quotes(snap)["quotes"][KEY][:2], [BEFORE, 5.015])
        self.book = ids.observe(self.path, AFTER, self.directory)
        self.append(KEY, AFTER, 5.5)
        updated = snap.refreshed()
        self.assertEqual(self.basis.quotes(updated)["quotes"][KEY][:4], [AFTER, 5.5, None, None])
        self.assertEqual([r[0] for r in json.loads(updated.bars(KEY)[0])["rows"]], [BEFORE, AFTER])
        self.assertEqual(updated.prior_revision, snap.prior_revision)

    def test_through_day_sid_and_start_all_apply_but_a_hold_cannot_revive_an_old_price(self):
        self.record()
        self.record(AFTER)
        issue = self.book[KEY]
        self.assertEqual(close_review.prior_dates(self.path, self.book, BEFORE), {})
        self.assertEqual(close_review.prior_dates(self.path, self.book, AFTER), {KEY: [DAY, AFTER]})
        for change, expected in [(dict(sid="other"), {}), (dict(start=AFTER), {}),
                                 (dict(status=ids.DIFFERENT), {KEY: [DAY]})]:
            book = {KEY: replace(issue, **change)}
            self.assertEqual(close_review.prior_dates(self.path, book, DAY), expected)
        close_review.save(self.db, DAY, dict(cta=dict(day=BEFORE, previous={})))
        with self.assertRaisesRegex(ValueError, "日期"):
            close_review.prior_dates(self.path, self.book, DAY)

    def test_local_adjusted_exports_do_not_label_an_old_price_as_today(self):
        self.append(KEY, DAY, 5)
        self.record()
        def read(basis):
            columns, result = bars(KEY[2:], data_dir=self.root, dbfile=self.path, basis=basis)
            return [dict(zip(columns, r, strict=True)) for r in result]

        self.assertEqual(read("source")[-1]["close"], 5)
        for basis in ("forward", "backward"):
            rows = read(basis)
            self.assertEqual(rows[0]["close"], 5.015)
            self.assertEqual([rows[-1][k] for k in ("open", "high", "low", "close")], [None]*4)
            self.assertIn("CTA", rows[-1]["review_notes"])
            self.assertEqual(rows[-1]["volume"], 6)
        self.book = ids.observe(self.path, AFTER, self.directory)
        self.append(KEY, AFTER, 5.5)
        save_events(self.home, cash=[(source_symbol(KEY[2:]), AFTER, .5)], end=AFTER)
        self.assertEqual(len(read("source")), 3)
        adjusted = read("forward")
        self.assertEqual([r["close"] for r in adjusted], [5.5])
        self.assertIn("CTA", adjusted[0]["review_notes"])


class PriorArchive(unittest.TestCase):
    def setUp(self):
        f = self.case = integrity.VintageTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.payload["history"] = {"priorCloseOnly": ["Y"]}
        f.pool["Y"]["priorCloseDays"] = [f.day]
        f.payload["rows"][0].update(rps50=None, rps120=None, status="review", issues=["CTA 仅有前收"])

    def test_replay_retains_the_volume_and_withholds_the_carried_price(self):
        f = self.case
        f.payload["history"].update(f.record())
        f.payload["total"] = len(f.pool)
        self.assertTrue(point_in_time.archived(f.root, f.payload))
        rows = {r["symbol"]: r for r in point_in_time.replay(f.root, f.day)["rows"]}
        self.assertEqual((rows["Y"]["volume"], rows["Y"]["close"]), (100, None))
        self.assertEqual(rows["X"]["close"], 10)
        self.assertEqual(f.payload["rows"][0]["close"], 10)
        f.payload["history"]["priorCloseOnly"] = []
        self.assertFalse(point_in_time.archived(f.root, f.payload))

    def test_missing_or_inconsistent_issues_cannot_be_archived(self):
        f = self.case
        f.payload["history"]["missingDaily"] = ["Y"]
        with self.assertRaisesRegex(ValueError, "待补"):
            f.record()
        f.payload["history"]["missingDaily"] = []
        f.payload["rows"][0]["rps50"] = 60.
        with self.assertRaisesRegex(ValueError, "前收"):
            f.record()
        f.payload["history"]["priorCloseOnly"] = []
        with self.assertRaisesRegex(ValueError, "前收"):
            f.record()
        self.assertFalse(point_in_time.path(f.root).is_file())
