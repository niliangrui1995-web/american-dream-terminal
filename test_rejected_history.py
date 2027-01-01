"""A rejected Tencent line can never authorize an independent history fill."""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import json
import sqlite3
from threading import Event
import unittest
from unittest.mock import Mock

import close_review
from daily_sources import Feeds
import daily_store as store
import security_master as ids
import session_evidence
import test_daily_recovery as recovery
from test_close_sequence import quote
from test_updates import BASE, NEXT, make_bar


class RejectedHistory(unittest.TestCase):
    def setUp(self):
        self.f = f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.key = f.key
        self.sid = f.job.identities[f.key].sid
        self.feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(self.feed.close)
        self.feed.get = Mock(side_effect=AssertionError("unexpected network"))
        self.bar = replace(make_bar(f.key, NEXT), source="market_history")
        self.feed.history = Mock(return_value=[self.bar])
        self.captured = int(f.close.timestamp()) + 5400
        self.reject()

    def reject(self, result="close_conflict"):
        p = self.f.plan()
        p.record([self.key], "quote", "mismatch", 3600)
        p.record([self.key], "daily", result, 86400)

    def verify(self, volume=12345):
        f = self.f
        f.write_nasdaq(volume)
        f.job.review_day(f.db, NEXT, 3, {}, f.stamp, True, f.plan(), f.feed)

    def slot(self):
        f = self.f
        return f.job.next_fallback(f.db, f.stamp, f.schedule)

    def fill(self):
        f = self.f
        f.job.fill_one(f.db, self.feed, f.schedule, f.now)
        return store.read_rows(self.key, path=f.path)

    def test_exact_independent_day_and_no_repeat(self):
        self.assertIsNone(self.slot())
        self.verify()
        self.assertEqual(self.slot(), (NEXT, self.key))
        self.assertEqual(self.fill(), [(NEXT, 10, 12, 9, 11, 12345, "market_history")])
        self.assertFalse(self.f.db.execute("SELECT 1 FROM checked WHERE ticker=?", (self.key,)).fetchone())
        self.assertIsNone(self.slot())
        self.feed.history.assert_called_once_with(self.key, NEXT)

    def test_foreign_market_quote_does_not_veto_independent_fill(self):
        f = self.f
        self.reject("absent")
        p = f.plan(checkpoint=True)
        p.missing.intersection_update({self.key})
        self.feed.get = Mock(return_value=(quote(volume=5).replace(b"AAPL.OQ", b"AAPL.N"), {}))
        p.stocks(self.feed, NEXT)
        self.assertIn(self.key, self.feed.rejected_quotes)
        self.verify()
        self.assertTrue(self.fill())

    def test_same_price_different_volume_cannot_pass(self):
        self.verify()
        self.feed.history.return_value = [replace(self.bar, volume=12346)]
        self.assertFalse(self.fill())
        self.feed.history.assert_called_once()
        self.assertIsNone(self.slot())

    def test_same_volume_even_a_fractional_price_disagreement_cannot_pass(self):
        self.verify()
        self.feed.history.return_value = [replace(self.bar, close=11.001)]
        self.assertFalse(self.fill())
        self.feed.history.assert_called_once()

    def test_new_objection_during_request_does_not_erase_the_gap(self):
        self.verify()
        def contradict(*_):
            self.f.write_close(volume=12346)
            return [self.bar]
        self.feed.history.side_effect = contradict
        self.assertFalse(self.fill())
        self.feed.history.assert_called_once()

    def test_mixed_foreign_and_real_mismatch_is_not_independent(self):
        self.verify()
        self.feed.rejected_quotes.add(self.key)
        self.feed.closing_batches = [b""]
        self.feed.refused_lines[self.key] = [quote().replace(b"AAPL.OQ", b"AAPL.N"), quote(volume=12346)]
        self.assertFalse(self.fill())
        self.feed.history.assert_called_once()

    def test_new_market_file_evidence_during_request_is_not_overwritten(self):
        f = self.f
        self.verify()
        def contradict(*_):
            f.feed.market_ready = True
            f.feed.price = 12
            f.feed.stocks(NEXT, f.job.universe["s"])
            return [self.bar]
        self.feed.history.side_effect = contradict
        self.assertFalse(self.fill())
        self.feed.history.assert_called_once()

    def test_verified_receipt_survives_source_rotation_until_an_exact_match(self):
        f = self.f
        self.reject("absent")
        self.verify()
        f.write_nasdaq(13000, day="2026-12-29")
        f.now += timedelta(hours=17)
        f.stamp = int(f.now.timestamp())
        self.assertEqual(self.slot(), (NEXT, self.key))
        self.assertTrue(self.fill())

    def test_verified_and_unrelated_absences_are_independent(self):
        f = self.f
        f.write_nasdaq(12345)
        session_evidence.reconcile(f.plan(), self.feed)
        self.assertNotIn((self.key, "history_close"), f.plan().checked)
        for source in ("quote", "daily"):
            f.plan().record([f.pref], source, "absent", 3600)
        session_evidence.reconcile(f.plan(), self.feed)
        self.assertNotIn((self.key, "history_close"), f.plan().checked)
        self.verify()
        self.assertEqual(self.slot(), (NEXT, self.key))
        self.assertTrue(self.fill())
        self.assertIn(f.pref, f.job.gaps(f.db, NEXT))

    def test_stale_or_incomplete_receipt_and_preexisting_objection_do_not_queue(self):
        f = self.f
        f.job.remember_history_closes(f.db, NEXT, {self.key: (11, 12345)}, self.captured)
        self.assertIsNone(self.slot())
        self.verify()
        self.assertEqual(self.slot(), (NEXT, self.key))
        for proof in (["retired", self.captured, [11, 12345]], [self.sid, self.captured - 86400, [11, 12345]],
                      [self.sid, self.captured, []], [self.sid, self.captured, [11, 1.5]], None):
            with self.subTest(proof=proof), f.db:
                f.db.execute("UPDATE checked SET result=? WHERE source='history_close'", (json.dumps(proof),))
                self.assertIsNone(self.slot())

    def test_new_authority_never_overrules_hard_objections(self):
        f = self.f
        self.verify()
        self.assertEqual(self.slot(), (NEXT, self.key))
        for review in ({"conflicts": {self.key: "price"}}, {"zeroPending": {self.key: {"securityId": self.sid}}},
                       {"cta": {"day": NEXT, "previous": {self.key: {"securityId": self.sid, "previous": BASE}}}}):
            close_review.save(f.db, NEXT, review)
            self.assertIsNone(self.slot())
        close_review.save(f.db, NEXT, {})
        p = f.plan()
        p.record([self.key], "daily", "mismatch", 0)
        self.assertIsNone(self.slot())
        self.reject()
        p.record([self.key], "quote_positive", self.sid, 0)
        self.assertIsNone(self.slot())
        self.feed.history.assert_not_called()

    def test_wrong_venue_observation_blocks_before_a_request(self):
        self.verify()
        with closing(sqlite3.connect(ids.path_for(self.f.path))) as db, db:
            db.execute("UPDATE observations SET observed_exchange='N' WHERE day=? AND ticker=?", (NEXT, self.key))
        self.assertIsNone(self.slot())
        self.assertFalse(self.fill())
        self.feed.history.assert_not_called()

    def test_non_share_volume_and_equal_time_disagreement_never_queue(self):
        self.verify("$12345")
        self.assertIsNone(self.slot())
        self.assertNotIn((self.key, "history_close"), self.f.plan().checked)
        self.verify()
        self.assertEqual(self.slot(), (NEXT, self.key))
        self.verify(12346)
        self.assertIsNone(self.slot())

    def test_rejected_non_share_field_cannot_veto_a_market_file(self):
        f = self.f
        self.verify("$15000")
        f.feed.market_ready = True
        f.feed.gap = self.key
        f.plan(checkpoint=True).stocks(f.feed, NEXT, audit=True)
        self.assertEqual(store.read_rows(self.key, path=f.path), [(NEXT, 10, 15, 9, 11, 12345, "marketparquet")])

    def test_restored_older_batch_cannot_revoke_a_newer_confirmation(self):
        f = self.f
        self.verify()
        f.write_nasdaq(12346, hour=21)
        f.job.review_day(f.db, NEXT, 3, {}, f.stamp, True, f.plan(), f.feed)
        self.assertEqual(self.slot(), (NEXT, self.key))
        self.assertTrue(self.fill())

    def test_receipt_invalidated_during_request_is_not_reused(self):
        f = self.f
        self.verify()
        def drop(*_):
            with f.db:
                f.db.execute("DELETE FROM checked WHERE source='history_exact'")
            return [self.bar]
        self.feed.history.side_effect = drop
        self.assertFalse(self.fill())
        self.feed.history.assert_called_once()
