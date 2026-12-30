"""Positive trading evidence without a source bar must not shift a price reference."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import audit_market
from corporate_actions import Actions
import daily_store as store
from market_snapshot import Snapshot
from price_basis import QuoteBasis, checked_rows, held_days, last_pair
import test_cloud_ledger as cloud
from test_screen_data import save_events
from test_updates import BASE, NEXT, fixture, make_bar

DAY, AFTER, LATER = "2026-12-29", "2026-12-30", "2026-12-31"
KEY = "s:AAPL"
GAP = "比较区间含缺失日线，涨跌待核"


class MissingTradeTests(unittest.TestCase):
    def setUp(self):
        self.book = Actions(Path(self.enterContext(TemporaryDirectory())))
        self.book.through = LATER
        self.rows = [[d, c, c, c, c, 100] for d, c in
                     [(BASE, 10), (NEXT, 10), (AFTER, 11), (LATER, 12)]]

    def test_disjoint_reasons_and_only_the_affected_interval_is_blocked(self):
        self.assertEqual(held_days({}), ())
        item = dict(priorCloseDays=[NEXT, LATER], missingTradeDays=[DAY])
        args = dict(prior_days=held_days(item), missing_days=[DAY])
        self.assertEqual(args["prior_days"], (NEXT, DAY, LATER))
        self.assertEqual(last_pair(self.rows[:3])[:4], [AFTER, 11, 10, 10])
        self.assertEqual(last_pair(self.rows[:3], **args), [AFTER, 11, None, None, GAP])
        self.assertIn("CTA", last_pair(self.rows, **args)[4])
        self.assertEqual(last_pair(self.rows, **args)[:4], [LATER, None, None, None])
        self.assertEqual(last_pair(self.rows[:2], missing_days=[DAY]), [NEXT, 10, 10, 10, ""])
        self.assertEqual(last_pair(self.rows, missing_days=[DAY]), [LATER, 12, 11, 11, ""])
        self.rows[1][5] = 0
        self.assertEqual(last_pair(self.rows[:3], missing_days=[DAY]), [AFTER, 11, None, None, GAP])
        self.assertEqual(last_pair(self.rows[1:2], missing_days=[DAY])[:4], [None]*4)

    def test_missing_only_argument_blocks_cash_and_reaches_past_placeholders(self):
        self.book.cash["QA"].update({AFTER: .5, LATER: .1})
        for volume in (100, 0):
            self.rows[1][5] = volume
            self.assertEqual(len(checked_rows(self.book, "QA", self.rows, BASE).events), 2)
            plan = checked_rows(self.book, "QA", self.rows, BASE, missing_days=[DAY])
            self.assertEqual([(r[3], r[4]) for r in plan.events], [("cash", LATER)])
            self.assertEqual(plan.issues, [[AFTER, "复权依赖缺失日线，价格待核"]])
            self.assertEqual(plan.held_steps, (AFTER,))
            self.assertNotIn("held_steps", plan.response())
            self.assertAlmostEqual(last_pair(self.rows, plan, missing_days=[DAY])[3], 10.9)

    def test_missing_split_day_or_preceding_close_cannot_change_earlier_cash_units(self):
        self.book.cash["QA"].update({NEXT: .5, AFTER: .2, LATER: .1})
        self.rows[2][1:5] = [5]*4
        for split in (DAY, AFTER):
            self.book.splits["QA"] = {split: .5}
            plan = checked_rows(self.book, "QA", self.rows, BASE, prior_days=[DAY], missing_days=[DAY])
            self.assertEqual([(r[3], r[4]) for r in plan.events], [("cash", LATER)])
            self.assertIn([split, "复权依赖缺失日线，价格待核"], plan.issues)
            self.assertEqual(sorted(plan.held_steps), sorted({split, AFTER}))
            self.assertFalse(any("CTA" in reason for _, reason in plan.issues))


class MissingQuoteTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = fixture(self.root)["s"][0]
        self.home = self.root / "screening"
        self.home.mkdir()
        save_events(self.home, end=LATER)
        self.path = self.root / "updates/daily.sqlite3"
        self.pricing = QuoteBasis(self.home)
        with store.connect(self.path, write=True) as db:
            for day, close in ((NEXT, 10), (AFTER, 11)):
                store.append(db, day, [make_bar(KEY, day, close)], {KEY})
        self.snap = Snapshot(self.path, data_dir=self.root)

    def test_same_bars_new_evidence_then_backfill_restores_true_cash_reference(self):
        snap = self.snap
        raw = snap.bars(KEY)
        self.assertEqual(self.pricing.quotes(snap)["quotes"][KEY], [AFTER, 11, 10, 10, ""])
        snap.items[KEY]["missingTradeDays"] = [DAY]
        snap.prior_revision = "missing"
        result = self.pricing.quotes(snap)
        self.assertEqual(result["priorRevision"], "missing")
        self.assertEqual(result["quotes"][KEY], [AFTER, 11, None, None, GAP])
        self.assertEqual(self.pricing.ledger(snap, KEY)["pair"], result["quotes"][KEY])
        save_events(self.home, cash=[("AAPL", AFTER, .5)], end=LATER)
        ledger = self.pricing.ledger(snap, KEY)
        self.assertEqual(ledger["missingTradeDays"], [DAY])
        self.assertNotIn("priorCloseDays", ledger)
        self.assertEqual(ledger["pair"], result["quotes"][KEY])
        self.assertFalse(ledger["events"])
        self.assertEqual(ledger["blocked"], [[AFTER, "复权依赖缺失日线，价格待核"]])
        self.assertEqual(snap.bars(KEY), raw)
        report = audit_market.audit(snap, self.home, self.source)
        self.assertIn("AAPL", report["blockedSymbols"])
        bad = self.pricing.quotes(snap)
        bad["quotes"][KEY][2] = 10
        with patch.object(audit_market, "QuoteBasis", return_value=self.pricing):
            with self.assertRaisesRegex(ValueError, "缺失日线"):
                audit_market.audit(snap, self.home, self.source)
        with store.connect(self.path, write=True) as db:
            store.append(db, DAY, [make_bar(KEY, DAY, 10.5)], {KEY})
        fresh = Snapshot(self.path, data_dir=self.root)
        pair = self.pricing.quotes(fresh)["quotes"][KEY]
        self.assertEqual(pair, [AFTER, 11, 10.5, 10, ""])
        self.assertEqual(self.pricing.ledger(fresh, KEY)["pair"], pair)
        self.assertNotIn("AAPL", audit_market.audit(fresh, self.home, self.source)["blockedSymbols"])

    def test_no_book_keeps_both_dates_and_never_substitutes_a_stale_reference(self):
        self.snap.items[KEY].update(priorCloseDays=[BASE], missingTradeDays=[DAY])
        with patch("price_basis.version", return_value="source"):
            ledger = self.pricing.ledger(self.snap, KEY)
            self.assertEqual(ledger["priorCloseDays"], [BASE])
            self.assertEqual(ledger["missingTradeDays"], [DAY])
            self.assertEqual(self.pricing.quotes(self.snap)["quotes"][KEY], [AFTER, 11, None, None, GAP])

    def test_audit_rejects_changed_evidence_and_inconsistent_gap_metadata(self):
        with patch.object(self.snap, "_missing_trade_dates", return_value={KEY: [DAY]}):
            with self.assertRaisesRegex(ValueError, "缺失日线证据已变化"):
                audit_market.audit(self.snap, self.home, self.source)
        item = self.snap.items[KEY]
        item["priorCloseDays"] = [DAY]
        for day in (BASE, NEXT, DAY, AFTER, LATER):
            item["missingTradeDays"] = [day]
            with self.subTest(day=day), self.assertRaisesRegex(ValueError, "缺失日线标记"):
                audit_market.audit(self.snap, self.home, self.source)


class MissingLedgerTests(unittest.TestCase):
    def test_retype_append_recovery_and_backfill_match_full_replay(self):
        f = cloud.IncrementalLedgerTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        key, gap = "s:A", "2026-04-01"
        item = f.snap.items[key]
        item["priorCloseDays"] = [gap]
        f.compare({key})
        cta = f.cache().before[key][0]
        item["missingTradeDays"] = item.pop("priorCloseDays")
        f.compare({key})
        damaged = f.cache()
        self.assertNotEqual(cta, damaged.before[key][0])
        damaged.before[key][-1].pop("missingTradeDays")
        mark = f.marks[cloud.blocks.bucket(key, cloud.blocks.HISTORY_PARTS)]
        self.assertIsNone(damaged.reuse(key, mark, []))
        f.add(day="2026-04-02", close=11)
        f.compare(set())
        self.assertEqual(f.cache().before[key][-1]["pair"], ["2026-04-02", 11, None, None, GAP])
        f.add(day="2026-04-06", close=12)
        f.compare(set())
        self.assertEqual(f.cache().before[key][-1]["pair"], ["2026-04-06", 12, 11, 11, ""])
        item.pop("missingTradeDays")
        f.add(day=gap, close=10.5)
        f.compare({key})
        self.assertNotIn("missingTradeDays", f.cache().before[key][-1])
