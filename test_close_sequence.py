"""Synthetic Tencent receipts on the live primary closing-quote route."""
from threading import Event
import unittest
from unittest.mock import Mock

import daily_store as store
from daily_sources import Feeds
import screen_data
import test_daily_recovery as recovery
from test_tencent_daily import packet
from test_updates import NEXT


def quote(*, at="16:00:02", price=11, volume=12345, partial=False, other=False):
    code, name = ("ABR-D.N", "Example D") if other else ("AAPL.OQ", "Apple Inc.")
    fields = packet(code, name)["qt"]["us" + code]
    fields[0], fields[30] = 'v_us' + code.rpartition(".")[0] + '="200', NEXT + " " + at
    fields[3], fields[6], fields[36] = str(price), str(volume), str(volume)
    if partial:
        fields[5] = fields[33] = fields[34] = "0"
    return ("~".join(fields) + '";').encode()


class PrimarySequence(unittest.TestCase):
    def setUp(self):
        self.f = f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.sid = f.job.identities[f.key].sid

    def receive(self, *lines):
        f = self.f
        plan = f.plan(checkpoint=True)
        feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(feed.close)
        feed.get = Mock(return_value=(b"\n".join(lines), {}))
        plan.stocks(feed, NEXT)
        names = {"AAPL": dict(id=f.key, name="Apple Inc.", category="equity_candidate",
                              exchange_code="Q", securityId=self.sid)}
        archive = screen_data.sync_closing_quotes(
            f.root / "screening", NEXT, names, None, str, feed.closing_batches)
        return plan, feed, archive.get("AAPL")

    def test_older_or_equal_conflict_cannot_replace_its_own_proof_on_retry(self):
        f = self.f
        f.write_close(time=NEXT + " 16:00:02", volume=12346)
        for line in (quote(at="16:00:01"), quote(at="16:00:01", volume=12346),
                     quote(), quote(), quote(volume=12346, price=11.001)):
            with self.subTest(line=line):
                plan, feed, record = self.receive(line)
                self.assertIn(f.key, plan.missing)
                self.assertEqual(plan.checked[f.key, "quote"][0], "mismatch")
                self.assertIn(f.key, feed.rejected_quotes)
                self.assertEqual((record["price"], record["volume"]), (11, 12346))
        plan, _, record = self.receive(quote(at="16:00:03"))
        self.assertNotIn(f.key, plan.missing)
        self.assertEqual(record["volume"], 12345)
        self.assertEqual(store.read_rows(f.key, path=f.path)[-1][-2:], (12345, "tencent_close"))

    def test_mixed_full_and_partial_conflicts_are_local_and_order_independent(self):
        f = self.f
        for partial in (quote(partial=True, volume=12344), quote(partial=True, price=11.001),
                        quote(partial=True, volume=0), quote(at="16:00:03", volume=12346)):
            for lines in ((partial, quote()), (quote(), partial)):
                with self.subTest(lines=lines):
                    plan, feed, record = self.receive(*lines, quote(other=True))
                    self.assertIn(f.key, plan.missing)
                    self.assertNotIn(f.pref, plan.missing)
                    self.assertEqual(feed.rejected_quotes, {f.key})
                    self.assertIsNone(record)
        self.assertFalse(store.read_rows(f.key, path=f.path))
        self.assertEqual(len(store.read_rows(f.pref, path=f.path)), 1)

    def test_empty_without_a_last_trade_still_requires_consistent_quantity(self):
        f = self.f
        plan, _, _ = self.receive(quote(partial=True, volume=0, price=""))
        self.assertEqual(plan.checked[f.key, "quote"][0], "empty")
        self.assertIn(f.key, plan.missing)

    def test_matching_partial_can_gain_ohlc_despite_one_share_nasdaq_difference(self):
        f = self.f
        f.write_close(time=NEXT + " 16:00:02")
        f.write_nasdaq(12346)
        plan, _, _ = self.receive(quote(partial=True), quote())
        self.assertNotIn(f.key, plan.missing)
        self.assertEqual(store.read_rows(f.key, path=f.path)[0][-2:], (12345, "tencent_close"))

    def test_retired_issuer_cannot_block_a_new_listing(self):
        f = self.f
        f.write_close(time=NEXT + " 16:00:04", volume=12346, securityId="retired")
        plan, _, record = self.receive(quote())
        self.assertNotIn(f.key, plan.missing)
        self.assertEqual(record["securityId"], self.sid)
