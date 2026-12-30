"""Exercise the live end-of-day workflow on synthetic, dated exchange receipts."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_review
import cta_review as cta
import daily_store as store
from daily_sources import Unavailable
from daily_update import DailyUpdater, SessionPlan
from market_sessions import session_close
from market_snapshot import Snapshot
import point_in_time
import screen_data
import screen_inputs
import security_master as ids
import session_evidence
from test_cta_summary import file, group
from test_market_cap import feed as market_feed, quote
from test_updates import fixture, utc, make_bar

DAY = "2026-12-29"
WI = "s:KBR.V"
OLD = "s:EX.A"


def tape():
    rows = group("EX.A") + group("EX.B") + group("KBRw", previous=False)
    return file(rows, "Tue Dec 29 20:45:22 EDT 2026 prod").replace(b"06/08/2026", b"12/28/2026")


def nyse(**changes):
    quote = dict(desc="KBR INC", exchg="NYSE", dispname="KBR/I", cusip=cta.WI[WI][4],
                 time="Tuesday, December 29, 2026 07:00:00 PM ET",
                 open="7.25", high="9", low="7", last="8", volume="0")
    return dict(quote=dict(quote, **changes), quoteHistory=dict(symbol="KBR/I", historyList=[]))


class CTAReview(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        fixture(root)
        path = root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(path, write=True))
        directory = {
            "s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
            "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N"),
            OLD: dict(name="Example Inc Class A", category="equity_candidate", exchange_code="N"),
        }
        ids.observe(path, "2026-12-28", directory)
        directory["s:EX.B"] = dict(name="Example Inc Class B", category="equity_candidate", exchange_code="N")
        directory[WI] = dict(name="KBR, Inc. Common Stock When-Issued", category="equity_candidate", exchange_code="N")
        self.book = ids.observe(path, DAY, directory)
        # EX.A traded on the previous day. KBR.V is new today.
        self.assertEqual(self.book[WI].start, DAY)
        self.job = DailyUpdater(Snapshot(path, data_dir=root), lambda: None, directory=directory)
        self.job.universe["s"].add(OLD)
        self.job._apply_directory()
        self.now = utc("2026-12-30T06:00")
        self.plan = self.new_plan()
        self.review = {"step": 2}
        self.client = SimpleNamespace(consolidated=Mock(return_value=tape()), closing_batches=[],
                                      nyse_when_issued=Mock(return_value=json.dumps(nyse()).encode()))

    def new_plan(self):
        return SessionPlan(self.job, self.db, DAY, session_close(DAY), self.now, None, checkpoint=True)

    def run_check(self, step=3):
        cta.check(self.plan, self.client, self.review, step)

    def test_exact_when_issued_identity_only(self):
        issue = self.book[WI]
        self.assertEqual(cta.symbol(WI, issue, DAY), "KBRw")
        self.assertEqual(cta.symbol(WI, issue, "2026-12-31"), "KBRw")
        for day in ("2026-12-28", "2027-01-04"):
            self.assertIsNone(cta.symbol(WI, issue, day))
        for change in (dict(exchange_code="Q"), dict(cik=1234), dict(start="2026-12-28"),
                       dict(status="待核"), dict(sid="other"), dict(category="other"),
                       dict(name="KBR, Inc. Common Stock")):
            self.assertIsNone(cta.symbol(WI, replace(issue, **change), DAY))
        self.assertIsNone(cta.symbol("s:ABC.V", replace(issue, ticker="s:ABC.V"), DAY))

    def test_no_early_download_and_restart_does_not_duplicate_a_day(self):
        self.run_check(2)
        self.client.consolidated.assert_not_called()
        self.run_check()
        self.assertEqual(self.plan.added, 1)
        self.assertEqual([tuple(r) for r in self.db.execute(
            "SELECT ticker,day,open,high,low,close,volume,source FROM bars")],
            [(WI, DAY, 7.25, 9, 7, 8, 108, "cta_nyse")])
        self.assertEqual(self.review, close_review.read(self.db, DAY))
        self.assertEqual(self.review["cta"]["whenIssued"][WI]["securityId"], self.book[WI].sid)
        self.plan = self.new_plan()
        self.run_check(4)
        self.assertNotIn(WI, self.plan.missing)
        self.client.consolidated.assert_called_once_with(DAY)
        self.client.nyse_when_issued.assert_called_once_with("KBR/I")

    def test_date_identity_and_price_must_match_the_primary_and_tape(self):
        for changes in (dict(exchg="ARCA"), dict(dispname="KBR"), dict(cusip="wrong"), dict(desc="other"),
                        dict(time="Monday, December 28, 2026 07:00:00 PM ET"),
                        dict(time="Tuesday, December 29, 2026 03:59:59 PM ET"),
                        dict(open="7.26"), dict(last="7.99"), dict(volume="1"), dict(high=True)):
            with self.subTest(changes=changes):
                self.client.nyse_when_issued.return_value = json.dumps(nyse(**changes)).encode()
                self.run_check()
                self.assertIn(WI, self.plan.missing)
                self.assertTrue(self.review["cta"]["retry"])
                self.db.execute("DELETE FROM metadata WHERE name LIKE 'cta_attempt:%'")

    def test_history_list_shape_and_date_cannot_hide_a_contradiction(self):
        record = cta.cta_summary.parse(tape(), DAY, {"KBRw": "NYSE"})["KBRw"]
        row = dict(date=DAY, open="7.25", high="9", low="7", close="8", volume="108")

        def verified(rows):
            source = nyse()
            source["quoteHistory"]["historyList"] = rows
            return cta.confirm_nyse(json.dumps(source).encode(), WI, DAY, record)

        self.assertTrue(verified([]))
        self.assertTrue(verified([row]))
        self.assertTrue(verified([dict(row, date="2026/12/28", close="7"), row]))
        for rows in ({}, "", None, [None], [{}], [dict(row, date=None)],
                     [dict(row, date="2026/12-29")], [dict(row, date="2026/02/30")],
                     [dict(row, date="2026/12/30")], [dict(row, close="9")],
                     [dict(row, volume="109")], [row, dict(row, date="2026/12/29")]):
            with self.subTest(rows=rows):
                self.assertFalse(verified(rows))

    def test_contradictory_or_duplicate_history_then_final_correction(self):
        source = nyse()
        row = dict(date=DAY.replace("-", "/"), open="7.25", high="9", low="7", close="8", volume="108")
        for history in ([row, row], [dict(row, volume="109")]):
            source["quoteHistory"]["historyList"] = history
            self.client.nyse_when_issued.return_value = json.dumps(source).encode()
            self.run_check()
            self.assertIn(WI, self.plan.missing)
            self.db.execute("DELETE FROM metadata WHERE name LIKE 'cta_attempt:%'")
        source["quoteHistory"]["historyList"] = [row]
        self.client.nyse_when_issued.return_value = json.dumps(source).encode()
        self.run_check(4)
        self.assertNotIn(WI, self.plan.missing)

    def test_only_an_earlier_close_cannot_create_a_new_bar_or_clear_a_gap(self):
        self.plan.record([OLD], "quote", "empty", 86400)
        self.run_check()
        # A previous price predating this issue cannot stand in for its own last.
        self.assertNotIn("s:EX.B", self.plan.prior_only)
        self.assertEqual(self.plan.prior_only, {OLD})
        self.assertIn(OLD, self.plan.missing)
        self.assertEqual(self.plan.save([make_bar(OLD, DAY)]), 0)
        self.assertNotIn(OLD, self.new_plan().want("raw"))
        self.assertIn(OLD, close_review.conflicts(self.review))
        self.assertNotIn(OLD, close_review.conflicts(self.review, items={OLD: {"securityId": "new"}}))
        self.assertEqual(session_evidence.no_trade(self.db, DAY, self.book), (set(), set()))
        with self.assertLogs("daily", level="INFO") as output:
            self.plan.finish()
        self.assertIn(f"未取得 {len(self.plan.missing)}，源报无成交 0", output.output[-1])
        snapshot = SimpleNamespace(directory_day=DAY, issues=self.book, dbfile=self.job.path, items={})
        with patch("market_cap.screen_closes", return_value={}):
            self.assertEqual(point_in_time.membership_gaps(snapshot, DAY, {}, pending=["EX.A"]), ["EX.A"])

    def prepare_carried(self):
        self.client.consolidated.return_value = tape().replace(b".593501", b".093501").replace(
            b"5.015000", b"5.010000")
        self.run_check()
        for source in ("quote", "daily"):
            self.plan.record([OLD], source, "absent", 3600)
        r = dict(price=5.01, volume=6, time=DAY + " 16:00:01", asof=DAY, source="tencent_us",
                 securityId=self.book[OLD].sid)
        screen_data.save_json(self.job.data_root / "screening/closing_quotes" / (DAY + ".json"), {"EX.A": r})
        name = self.book[OLD].name
        data = market_feed(quote("EX.A", name, "$5.01", "6"), asof=DAY)
        screen_data.save_json(self.job.path.parent / "market_caps/source.json",
                              dict(day=DAY, payload=data.decode(), sha256=hashlib.sha256(data).hexdigest(),
                                   captured=DAY + "T22:30:00+00:00", verified=True))
        self.client.blocked = set()
        self.client.halt_feed = Mock(side_effect=AssertionError("not a Nasdaq halt"))
        self.flat = store.DailyBar(OLD, DAY, 5.01, 5.01, 5.01, 5.01, 6, "tencent")
        self.client.kline = Mock(return_value=[self.flat])
        return self.review["cta"]

    def test_late_unadjusted_source_preserves_the_same_price_hold_as_an_early_row(self):
        receipt = self.prepare_carried()
        self.assertEqual(self.plan.save([self.flat]), 0)
        self.assertNotIn(OLD, self.plan.want("raw"))
        session_evidence.reconcile(self.plan, self.client)
        self.client.kline.assert_called_once_with(OLD, DAY, "N", raw=True)
        self.assertNotIn(OLD, self.new_plan().missing)
        self.assertEqual(store.read_rows(OLD, path=self.job.path), [(DAY, 5.01, 5.01, 5.01, 5.01, 6, "tencent")])
        self.assertEqual(self.new_plan().prior_only, {OLD})
        self.assertEqual(receipt, close_review.read(self.db, DAY)["cta"])
        self.assertEqual(close_review.prior_dates(self.job.path, self.book, DAY), {OLD: [DAY]})

    def test_legacy_receipt_needs_revalidation_of_identical_tape_before_raw(self):
        receipt = self.prepare_carried()
        receipt["previous"][OLD].pop("market")
        close_review.save(self.db, DAY, self.review)
        session_evidence.reconcile(self.new_plan(), self.client, raw_only=True)
        self.client.kline.assert_not_called()
        self.run_check(4)
        self.assertEqual(self.client.consolidated.call_count, 2)
        self.assertEqual(self.review["cta"]["previous"][OLD]["market"], "NYSE")
        session_evidence.reconcile(self.new_plan(), self.client, raw_only=True)
        self.client.kline.assert_called_once_with(OLD, DAY, "N", raw=True)
        self.assertEqual(self.new_plan().prior_only, {OLD})

    def test_carried_source_needs_exact_market_identity_volume_and_complete_proof(self):
        receipt = self.prepare_carried()
        issue = self.book[OLD]
        proof = receipt["previous"][OLD]
        for field, value in (("volume", "6.500000"), ("volume", "5.999999"), ("volume", "6"),
                             ("volume", "NaN"), ("last", "5.010001"), ("symbol", "EX.B"),
                             ("previous", DAY), ("previous", "2026-12-25"), ("securityId", "other"),
                             ("line", 0), ("market", "ARCA")):
            wrong = dict(receipt, previous={OLD: dict(proof, **{field: value})})
            self.assertFalse(cta.matches_carried(wrong, DAY, OLD, issue, 5.01, 6), field)
        for changes in (dict(day="2026-12-28"), dict(sha256=""), dict(previous={})):
            self.assertFalse(cta.matches_carried(dict(receipt, **changes), DAY, OLD, issue, 5.01, 6))
        for quantity in (5, 6.1, 7, 0):
            self.assertFalse(cta.matches_carried(receipt, DAY, OLD, issue, 5.01, quantity))
        self.assertTrue(cta.matches_carried(receipt, DAY, OLD, issue, 5.01, 6))

    def test_carried_source_rejects_nonflat_or_unconfirmed_record(self):
        self.prepare_carried()
        for price, volume in ((5.01, 7), (5.011, 6)):
            with patch.object(session_evidence, "recovery_closes", return_value={OLD: (price, volume)}):
                session_evidence.reconcile(self.plan, self.client)
            self.client.kline.assert_not_called()
        for row in (replace(self.flat, high=5.02), replace(self.flat, source="adjusted"),
                    replace(self.flat, volume=7), replace(self.flat, ticker="s:EX.B")):
            self.client.kline.return_value = [row]
            session_evidence.reconcile(self.plan, self.client)
            self.assertIn(OLD, self.new_plan().missing)
            self.plan.checked.pop((OLD, "raw"), None)
        self.assertEqual(self.client.kline.call_count, 4)

    def test_carried_source_does_not_commit_after_evidence_change(self):
        receipt = self.prepare_carried()

        def change(*args, **kwargs):
            receipt["previous"][OLD]["last"] = "10.000000"
            close_review.save(self.db, DAY, self.review)
            return [self.flat]

        self.client.kline.side_effect = change
        with self.assertRaisesRegex(ValueError, "CTA"):
            session_evidence.reconcile(self.plan, self.client)
        self.assertIn(OLD, self.new_plan().missing)
        self.assertIn((OLD, "daily"), self.new_plan().checked)

    def test_preserve_flat_vendor_record_but_mask_its_prices_in_future_screens(self):
        flat = store.DailyBar(OLD, DAY, 5, 5, 5, 5, 6, "tencent")
        self.assertEqual(self.plan.save([flat]), 1)
        self.run_check()
        self.assertNotIn(OLD, self.plan.missing)
        self.assertEqual(self.plan.prior_only, {OLD})
        item = {"securityId": self.book[OLD].sid, "id": OLD, "first": "2026-12-28"}
        snap = SimpleNamespace(items={OLD: item}, dbfile=self.job.path)
        [(when, key, sid, mask, reason)] = list(screen_inputs._dated_reviews(snap, "2026-12-30", {}))
        self.assertEqual((when, key, sid), (DAY, OLD, self.book[OLD].sid))
        self.assertEqual(mask, sum(screen_inputs.FIELDS[f] for f in "ohlc"))
        self.assertIn("2026-12-28", reason)
        item["securityId"] = "replacement"
        self.assertFalse(list(screen_inputs._dated_reviews(snap, "2026-12-30", {})))

    def test_network_or_malformed_file_cannot_certify_prices(self):
        self.client.consolidated.side_effect = [Unavailable("offline"), b"wrong"]
        for step in (3, 3, 4):
            self.run_check(step)
        self.assertNotIn("cta", self.review)
        self.assertIn(WI, self.plan.missing)
        self.assertEqual(self.client.consolidated.call_count, 2)

    def test_identity_changes_during_quote_read(self):
        with patch("cta_review.ids.stamp", side_effect=[1, 2]), patch.object(
                self.job, "history_matches", return_value=True):
            with self.assertRaisesRegex(ValueError, "目录发生变化"):
                self.run_check()
        self.assertIn(WI, self.plan.missing)
        self.assertNotIn("cta", self.review)
        self.assertFalse(self.db.execute("SELECT 1 FROM bars").fetchone())

    def test_failed_evidence_write_rolls_back_price_and_gap_receipts(self):
        self.plan.record([WI], "daily", "absent", 60)
        with patch("cta_review.close_review.write", side_effect=OSError("receipt")):
            with self.assertRaises(OSError):
                self.run_check()
        self.assertFalse(self.db.execute("SELECT 1 FROM bars").fetchone())
        self.assertIn(WI, self.plan.missing)
        self.assertIn((WI, "daily"), self.new_plan().checked)
        self.assertNotIn("cta", self.review)

    def test_refresh_failure_cannot_orphan_a_committed_bar(self):
        self.job.on_change = Mock(side_effect=OSError("refresh"))
        self.job.last_refresh = 0
        with self.assertRaises(OSError):
            self.run_check()
        self.assertNotIn(WI, self.new_plan().missing)
        self.assertIn(WI, close_review.read(self.db, DAY)["cta"]["whenIssued"])

    def test_wrong_session_rejected_and_conflicting_dated_quote_not_overridden(self):
        screen_data.save_json(self.job.data_root / "screening/closing_quotes" / (DAY + ".json"),
                              {WI[2:]: dict(price=8, volume=107, time=DAY + " 16:00:01", asof=DAY,
                                            source="tencent_us", securityId=self.book[WI].sid)})
        self.run_check()
        self.assertIn(WI, self.plan.missing)
        close_review.save(self.db, "2026-12-28", self.review)
        with self.assertRaises(ValueError):
            close_review.read(self.db, "2026-12-28")

    def prepare_final(self):
        self.client.cache = self.job.path.parent / "incoming"
        self.client.blocked, self.client.attempts = set(), 0
        self.client.stocks = Mock(return_value=[make_bar("s:AAPL", DAY)])
        self.client.close = Mock()
        self.job.feeds = Mock(return_value=self.client)
        self.plan.save([store.DailyBar(OLD, DAY, 5.015, 5.015, 5.015, 5.015, 6, "tencent")])

    def test_missed_final_checks_dated_tape_but_never_another_days_live_venue_quote(self):
        self.prepare_final()
        close_review.save(self.db, DAY, self.review)
        self.job.finish_previous(DAY, utc("2026-12-30T21:35:00"))
        review = close_review.read(self.db, DAY)
        self.assertEqual(review["step"], 4)
        self.assertEqual(close_review.prior_only(review), {OLD})
        self.client.consolidated.assert_called_once_with(DAY)
        self.client.nyse_when_issued.assert_not_called()
        self.assertIn(WI, self.new_plan().missing)

    def test_full_table_still_retries_a_missed_tape_at_final(self):
        self.prepare_final()
        self.plan.save([make_bar(key, DAY) for key in self.plan.missing])
        self.assertFalse(self.plan.missing)
        close_review.save(self.db, DAY, dict(step=3, market="ready"))
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                                [("directory_day", DAY), ("cta_attempt:" + DAY, "3")])
            self.db.executemany("INSERT INTO runs VALUES(?,1,0,NULL,'',0)",
                                [("2026-12-24",), ("2026-12-28",)])
        with patch.object(close_review, "references", return_value=[make_bar("s:AAPL", DAY)]):
            self.assertTrue(self.job.run(utc("2026-12-30T13:45:00")))
        review = close_review.read(self.db, DAY)
        self.assertEqual(review["step"], 4)
        self.assertEqual(close_review.prior_only(review), {OLD})
        self.client.consolidated.assert_called_once_with(DAY)
        self.client.nyse_when_issued.assert_not_called()
