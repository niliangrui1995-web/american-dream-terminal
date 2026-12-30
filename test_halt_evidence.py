"""Dated RSS observations that arrive before eligibility or before a conflicting trade."""
from dataclasses import replace
from pathlib import Path
import json
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from daily_sources import Feeds
import daily_store as store
from daily_update import DailyUpdater, SessionPlan
from market_sessions import session_close
from market_snapshot import Snapshot
import point_in_time
import screen_data
import security_master as ids
import session_evidence as evidence
from test_session_evidence import NOW, rss
from test_updates import BASE, NEXT, fixture
from test_volume_review import observation


class IssueLabelTests(unittest.TestCase):
    def test_only_explicit_share_designations_can_be_expanded(self):
        for full, label in (
            ("CN Energy Group Inc. - Class A Ordinary Shares", "CN Energy Group A Ord Sh"),
            ("Megan Holdings Limited - Class A Ordinary Shares", "Megan Holdings Ltd Cl A Ord Sh"),
            ("TJGC Group Limited - Class A Ordinary Shares", "TJGC Grp Ltd Ord A"),
            ("Magnitude International Ltd - Ordinary Shares", "Magnitude International Ltd OS"),
            ("CN Healthy Food Tech Group Corp. - Common Stock", "CN Healthy Food Tech Group CS"),
            ("Ostin Technology Group Co., Ltd. - Class A Ordinary Shares", "Ostin Tech Grp Co Ord Cl A Ord"),
            ("Tantech Holdings Ltd. - Class A Common Shares", "Tantech Hldgs Cmn A Shares"),
            ("The9 Limited - American Depository Shares", "The9 Ltd ADS"),
        ):
            with self.subTest(label=label):
                self.assertTrue(evidence.same_issuer(full, label))
                self.assertFalse(evidence.same_issuer("Other "+full, label))
                if "Class A" in full:
                    self.assertFalse(evidence.same_issuer(full.replace("Class A", "Class B"), label))
        for full, label in (
            ("Test Corp. - Class A Ordinary Shares", "Test Corp OS"),
            ("Test Corp. - Class A Ordinary Shares", "Test Corp Cl A Common Stock"),
            ("Test Corp. - Ordinary Shares", "Test Corp ADS"),
            ("Test Corp. - American Depositary Shares", "Test Corp OS"),
            ("Test Corp. - Common Stock", "Test Corp Warrant"),
            ("Test Corp. - Series A Ordinary Shares", "Test Corp A Ord Sh"),
            ("Test Corp. - Class AB Ordinary Shares", "Test Corp A Ord Sh"),
            ("Test Corp.", "Test Corp OS"),
            ("Happy City Holdings Limited - Class A Ordinary shares", "Happy City Holdings Limited"),
        ):
            with self.subTest(full=full, label=label):
                self.assertFalse(evidence.same_issuer(full, label))

    def test_reviewed_cases_require_this_issue_and_the_exact_halt(self):
        for symbol, start, at, category, cik, name, label in (
            ("EFTY", "2025-10-03", "19:50:00", "equity_candidate", 2058349,
             "Etoiles Capital Group Co., Ltd. - Common Stock", "Etoiles Capital Group Cl A OS"),
            ("HCHL", "2026-06-11", "19:50:00", "equity_candidate", 2046656,
             "Happy City Holdings Limited - Class A Ordinary shares", "Happy City Holdings Limited"),
            ("PC", "2025-10-16", "19:50:00", "equity_candidate", 1998056,
             "Premium Catering (Holdings) Limited - Ordinary Shares", "Premium Catering Hold Ltd OS"),
            ("SVA", "2019-02-22", "16:02:01", "equity_candidate", 1084201,
             "Sinovac Biotech, Ltd. - Ordinary Shares (Antigua/Barbudo)", "Sinovac Biotech, Ltd Ord Shrs"),
            ("UCFIW", "2025-10-01", "11:28:10", "warrant", 1901203,
             "CN Healthy Food Tech Group Corp. - Warrant", "CN Healthy Food Tech Warrant"),
        ):
            key = "s:"+symbol
            issue = ids.Security(key, "issue-1", name, category, "Q", cik, "0001-01-01", "test")
            proof = dict(name=label, symbol=symbol, start=start, at=at, code="T12", day=NEXT, sid=issue.sid)
            with self.subTest(symbol=symbol):
                self.assertTrue(evidence._matches(key, issue, proof, NEXT))
                for change in (dict(name=name+" Series B"), dict(sid="other"), dict(exchange_code="N"),
                               dict(status=ids.RETURNED), dict(start=NEXT), dict(category="preferred")):
                    self.assertFalse(evidence._matches(key, replace(issue, **change), proof, NEXT))
                self.assertFalse(evidence._matches(key, replace(issue, cik=cik+1), proof, NEXT))
                for change in (dict(start="2017-01-01"), dict(at="11:05:10"), dict(symbol="OTHER"),
                               dict(code="D"), dict(day=BASE), dict(name=label+" B")):
                    self.assertFalse(evidence._matches(key, issue, dict(proof, **change), NEXT))


class ClosingTimestampTests(unittest.TestCase):
    def test_both_new_and_archived_closes_follow_the_exact_session(self):
        # Dec 24 closes at 13:00 ET, Dec 28 at 16:00 ET.
        for day, time, accepted in ((BASE, "12:59:59", False), (BASE, "13:00:00", True),
                                    (NEXT, "13:00:00", False), (NEXT, "16:00:00", True),
                                    (NEXT, "9:00:00", False), (BASE, "9:00:00", False)):
            with self.subTest(day=day, time=time):
                stamp = day + " " + time
                body = observation(113, **{"30": stamp})
                record = dict(time=stamp, asof=day, price=11., volume=113, source="tencent_us")
                self.assertEqual(bool(screen_data.parse_closing_quotes(body, day, {"AAPL": "s:AAPL"})), accepted)
                self.assertEqual(evidence.valid_print(record, day), accepted)


class DelayedHaltTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        fixture(self.root)
        self.path = self.root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(self.path, write=True))
        self.key, self.other = "s:AAPL", "s:BETA"
        names = {self.key: dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
                 self.other: dict(name="Beta Inc.", category="equity_candidate", exchange_code="Q"),
                 "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}
        with self.db:
            self.db.execute("INSERT INTO listings VALUES(?,?,?,?,?)",
                            (self.other, NEXT, "Beta Inc.", "equity_candidate", "Q"))
        ids.observe(self.path, BASE, names)
        self.book = ids.observe(self.path, NEXT, names)
        self.sid = self.book[self.key].sid
        self.snapshot = Snapshot(self.path, data_dir=self.root)
        self.owner = DailyUpdater(self.snapshot, lambda: None)
        self.feed = Mock(closing_batches=[], blocked=set())
        self.feed.halt_feed.return_value = rss()
        self.prices = self.enterContext(patch.object(evidence.market_cap, "cached_closes", return_value={}))
        self.now = self.enterContext(patch.object(evidence.clock, "time", return_value=NOW.timestamp()))
        self.first = self.plan()
        self.first.record([self.key, self.other], "quote", "absent", 1800)
        self.first.record([self.other], "daily", "absent", 1800)

    def plan(self):
        return SessionPlan(self.owner, self.db, NEXT, session_close(NEXT), NOW, None, checkpoint=True)

    def quote(self, root=None, **changes):
        record = dict(asof=NEXT, time=NEXT+" 16:02:00", price=11., volume=113,
                      source="tencent_us", securityId=self.sid)
        path = (root or self.root / "screening") / "closing_quotes" / (NEXT+".json")
        screen_data.save_json(path, {"AAPL": dict(record, **changes)})
        return path

    def eligible(self):
        plan = self.plan()
        plan.record([self.key], "daily", "absent", 1800)
        evidence.reconcile(plan, self.feed)
        return plan

    def test_only_activate_when_both_receipts_arrive_even_after_restart(self):
        evidence.reconcile(self.first, self.feed)
        self.assertEqual(self.feed.halt_feed.call_count, 1)
        self.assertNotIn(self.key, evidence.confirmed(self.db, NEXT, self.book))
        self.owner = DailyUpdater(self.snapshot, lambda: None)
        self.assertIn(self.key, self.eligible().halted)
        self.assertEqual(self.feed.halt_feed.call_count, 1)
        self.assertEqual(store.read_rows(self.key, path=self.path), [])

    def test_upgrade_preserves_proofs_and_checks_an_unresolved_old_feed_once(self):
        proof = evidence.parse_halts(rss(symbol="BETA", IssueName="Beta Inc."), NEXT,
                                     NOW.timestamp(), deletions=False)[self.other]
        proof["sid"] = self.book[self.other].sid
        old = {"proofs": {self.other: proof}, "current": True, "deletions": True}
        with self.db:
            self.db.execute("INSERT INTO metadata VALUES(?,?)", ("halts:"+NEXT, json.dumps(old)))
        evidence.reconcile(self.first, self.feed)
        self.feed.halt_feed.assert_not_called()
        self.assertIn(self.key, self.eligible().halted)
        self.now.return_value += 62
        self.assertEqual(self.eligible().halted, {self.key, self.other})
        self.feed.halt_feed.assert_called_once_with(NEXT, deletions=False)
        self.assertEqual(evidence._state(self.db, NEXT)["proofs"][self.other], proof)

    def test_fresh_feed_is_checked_at_download_even_in_a_slow_session(self):
        self.first.stamp -= 1800
        evidence.reconcile(self.first, self.feed)
        self.assertIn(self.key, self.eligible().halted)

    def test_delayed_target_must_still_match_its_original_sid(self):
        evidence.reconcile(self.first, self.feed)
        state = evidence._state(self.db, NEXT)
        state["candidates"][self.key]["sid"] = "retired"
        with self.db:
            self.db.execute("UPDATE metadata SET value=? WHERE name=?", (json.dumps(state), "halts:"+NEXT))
        self.assertNotIn(self.key, self.eligible().halted)

    def test_late_trade_vetoes_a_cached_candidate_even_after_the_source_rolls(self):
        evidence.reconcile(self.first, self.feed)
        self.prices.return_value = {self.key: (11., 113)}
        self.assertNotIn(self.key, self.eligible().halted)
        self.prices.return_value = {}
        self.assertNotIn(self.key, self.eligible().halted)

    def test_late_print_between_attempts_cannot_be_forgotten_on_restart(self):
        evidence.reconcile(self.first, self.feed)
        self.first.record([self.other], "daily", "failed", 1800)
        self.feed.closing_batches = [observation(113, **{"1": "Apple Inc."})]
        evidence.reconcile(self.plan(), self.feed)
        self.feed.closing_batches = []
        self.assertNotIn(self.key, self.eligible().halted)

    def test_same_pass_print_still_needs_independent_closes_and_bound_raw_bar(self):
        feed = self.feed = Feeds(Event(), self.root)
        self.addCleanup(feed.close)
        feed.halt_feed = Mock(return_value=rss())
        feed.kline = Mock(return_value=[store.DailyBar(self.key, NEXT, 10, 12, 9, 11, 113, "tencent")])
        feed.closing_batches = [observation(113, **{"1": "苹果公司", "46": "Apple Inc."})]
        self.assertNotIn(self.key, self.eligible().halted)
        feed.kline.assert_not_called()
        self.prices.return_value = {self.key: (11., 113)}
        self.assertEqual(self.eligible().added, 1)
        feed.kline.assert_called_once_with(self.key, NEXT, "Q", raw=True, issue=self.book[self.key])
        self.assertFalse((self.root / "screening" / "closing_quotes").exists())

    def test_new_print_cannot_override_prior_or_in_batch_conflicts(self):
        self.prices.return_value = {self.key: (11., 113)}
        data = observation(113, **{"1": "Apple Inc."})
        different = observation(114, **{"1": "Apple Inc."})
        for batches in ([different, data], [data, different, data], [data+b"\n"+different, data],
                        [observation(114, **{"1": "苹果公司"}), data],
                        [observation(113, **{"1": "Apple Inc.", "30": NEXT+" 9:00:00"})],
                        [observation(113, **{"1": "苹果公司", "46": "Unrelated Corp"})],
                        [observation(113, **{"1": "Unrelated Corp", "46": "Apple Inc."})],
                        [observation(113, **{"1": "Apple Inc.", "2": "AAPL.N"})],
                        [observation(113, **{"1": "Apple Inc.", "30": BASE+" 16:00:00"})]):
            with self.subTest(count=len(batches)):
                self.feed.closing_batches = batches
                self.eligible()
                self.feed.kline.assert_not_called()
        self.feed.closing_batches = [data]
        path = self.quote(volume=114)
        before = path.read_bytes()
        self.eligible()
        self.feed.kline.assert_not_called()
        self.assertEqual(path.read_bytes(), before)

    def test_conflicting_prints_are_not_evidence_of_a_full_day_halt(self):
        self.feed.closing_batches = [observation(113, **{"1": "Apple Inc."}) + b"\n"
                                     + observation(114, **{"1": "Apple Inc."})]
        self.assertNotIn(self.key, self.eligible().halted)
        self.assertFalse(evidence.confirmed(self.db, NEXT, self.book))
        self.feed.kline.assert_not_called()

    def test_unreadable_zero_dispute_keeps_the_symbol_pending(self):
        self.assertIn(self.key, self.eligible().halted)
        review = {"zeroPending": {self.key: None}}
        _, halted = evidence.no_trade(self.db, NEXT, self.book, review)
        self.assertNotIn(self.key, halted)

    def test_prior_dates_and_other_issues_cannot_veto_a_dated_halt(self):
        self.feed.closing_batches = [observation(**{"30": BASE+" 16:00:01"})]
        self.assertIn(self.key, self.eligible().halted)
        for changes in (dict(asof=BASE), dict(time=BASE+" 16:00:01"), dict(time=NEXT+" 9:00:00"),
                        dict(time=NEXT+" 15:59:59"), dict(securityId="other"), dict(volume=0)):
            self.quote(**changes)
            self.assertIn(self.key, evidence.no_trade(self.db, NEXT, self.book)[1])
        self.quote()
        self.assertNotIn(self.key, evidence.no_trade(self.db, NEXT, self.book)[1])
        self.assertEqual(point_in_time.check_membership(
            self.snapshot, NEXT, screen_data.stocks(self.snapshot, self.root), preview=True), 1)

    def test_qualified_print_also_vetoes_an_empty_receipt_in_a_custom_root(self):
        self.first.record([self.key], "quote", "empty", 1800)
        custom = self.root / "elsewhere"
        self.quote(custom)
        self.assertIn(self.key, evidence.no_trade(self.db, NEXT, self.book)[0])
        self.assertNotIn(self.key, evidence.no_trade(self.db, NEXT, self.book, root=custom)[0])
        pool = screen_data.stocks(self.snapshot, custom)
        self.assertEqual(point_in_time.check_membership(self.snapshot, NEXT, pool), 0)
        self.assertEqual(point_in_time.check_membership(
            self.snapshot, NEXT, pool, preview=True, root=custom), 1)
        with self.assertRaisesRegex(ValueError, "暂停发布排名"):
            point_in_time.check_membership(self.snapshot, NEXT, pool, root=custom)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        self.db.backup(db)
        self.assertIn(self.key, evidence.no_trade(db, NEXT, self.book)[0])
        self.assertNotIn(self.key, evidence.no_trade(db, NEXT, self.book, root=custom)[0])
