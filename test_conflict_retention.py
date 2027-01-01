"""Keep a same-listing objection until a genuine correction arrives."""
from dataclasses import replace
from datetime import timedelta
import json
from threading import Event
import unittest
from unittest.mock import Mock

import daily_store as store
from daily_sources import Feeds
import market_recovery
from test_close_sequence import quote
import test_daily_recovery as recovery
from test_updates import NEXT, make_bar


class ConflictRetention(unittest.TestCase):
    def setUp(self):
        self.f = f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.key = f.key
        self.sid = f.job.identities[f.key].sid
        self.bar = replace(make_bar(self.key, NEXT), source="marketparquet")

    def receive(self, *lines, finalizing=False):
        f = self.f
        feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(feed.close)
        feed.get = Mock(return_value=(b"\n".join(lines), {}))
        plan = f.plan(checkpoint=True, finalizing=finalizing)
        plan.missing.intersection_update({self.key})
        plan.stocks(feed, NEXT)
        return f.plan().checked

    def market(self, *rows, cached=False):
        return market_recovery.save_primary(self.f.plan(), rows or [self.bar], NEXT, cached=cached)

    def reason(self):
        return json.loads(self.f.plan().checked[self.key, "quote_rejection"][0])

    def test_invalid_or_partial_quote_cannot_retire_a_real_zero_conflict(self):
        f = self.f
        f.write_close()
        self.receive(quote(volume=0, partial=True))
        for line in (quote().replace(b"~USD~", b"~CAD~"), quote(at="15:59:59"),
                     quote().replace(NEXT.encode(), b"bad-day"), quote(partial=True)):
            with self.subTest(line=line):
                receipts = self.receive(line)
                self.assertEqual(receipts[self.key, "quote"][0], "mismatch")
                self.assertIn("zero_conflict", self.reason()[1])
        self.receive(quote().replace(b"AAPL.OQ", b"AAPL.N"))
        self.assertEqual(self.reason(), [self.sid, ["market", "zero_conflict"]])
        f.write_nasdaq(12345)
        f.job.review_day(f.db, NEXT, 3, {}, f.stamp, True, f.plan(), f.feed)
        self.assertIsNone(f.job.next_fallback(f.db, f.stamp, f.schedule))
        self.assertFalse(self.market())
        self.assertFalse(self.market(cached=True))
        self.receive(quote(at="16:20:01"))
        self.assertEqual(store.read_rows(self.key, path=f.path)[0][-2:], (12345, "tencent_close"))
        self.assertNotIn((self.key, "quote_rejection"), f.plan().checked)

    def test_market_file_cannot_erase_disagreement_or_block_its_neighbour(self):
        f = self.f
        self.receive(quote(), quote(volume=12346))
        self.assertEqual(self.reason(), [self.sid, ["price_or_size"]])
        peer = replace(self.bar, ticker=f.pref)
        self.assertEqual(self.market(self.bar, peer), 1)
        self.assertFalse(self.market(cached=True))
        self.assertIn(self.key, f.job.gaps(f.db, NEXT))
        self.assertNotIn(f.pref, f.job.gaps(f.db, NEXT))
        self.assertIn("price_or_size", self.reason()[1])
        self.receive(quote(at="16:30:00"))
        self.assertNotIn(self.key, f.job.gaps(f.db, NEXT))

    def test_an_old_disagreement_cannot_be_rebound_as_a_zero_on_retry(self):
        self.f.now = self.f.close + timedelta(hours=16)
        p = self.f.plan()
        p.record([self.key], "quote", "mismatch", 0, refusals={self.key: {"price_or_size"}})
        receipts = self.receive(quote(partial=True, volume=0), finalizing=True)
        self.assertEqual(receipts[self.key, "quote"], ("mismatch", p.stamp + 1800))
        self.assertNotIn((self.key, "quote_sid"), receipts)
        self.assertEqual(self.reason(), [self.sid, ["price_or_size"]])
        self.receive(quote(at="16:30:00"))
        self.assertNotIn(self.key, self.f.job.gaps(self.f.db, NEXT))

    def test_day_disagreement_survives_a_restart_before_the_close_is_archived(self):
        f = self.f
        feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(feed.close)
        feed.get = Mock(return_value=(quote(partial=True), {}))
        feed.kline = Mock(return_value=[replace(self.bar, source="tencent", volume=12346)])
        plan = f.plan(checkpoint=True)
        plan.missing.intersection_update({self.key})
        plan.stocks(feed, NEXT)
        plan.stock_history(feed, NEXT)
        self.assertEqual(plan.checked[self.key, "quote_positive"][0], self.sid)
        self.assertEqual(plan.checked[self.key, "daily"][0], "mismatch")
        for cached in (False, True):
            self.assertFalse(self.market(replace(self.bar, volume=12347), cached=cached))
        f.write_close()
        feed.kline.return_value = [replace(self.bar, source="tencent")]
        plan = f.plan(checkpoint=True)
        plan.missing.intersection_update({self.key})
        plan.stock_history(feed, NEXT)
        self.assertEqual(store.read_rows(self.key, path=f.path)[0][-2:], (12345, "tencent"))
        self.assertNotIn((self.key, "quote_positive"), f.plan().checked)

    def test_archived_price_and_quantity_check_is_identical_on_download_and_replay(self):
        f = self.f
        for changes in (dict(price=10.9), dict(volume=12346)):
            f.write_close(**changes)
            for cached in (False, True):
                with self.subTest(changes=changes, cached=cached):
                    self.assertFalse(self.market(cached=cached))
                    self.assertIn(self.key, f.job.gaps(f.db, NEXT))
        f.write_close(time=NEXT + " 16:31:00")
        self.assertEqual(self.market(cached=True), 1)
        self.assertFalse(self.market())

    def test_fresh_nasdaq_objection_precedes_the_first_market_file(self):
        f = self.f
        f.write_nasdaq(26000)
        peer = replace(self.bar, ticker=f.pref)
        self.assertEqual(self.market(self.bar, peer), 1)
        self.assertNotIn(f.pref, f.job.gaps(f.db, NEXT))
        self.assertIn((self.key, "history_close"), f.plan().checked)
        self.assertFalse(self.market(cached=True))
        f.write_nasdaq(12345, hour=23)
        self.assertEqual(self.market(cached=True), 1)
        self.assertNotIn((self.key, "history_close"), f.plan().checked)

    def test_currency_field_cannot_veto_a_market_replay_as_a_share_count(self):
        f = self.f
        p = f.plan()
        p.record([self.key], "quote", "mismatch", 86400)
        p.record([self.key], "daily", "close_conflict", 86400)
        f.write_nasdaq("$15000")
        self.assertEqual(self.market(cached=True), 1)
        self.assertNotIn((self.key, "history_close"), f.plan().checked)

    def test_other_issuer_cannot_veto_a_current_market_row(self):
        p = self.f.plan()
        p.record([self.key], "quote", "mismatch", 3600)
        p.record([self.key], "quote_rejection", json.dumps(["retired", ["price_or_size"]]), 0)
        p.record([self.key], "quote_positive", "retired", 0)
        p.record([self.key], "daily", "mismatch", 0)
        self.f.write_close(securityId="retired", volume=20000)
        self.assertEqual(self.market(), 1)

    def test_partial_quantity_alone_does_not_veto_a_market_print(self):
        self.receive(quote(partial=True))
        self.f.plan().record([self.key], "daily", "absent", 86400)
        self.assertEqual(self.market(), 1)

    def test_legacy_rejection_without_a_verified_conflict_is_not_a_veto(self):
        f = self.f
        p = f.plan()
        p.record([self.key, f.pref], "quote", "mismatch", 86400)
        p.record([self.key], "daily", "close_conflict", 86400)
        p.record([f.pref], "daily", "absent", 86400)
        self.assertEqual(self.market(), 1)
        self.assertEqual(self.market(replace(self.bar, ticker=f.pref), cached=True), 1)
