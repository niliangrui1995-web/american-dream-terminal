"""Dated CTA evidence affects only the quote or action using that price."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import audit_market
from corporate_actions import Actions
import daily_store as store
from market_snapshot import Snapshot
from price_basis import QuoteBasis, checked_rows, last_pair
import test_cloud_ledger as cloud
import test_cta_review as receipts
from test_screen_data import save_events
from test_updates import BASE, NEXT, fixture, make_bar

DAY, AFTER, LATER = "2026-12-29", "2026-12-30", "2026-12-31"
KEY = "s:AAPL"


class DatedBasisTests(unittest.TestCase):
    def setUp(self):
        self.book = Actions(Path(self.enterContext(TemporaryDirectory())))
        self.book.through = LATER
        self.rows = [[d, c, c, c, c, 100] for d, c in
                     [(BASE, 10), (NEXT, 10), (DAY, 10), (AFTER, 11), (LATER, 12)]]

    def test_closing_price_and_comparison_recover_independently(self):
        for end, expected in [(2, [NEXT, 10, 10, 10]), (3, [DAY, None, None, None]),
                              (4, [AFTER, 11, None, None]), (5, [LATER, 12, 11, 11])]:
            pair = last_pair(self.rows[:end], prior_days=[DAY])
            self.assertEqual(pair[:4], expected)
            self.assertEqual("CTA" in pair[4], end in (3, 4))
        self.assertEqual(last_pair(self.rows[2:3], prior_days=[DAY])[:4], [DAY, None, None, None])

    def test_no_bar_and_zero_volume_between_trades_still_block_a_reference(self):
        self.rows[2][5] = 0
        for rows in (self.rows, self.rows[:2]+self.rows[3:]):
            self.assertEqual(last_pair(rows[:-1], prior_days=[DAY])[:4], [AFTER, 11, None, None])
            self.assertEqual(last_pair(rows, prior_days=[DAY])[:4], [LATER, 12, 11, 11])
        self.assertEqual(last_pair(self.rows[:3], prior_days=[DAY])[:4], [NEXT, 10, 10, 10])

    def test_action_dependencies_include_missing_bars_and_carry_through_zero_placeholders(self):
        self.book.cash["QA"][AFTER] = .5
        for rows in (self.rows, self.rows[:2]+self.rows[3:]):
            self.assertTrue(checked_rows(self.book, "QA", rows, BASE).events)
            plan = checked_rows(self.book, "QA", rows, BASE, prior_days=[DAY])
            self.assertFalse(plan.events)
            self.assertTrue(any("CTA" in reason for _, reason in plan.issues))
            self.assertEqual(last_pair(rows, plan, prior_days=[DAY])[:4], [LATER, 12, 11, 11])
        self.rows[2][5] = 0
        for marked in (NEXT, DAY):
            self.assertFalse(checked_rows(self.book, "QA", self.rows, BASE, prior_days=[marked]).events)
        # A dividend uses the previous close, not the ex-date opening price.
        self.assertTrue(checked_rows(self.book, "QA", self.rows, BASE, prior_days=[AFTER]).events)

    def test_split_uses_both_sides_of_the_boundary_and_can_block_same_day_cash(self):
        self.book.splits["QA"][AFTER] = .5
        self.book.cash["QA"][AFTER] = .5
        self.rows[3][1:5] = [4.5]*4
        for rows in (self.rows, self.rows[:2]+self.rows[3:]):
            self.assertEqual(len(checked_rows(self.book, "QA", rows, BASE).events), 2)
            for marked in (DAY, AFTER):
                plan = checked_rows(self.book, "QA", rows, BASE, prior_days=[marked])
                self.assertFalse(plan.events)
                self.assertTrue(any("CTA" in reason for _, reason in plan.issues))
            self.assertEqual(len(checked_rows(self.book, "QA", rows, BASE, prior_days=[LATER]).events), 2)

    def test_an_unverified_split_cannot_change_earlier_dividends_through_share_units(self):
        self.book.cash["QA"].update({NEXT: .5, LATER: .1})
        self.book.splits["QA"][AFTER] = .5
        self.rows[3][1:5] = [5]*4
        for raw in (5, 10):
            self.rows[2][1:5] = [raw]*4
            plan = checked_rows(self.book, "QA", self.rows, BASE, prior_days=[DAY])
            self.assertEqual([(r[3], r[4]) for r in plan.events], [("cash", LATER)])
            self.assertTrue(plan.issues)
            missing = checked_rows(self.book, "QA", self.rows[:3]+self.rows[4:], BASE, prior_days=[AFTER])
            self.assertFalse(missing.events)  # The later cash reference also crosses the missing session.
            self.assertTrue(missing.issues)


class QuoteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.files = fixture(self.root)
        self.home = self.root / "screening"
        self.home.mkdir()
        save_events(self.home, end=LATER)
        self.path = self.root / "updates/daily.sqlite3"
        self.pricing = QuoteBasis(self.home)
        self.snap = self.append(DAY, 10)

    def append(self, day, close):
        with store.connect(self.path, write=True) as db:
            row = make_bar(KEY, day, close)
            self.assertEqual(store.append(db, day, [row], {KEY}), 1)
        return Snapshot(self.path, data_dir=self.root)

    def check_pair(self, snap, expected):
        snap.items[KEY]["priorCloseDays"] = [DAY]
        snap.prior_revision = "cta-day"
        catalog = self.pricing.quotes(snap)
        self.assertEqual(catalog["priorRevision"], snap.prior_revision)
        pair = catalog["quotes"][KEY]
        ledger = self.pricing.ledger(snap, KEY)
        self.assertEqual(ledger["priorCloseDays"], [DAY])
        self.assertEqual(ledger["pair"], pair)
        self.assertEqual(pair[:4], expected)
        self.assertEqual(bool(pair[4]), expected[2] is None)
        return ledger

    def test_quote_cache_and_audit_track_evidence_without_changing_bars(self):
        raw = self.snap.bars(KEY)
        self.assertEqual(self.pricing.quotes(self.snap)["quotes"][KEY][1], 10)
        self.check_pair(self.snap, [DAY, None, None, None])
        self.assertEqual(self.snap.bars(KEY), raw)
        report = audit_market.audit(self.snap, self.home, self.files["s"][0])
        self.assertEqual(report["counts"]["priorCloseOnly"], 1)
        bad = self.pricing.quotes(self.snap)
        bad["quotes"][KEY][1] = 10
        with patch.object(QuoteBasis, "quotes", return_value=bad), patch.object(
                audit_market, "QuoteBasis", return_value=self.pricing):
            with self.assertRaises(ValueError):
                audit_market.audit(self.snap, self.home, self.files["s"][0])
        self.snap.items[KEY].pop("priorCloseDays")
        self.snap.prior_revision = ""
        self.assertEqual(self.pricing.quotes(self.snap)["quotes"][KEY][1], 10)

    def test_latest_price_is_real_but_ref_is_not_even_when_there_is_a_cash_event(self):
        next_snap = self.append(AFTER, 11)
        self.check_pair(next_snap, [AFTER, 11, None, None])
        save_events(self.home, cash=[("AAPL", AFTER, .5)], end=LATER)
        ledger = self.check_pair(next_snap, [AFTER, 11, None, None])
        self.assertFalse(ledger["events"])
        self.assertTrue(ledger["blocked"])
        audit_market.audit(next_snap, self.home, self.files["s"][0])
        self.check_pair(self.append(LATER, 12), [LATER, 12, 11, 11])

    def test_identity_bound_dates_remain_available_without_an_action_book(self):
        self.snap.items[KEY]["priorCloseDays"] = [DAY]
        with patch("price_basis.version", return_value="source"):
            self.assertEqual(self.pricing.ledger(self.snap, KEY)["priorCloseDays"], [DAY])
            self.assertEqual(self.pricing.quotes(self.snap)["quotes"][KEY][1:4], [None]*3)


class PublicationTests(unittest.TestCase):
    def test_unchanged_price_revision_cannot_hide_evidence_arriving_during_audit(self):
        f = receipts.CTAReview()
        self.addCleanup(f.doCleanups)
        f.setUp()
        root = f.job.path.parent.parent
        home = root / "screening"
        home.mkdir(exist_ok=True)
        save_events(home, end=DAY)
        self.assertEqual(f.plan.save([store.DailyBar(receipts.OLD, DAY, 5, 5, 5, 5, 6, "tencent")]), 1)
        snap = Snapshot(f.job.path, data_dir=root)
        f.client.nyse_when_issued.return_value = b"{}"
        f.run_check()
        current = snap.refreshed()
        self.assertEqual(current.version, snap.version)
        self.assertNotEqual(current.prior_revision, snap.prior_revision)
        with self.assertRaisesRegex(ValueError, "CTA"):
            audit_market.audit(snap, home, snap.files["s"][0])
        result = audit_market.audit(current, home, current.files["s"][0])
        self.assertEqual(result["priorRevision"], current.prior_revision)
        self.assertEqual(result["counts"]["priorCloseOnly"], 1)

    def test_ledger_rebuild_and_incremental_append_match_cold_replay(self):
        f = cloud.IncrementalLedgerTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        item = f.snap.items["s:A"]
        item["priorCloseDays"] = [item["last"]]
        f.compare({"s:A"})
        self.assertEqual(f.cache().before["s:A"][-1]["pair"][1:4], [None]*3)
        damaged = f.cache()
        damaged.before["s:A"][-1].pop("priorCloseDays")
        self.assertIsNone(damaged.reuse("s:A", f.marks[cloud.blocks.bucket("s:A", cloud.blocks.HISTORY_PARTS)], []))
        f.add()
        f.compare(set())
        self.assertEqual(f.cache().before["s:A"][-1]["pair"][1:4], [11, None, None])
        f.add(day="2026-04-06", close=12)
        f.compare(set())
        item["priorCloseDays"].append("2026-04-02")
        f.compare({"s:A"})
        self.assertEqual(f.cache().before["s:A"][-1]["pair"][1:4], [12, None, None])
        item.pop("priorCloseDays")
        f.compare({"s:A"})
        self.assertEqual(f.cache().before["s:A"][-1]["pair"][1:4], [12, 11, 11])
