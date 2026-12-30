"""Dated evidence, disjoint reads, retry and rollback across all daily consumers."""
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_review
import cloud_blocks
from daily_sources import Feeds
import daily_store as store
from daily_update import DailyUpdater
import market_cap
from market_snapshot import Snapshot
import price_basis
import quote_identity
from read_daily import bars
import screen_data
from screen_inputs import market_rows
import security_master as ids
from test_updates import fixture, BASE, NEXT
from test_tencent_daily import packet
import zero_review


class Reconciliation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.price = fixture(self.root)["s"][0]
        self.path = self.root / "updates/daily.sqlite3"
        with duckdb.connect() as db:
            db.execute("CREATE TABLE src AS SELECT * FROM read_parquet(?)", [str(self.price)])
            db.execute("UPDATE src SET volume=0, zero_volume=true WHERE symbol='AAPL'")
            db.execute("COPY src TO ? (FORMAT PARQUET)", [str(self.price)])
        self.key = "s:AAPL"
        self.bar = store.DailyBar(self.key, BASE, 10, 12, 8, 10, 64731, "tencent")
        self.db = self.enterContext(store.connect(self.path, write=True))
        directory = {self.key: dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
                     "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}
        self.issue = ids.observe(self.path, BASE, directory)[self.key]
        self.snap = Snapshot(self.path, data_dir=self.root)
        self.owner = DailyUpdater(self.snap, lambda: None)
        self.feed = Mock(cache=self.root, blocked=set())
        self.feed.kline.return_value = [self.bar]
        self.prices = self.enterContext(patch.object(market_cap, "cached_closes",
                                                     return_value={self.key: (10, 64731)}))
        self.review = {}

    def fix(self, stamp=100, day=BASE, **opts):
        return zero_review.reconcile(self.owner, self.db, day, self.review, self.feed, stamp, **opts)

    def test_exactly_one_replacement_all_consumers_and_old_version_unchanged(self):
        before = self.price.read_bytes()
        self.assertEqual(self.fix(), 1)
        self.assertEqual(self.fix(), 0)
        self.feed.kline.assert_called_once_with(self.key, BASE, "Q", raw=True)
        self.assertEqual(self.price.read_bytes(), before)
        s = self.snap.refreshed()
        self.assertEqual(s.version, 1)
        self.assertEqual(json.loads(self.snap.bars(self.key)[0])["rows"][0][5], 0)
        self.assertEqual(json.loads(s.bars(self.key)[0])["rows"], [[BASE,10,12,8,10,64731,"tencent",False]])
        self.assertEqual(s.items[self.key]["count"], 1)
        self.assertEqual(s.items[self.key]["repairedZeroDay"], BASE)
        other = self.root / "wrong.parquet"
        other.write_bytes(b"wrong base")
        with self.assertRaisesRegex(ValueError,"基础行情"):
            store.replacement_keys(self.path, s.version, s.issues, base=other)
        self.assertEqual(s.trades[self.key][-1][1], 10)
        self.assertEqual(store.replacement_keys(self.path, 0, s.issues), set())
        self.assertEqual(market_cap.daily_observations(s, BASE)[self.key][:2], (10, 64731))
        self.assertEqual(close_review.local_day(self.owner, self.db, BASE)[self.key][4], 64731)
        self.assertEqual(price_basis.histories(s, [self.key])[self.key][-1][-1], 64731)
        self.assertEqual(market_rows(s, {"AAPL":s.items[self.key]}, self.price)["v"].tolist(), [64731.])
        data = {k: a+b for k,a,b in cloud_blocks.histories(s)}
        self.assertEqual([r[5] for r in data[self.key]], [64731])
        self.assertNotEqual(cloud_blocks.history_keys(self.snap), cloud_blocks.history_keys(s))
        self.assertEqual(bars("AAPL", dbfile=self.path, data_dir=self.root)[1][0][6], 64731)
        self.assertIn(self.key, DailyUpdater(s, lambda: None).universe["s"])
        self.db.execute("UPDATE bars SET volume=123")
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "订正"):
            Snapshot(self.path, data_dir=self.root)

    def test_pending_volume_only_or_wrong_source_never_becomes_ohlc(self):
        for i, bars_ in enumerate(([], [replace(self.bar, volume=64730)], [replace(self.bar, day=NEXT)],
                                   [replace(self.bar, close=11)], [self.bar, self.bar],
                                   [replace(self.bar, source="fixture")], [replace(self.bar, ticker="s:X")])):
            self.feed.kline.return_value = bars_
            self.assertEqual(self.fix(100+86400*i), 0)
            self.assertIn(self.key, close_review.conflicts(self.review))
            self.assertEqual(self.fix(101+86400*i), 0)
            self.assertEqual(self.feed.kline.call_count, i + 1)
        self.assertEqual(store.replacements(self.db), {})
        self.prices.return_value = {}
        self.feed.kline.return_value = [self.bar]
        self.assertEqual(self.fix(999999), 1)
        self.assertFalse(self.review["zeroPending"])
        self.assertEqual(self.review["zeroNext"], 0)

    def test_issuer_collision_late_trade_and_no_repeat_for_positive_bar(self):
        self.prices.return_value["s:ABR$D"] = (10, 42)
        self.owner.identities[self.key] = replace(self.issue, sid="other")
        self.assertEqual(self.fix(), 0)
        self.feed.kline.assert_not_called()
        self.assertEqual(set(self.review["zeroPending"]), {self.key})
        self.owner.identities[self.key] = self.issue
        with patch.object(ids,"directory",return_value=("",{})):
            self.assertEqual(self.fix(90000), 0)
        self.feed.kline.assert_not_called()
        self.assertEqual(self.fix(90001), 1)

    def test_prior_raw_retries_require_dated_identity_and_unadjusted_bar(self):
        self.feed = Feeds(Mock(), self.root)
        self.addCleanup(self.feed.close)
        row = [BASE, 10, 10, 12, 8, 64731]
        def response(issuer, **series):
            payload = packet("AAPL.OQ", "Apple Inc.", **series)
            fields = payload["qt"]["usAAPL.OQ"]
            fields[30], fields[46] = NEXT + " 16:00:05", issuer
            return json.dumps({"code": 0, "data": {"usAAPL.OQ": payload}}).encode(), {}
        self.feed.get = Mock(side_effect=[
            response("Other Corp.", day=[row]),
            response("Apple Inc.", qfqday=[row], day=[[NEXT, *row[1:]]]),
            response("Apple Inc.", day=[row], qfqday=[[BASE, 5, 5, 6, 4, 129462]])])
        self.assertEqual(self.fix(), 0)
        self.prices.return_value = {}
        self.assertEqual(self.fix(90000), 0)
        self.assertEqual(self.fix(180000), 1)
        self.assertEqual(self.feed.get.call_count, 3)
        self.assertEqual(close_review.local_day(self.owner, self.db, BASE)[self.key][:5], (10, 12, 8, 10, 64731))

    def test_pending_evidence_cannot_change_day_or_symbol(self):
        self.assertEqual(self.fix(limit=0), 0)
        self.prices.return_value = {}
        original = self.review["zeroPending"][self.key]
        for bad in (dict(day=NEXT), dict(ticker="s:OTHER"), dict(nasdaq=[10, True]),
                    dict(securityId=None), dict(nasdaq=[float("nan"), 64731], retry="unknown")):
            self.review["zeroPending"][self.key] = dict(original, **bad)
            with self.assertLogs("zero_review", "WARNING") as logs:
                self.assertEqual(self.fix(90000), 0)
            self.assertIn("回执", logs.output[0])
            self.assertIn(self.key, close_review.conflicts(self.review))
            self.assertGreater(self.review["zeroNext"], 90000)
        self.feed.kline.assert_not_called()
        self.assertFalse(store.replacements(self.db))
        self.prices.return_value = {self.key: (10, 64731)}
        self.assertEqual(self.fix(180000), 1)

    def test_one_bad_receipt_does_not_block_an_independent_repair(self):
        other = "s:ABR$D"
        self.review["zeroPending"] = {other: dict(securityId=self.owner.identities[other].sid,
                                                 ticker=other, day=BASE, nasdaq=[10, 64731])}
        self.db.execute("INSERT INTO checked VALUES(?,?,?,?,?)", (NEXT, self.key, "quote", "empty", 999999))
        self.db.commit()
        self.feed.kline.return_value = [replace(self.bar, day=NEXT)]
        with patch.object(ids, "directory", return_value=(NEXT, self.owner.identities)), \
                self.assertLogs("zero_review", "WARNING"):
            self.assertEqual(self.fix(day=NEXT), 1)
        self.feed.kline.assert_called_once_with(self.key, NEXT, "Q", raw=True)
        self.assertEqual(set(close_review.conflicts(self.review)), {other})

    def test_broken_retry_timer_rechecks_existing_proof(self):
        self.assertEqual(self.fix(limit=0), 0)
        self.prices.return_value = {}
        self.review["zeroPending"][self.key]["retry"] = "unknown"
        self.assertEqual(self.fix(90000), 1)
        self.feed.kline.assert_called_once_with(self.key, BASE, "Q", raw=True)

    def test_conflicting_cik_is_not_the_dated_security(self):
        self.owner.identities[self.key] = replace(self.issue, cik=111)
        book = {self.key: replace(self.issue, cik=222)}
        with patch.object(ids, "directory", return_value=(BASE, book)):
            self.assertEqual(self.fix(), 0)
        self.feed.kline.assert_not_called()
        self.assertIn(self.key, close_review.conflicts(self.review))

    def test_first_check_reads_new_close_and_retries_across_session_roll(self):
        self.prices.return_value = {}
        def prepare():
            self.prices.return_value = {self.key: (10, 64731)}
        self.assertEqual(self.fix(100, limit=0, prepare=prepare), 0)
        self.assertEqual(self.review["zeroNext"], 400)
        self.assertIn(self.key, self.review["zeroPending"])
        self.prices.return_value = {}
        self.assertEqual(zero_review.retry_previous(self.owner, self.db, NEXT, self.feed, 399), 0)
        self.feed.kline.assert_not_called()
        self.assertEqual(zero_review.retry_previous(self.owner, self.db, NEXT, self.feed, 400), 1)
        prior = close_review.read(self.db, BASE)
        self.assertFalse(prior["zeroPending"])
        self.assertEqual(prior["seq"], 1)
        self.assertEqual(zero_review.retry_previous(self.owner, self.db, NEXT, self.feed, 99999), 0)
        self.feed.kline.assert_called_once()

    def test_empty_quote_receipt_is_not_final_when_another_source_shows_trading(self):
        self.db.execute("INSERT INTO checked VALUES(?,?,?,?,?)",(NEXT,self.key,"quote","empty",999999))
        self.db.commit()
        self.feed.kline.return_value = [replace(self.bar,day=NEXT)]
        with patch.object(ids,"directory",return_value=(NEXT,self.owner.identities)):
            self.assertEqual(self.fix(day=NEXT), 1)
        self.assertFalse(store.replacements(self.db))
        self.assertFalse(self.db.execute("SELECT * FROM checked").fetchall())

    def add_empty(self, day, key):
        self.owner.identities = ids.observe(self.path, day, self.owner.directory)
        self.owner.identity_day = day
        sid = self.owner.identities[key].sid
        with self.db:
            self.db.executemany("INSERT INTO checked VALUES(?,?,?,?,?)",
                                [(day, key, "quote", "empty", 999999),
                                 (day, key, "quote_sid", sid, 999999)])

    def prior_price(self):
        self.review["cta"] = {"day": NEXT, "previous": {
            self.key: dict(securityId=self.issue.sid, previous=BASE, last="10", volume="64731.2")}}
        close_review.save(self.db, NEXT, self.review)

    def test_cta_previous_close_prevents_cached_and_raw_additions_for_this_issue_only(self):
        self.add_empty(NEXT, self.key)
        self.prior_price()
        flat = store.DailyBar(self.key, NEXT, 10, 10, 10, 10, 64731, "tencent")
        self.feed.kline.return_value = [flat]
        with patch.object(close_review, "references", return_value=[replace(flat, source="marketparquet")]) as cached:
            self.assertEqual(self.fix(day=NEXT), 0)
            cached.assert_not_called()
        self.assertEqual(self.fix(day=NEXT), 0)
        self.feed.kline.assert_not_called()
        self.assertEqual(dict(self.db.execute("SELECT source,result FROM checked")),
                         {"quote": "empty", "quote_sid": self.issue.sid})
        self.assertFalse(self.db.execute("SELECT * FROM bars").fetchall())
        self.assertFalse(self.review.get("zeroNext"))
        self.review["cta"]["previous"][self.key]["securityId"] = "retired"
        self.assertEqual(self.fix(day=NEXT), 1)
        self.feed.kline.assert_called_once_with(self.key, NEXT, "Q", raw=True)

    def test_cta_previous_close_freezes_pending_receipt_but_not_another_issue(self):
        self.add_empty(NEXT, self.key)
        self.assertEqual(self.fix(day=NEXT, limit=0), 0)
        original = self.review["zeroPending"][self.key].copy()
        self.prior_price()
        other = "s:ABR$D"
        self.add_empty(NEXT, other)
        self.prices.return_value = {self.key: (11, 100), other: (10, 64731)}
        self.feed.kline.return_value = [replace(self.bar, day=NEXT, ticker=other)]
        self.assertEqual(self.fix(500, day=NEXT), 1)
        self.feed.kline.assert_called_once_with(other, NEXT, "N", raw=True)
        self.assertEqual(self.review["zeroPending"], {self.key: original})
        self.assertEqual(self.review["zeroNext"], 0)
        self.assertIn(self.key, close_review.conflicts(close_review.read(self.db, NEXT)))

    def test_prior_day_cta_receipt_does_not_consume_the_next_retry_slot(self):
        self.add_empty(NEXT, self.key)
        self.assertEqual(self.fix(day=NEXT, limit=0), 0)
        original = self.review["zeroPending"][self.key].copy()
        # Simulate a restart after CTA evidence, before the old timer was retired.
        self.prior_price()
        self.review = {}
        later = "2026-12-29"
        self.add_empty(later, self.key)
        self.assertEqual(self.fix(day=later, limit=0), 0)
        self.prices.return_value = {}
        self.feed.kline.return_value = [replace(self.bar, day=later)]
        self.assertEqual(zero_review.retry_previous(self.owner, self.db, "2026-12-30", self.feed, 500), 1)
        self.feed.kline.assert_called_once_with(self.key, later, "Q", raw=True)
        saved = close_review.read(self.db, NEXT)
        self.assertEqual(saved["zeroPending"], {self.key: original})
        self.assertEqual(saved["zeroNext"], 0)
        with patch.object(zero_review, "reconcile") as check:
            self.assertEqual(zero_review.retry_previous(self.owner, self.db, "2026-12-30", self.feed, 90000), 0)
            # A legacy receipt without a SID cannot occupy every later slot.
            del saved["zeroPending"][self.key]["securityId"]
            close_review.save(self.db, NEXT, saved)
            self.assertEqual(zero_review.retry_previous(self.owner, self.db, "2026-12-30", self.feed, 90001), 0)
            check.assert_not_called()
        self.assertEqual(self.db.execute("SELECT count(*) FROM checked WHERE day=?", (NEXT,)).fetchone()[0], 2)

    def test_invalid_batch_rolls_back_and_corrupt_legacy_record_is_not_bound(self):
        entry = dict(ticker=self.key, securityId=self.issue.sid, day=BASE,
                     original=[10,10,10,10,0,"fixture"], nasdaq=[10,64731])
        with self.assertRaisesRegex(ValueError, "基础行情摘要"):
            store.repair_zeroes(self.db, [(self.bar,entry)])
        entry["baseSHA256"] = store.file_hash(self.price)
        with self.assertRaisesRegex(ValueError, "重复"):
            store.repair_zeroes(self.db, [(self.bar,entry),(self.bar,entry)])
        self.assertFalse(self.db.execute("SELECT * FROM bars").fetchall())
        self.assertFalse(store.replacements(self.db))
        path = self.root / "closing_quotes" / (BASE+".json")
        row = dict(source="tencent_us",price=10,volume=64731,asof=BASE,time=BASE+" 13:00:00")
        for bad in (dict(time=BASE+" 12:59:59"),dict(price=11),dict(asof=NEXT),dict(securityId="old")):
            screen_data.save_json(path, {"AAPL": dict(row, **bad)})
            self.assertEqual(quote_identity.migrate(self.snap,self.root,BASE), 0)
        screen_data.save_json(path, {"AAPL": row})
        self.assertEqual(quote_identity.migrate(self.snap,self.root,BASE), 1)
        self.assertEqual(quote_identity.migrate(self.snap,self.root,BASE), 0)
        self.assertEqual(screen_data.read_json(path)["AAPL"], dict(row,securityId=self.issue.sid))
