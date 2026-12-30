"""Recovery, point-in-time reads and source separation without using a live feed."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import close_review
import cloud_blocks
import daily_store as store
from daily_sources import Unavailable
from daily_update import DailyUpdater, SessionPlan
import market_cap
from market_sessions import session_close
from market_snapshot import Snapshot
import price_basis
from read_daily import bars
from screen_inputs import check_cutoff, market_rows
import security_master as ids
from test_screen_data import feed_line
from test_updates import BASE, NEXT, fixture, utc
import volume_review


def observation(volume=12345, **fields):
    data = {0: 'v_usAAPL="200', 2: "AAPL.OQ", 3: "11", 5: "10", 6: str(volume),
            30: NEXT + " 16:00:01", 33: "12", 34: "9", 36: str(volume)}
    return feed_line(**{**{str(k): v for k, v in data.items()}, **fields})


class VolumeReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.price = fixture(self.root)["s"][0]
        self.path = self.root / "updates/daily.sqlite3"
        self.key = "s:AAPL"
        self.db = self.enterContext(store.connect(self.path, write=True))
        directory = {self.key: dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
                     "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}
        ids.observe(self.path, BASE, directory)
        self.book = ids.observe(self.path, NEXT, directory)
        self.early = store.DailyBar(self.key, NEXT, 10, 12, 9, 11, 10000, "tencent_close")
        self.ref = replace(self.early, volume=12345, source="marketparquet")
        self.assertEqual(store.append(self.db, NEXT, [self.early], {self.key}), 1)
        self.snap = Snapshot(self.path, data_dir=self.root)
        self.owner = DailyUpdater(self.snap, lambda: None)
        self.feed = Mock(cache=self.root, blocked=set())
        self.feed.get.return_value = (observation(), {})
        self.quote = dict(asof=NEXT, time=NEXT + " 16:00:01", source="tencent_us",
                          price=11, volume=10000, securityId=self.book[self.key].sid)

    def confirm(self, *refs):
        return volume_review.reconcile(self.owner, self.db, NEXT, refs or [self.ref], self.feed, 100)

    def test_projection_keeps_early_evidence_and_agrees_in_all_consumers(self):
        prior = cloud_blocks.history_keys(self.snap)
        self.assertEqual(self.confirm(), 1)
        self.assertEqual(self.confirm(), 0)
        self.assertEqual(self.feed.get.call_count, 1)
        self.assertEqual(self.feed.get.call_args.args[1], "https://qt.gtimg.cn/q=usAAPL")
        self.assertEqual(self.db.execute("SELECT volume FROM bars").fetchone()[0], 10000)
        self.assertEqual(store.volume_version(self.db), 1)
        updated = self.snap.refreshed()
        self.assertIs(updated.refreshed(), updated)
        self.assertEqual(updated.version, self.snap.version)
        self.assertEqual(cloud_blocks.history_keys(updated), prior)
        with self.assertRaisesRegex(ValueError, "成交量"):
            check_cutoff(self.snap)
        check_cutoff(updated)
        for s, vol in ((self.snap, 10000), (updated, 12345)):
            self.assertEqual(json.loads(s.bars(self.key)[0])["rows"][-1][5], vol)
            self.assertEqual(market_cap.daily_observations(s, NEXT)[self.key][:2], (11, vol))
            self.assertEqual(price_basis.histories(s, [self.key])[self.key][-1][-1], vol)
            self.assertEqual(market_rows(s, {"AAPL":s.items[self.key]}, self.price)["v"].tolist(), [42, vol])
            data = {k: a+b for k,a,b in cloud_blocks.histories(s)}
            self.assertEqual([r[5] for r in data[self.key]], [42, vol])
            self.assertEqual(volume_review.confirmed_quotes(s, NEXT, {"AAPL":self.quote})["AAPL"]["volume"], vol)
        self.assertEqual(self.quote["volume"], 10000)
        self.assertEqual(bars("AAPL", dbfile=self.path, data_dir=self.root)[1][-1][6], 12345)
        self.assertEqual(close_review.local_day(self.owner, self.db, NEXT)[self.key][4], 12345)
        self.assertFalse(close_review.compare(self.owner, self.db, NEXT, [self.ref])["conflicts"])

    def test_reject_distinct_security_or_mismatched_early_quote(self):
        self.assertEqual(self.confirm(), 1)
        updated = self.snap.refreshed()
        for fields in (dict(time=NEXT+" 16:00:03"), dict(securityId="new_issue"), dict(volume=9999),
                       dict(asof=BASE), dict(source="other"), dict(price=10)):
            quotes = {"AAPL":dict(self.quote, **fields)}
            self.assertEqual(volume_review.confirmed_quotes(updated, NEXT, quotes), quotes)
        other = {self.key: replace(self.book[self.key], sid="different")}
        self.assertEqual(store.read_rows(self.key, path=self.path, book=other)[0][5], 10000)
        self.db.execute("UPDATE bars SET volume=10001")
        self.db.commit()
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][5], 10001)

    def test_skip_ineligible_and_already_matching_without_network(self):
        for ref in (replace(self.ref, volume=10000), replace(self.ref, volume=9000),
                    replace(self.ref, close=10.95), replace(self.ref, high=12.02),
                    replace(self.ref, volume=12345.5), replace(self.ref, source="tencent"),
                    replace(self.ref, ticker="s:ABR$D")):
            self.assertEqual(self.confirm(ref), 0)
        with self.assertRaisesRegex(ValueError, "错日"):
            self.confirm(replace(self.ref, day=BASE))
        with self.assertRaisesRegex(ValueError, "重复"):
            self.confirm(self.ref, self.ref)
        self.owner.identities[self.key] = replace(self.book[self.key], status="pending")
        self.assertEqual(self.confirm(), 0)
        self.feed.get.assert_not_called()

    def test_no_update_unless_rechecked_prices_day_and_exact_volume_agree(self):
        for raw in (observation(12344), observation(10000), observation()+b"\n"+observation(),
                    observation(**{"2":"AAPL.N"}), observation(**{"30":BASE+" 16:00:01"}),
                    observation(**{"30":NEXT+" 15:59:59"}), observation(**{"3":"11.01"}),
                    observation(**{"5":"10.02"}), observation(**{"36":"12346"}), b""):
            self.feed.get.return_value = (raw, {})
            self.assertEqual(self.confirm(), 0)
        self.feed.get.side_effect = Unavailable("timeout")
        self.assertEqual(self.confirm(), 0)
        self.assertEqual(store.volume_version(self.db), 0)
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][5], 10000)

    def test_identity_change_during_request_cancels_batch(self):
        with patch.object(ids, "stamp", side_effect=["before","after"]):
            with self.assertRaisesRegex(ValueError, "身份"):
                self.confirm()
        self.assertEqual(store.volume_version(self.db), 0)

    def test_recheck_cannot_bind_another_issuer_share_class_or_instrument_type(self):
        for fields in ({"1": "Other Corp."}, {"1": "Apple Inc. Class B"}, {"56": "ETF"}):
            with self.subTest(fields=fields):
                self.feed.get.return_value = (observation(**fields), {})
                self.assertEqual(self.confirm(), 0)
                self.assertEqual(store.volume_version(self.db), 0)
        self.feed.get.return_value = (observation(**{"1": "Apple Inc."}), {})
        self.assertEqual(self.confirm(), 1)

    def test_only_live_overnight_check_can_fetch_and_confirm_volume(self):
        review = {}
        plan = SessionPlan(self.owner, self.db, NEXT, session_close(NEXT), utc("2026-12-29T06:00"),
                           None, checkpoint=True)
        plan.references = [self.ref]
        self.owner.review_day(self.db, NEXT, 3, review, 100, True, plan, self.feed)
        self.feed.get.assert_not_called()
        self.assertIn(self.key, review["conflicts"])
        self.owner.review_day(self.db, NEXT, 3, review, 101, True, plan, self.feed, live=True)
        self.assertEqual(review["volumeConfirmed"], 1)
        self.assertNotIn(self.key, review["conflicts"])
        self.assertEqual(review["compared"], 1)
        self.owner.review_day(self.db, NEXT, 4, review, 102, False, plan, self.feed, live=True)
        self.assertEqual(self.feed.get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
