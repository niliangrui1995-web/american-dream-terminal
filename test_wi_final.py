"""Dated end-of-year WI evidence and migration from an unsuccessful tape check."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_review
import cta_review
import cta_summary
from daily_sources import Unavailable
import daily_store as store
from daily_update import DailyUpdater, SessionPlan
from market_sessions import session_close
from market_snapshot import Snapshot
import point_in_time
import security_master as ids
from test_cta_cross_market import DAY, STAMP, TARGETS, session
from test_cta_summary import changed, file, group
from test_updates import fixture, make_bar, utc
from test_when_issued_history import KBR, TZIC, FIRST, DAY as PRIOR, nyse


VALUES = {KBR: (13, 14, 8, 10, 140), TZIC: (6, 12, 6, 12, 200)}
OLD = "s:OLD"
CHECKED = int(utc("2027-01-01T06:01").timestamp())
NOW = utc("2027-01-01T06:05")


def tape():
    previous = [line.replace("_06/08/2026", "_12/30/2026") for line in group("OLD")]
    bad = changed(group("NTEST"), 0, 13, "ARCA")
    return file(session("KBRw") + bad + previous + session("TZICw"), STAMP)


def exchange(key):
    obj = nyse(key)
    opening, high, low, close, shares = map(str, VALUES[key])
    obj["quote"].update(time="Thursday, December 31, 2026 04:01:00 PM ET",
                        open=opening, high=high, low=low, last=close, volume=shares)
    obj["quoteHistory"]["historyList"].append(
        dict(date=DAY, open=opening, high=high, low=low, close=close, volume=shares))
    return obj


class ExchangeTests(unittest.TestCase):
    def test_whole_shares_need_both_nyse_sections_and_the_same_witness(self):
        candidates = cta_summary.parse(tape(), DAY, TARGETS, history_symbols=set(TARGETS))
        for key, (price, high, low, last, volume) in VALUES.items():
            item = candidates[cta_review.WI[key][2]]

            def check(obj, record=item):
                return cta_review.confirm_nyse(json.dumps(obj).encode(), key, DAY, record)

            self.assertEqual(check(exchange(key)), (Decimal(price), "quote_and_history", "FINRA", volume))
            for edit in (dict(volume="0"), dict(volume=str(volume - 1)), dict(volume=str(volume) + ".1"),
                         dict(cusip="other"), dict(open=None, high=None, low=None),
                         dict(time="Friday, January 1, 2027 04:10:00 PM ET"),
                         dict(high=str(high + 1)), dict(low=str(low - 1)), dict(last=str(last + 1))):
                obj = exchange(key)
                obj["quote"].update(edit)
                self.assertIsNone(check(obj), edit)
            obj = exchange(key)
            history = obj["quoteHistory"]["historyList"]
            dated = history[-1]
            for rows in ([], [history[0]], [dated, dated], [dict(dated, volume="0")],
                         [dict(dated, volume=str(volume) + ".125")], [dict(dated, open="6.25")]):
                obj["quoteHistory"]["historyList"] = rows
                self.assertIsNone(check(obj))
            obj = exchange(key)
            obj["quoteHistory"]["historyList"][-1]["open"] = obj["quote"]["open"] = str(price + 1)
            self.assertIsNone(check(obj))


class FinalMarketTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        fixture(self.root)
        (self.root / "screening").mkdir()
        path = self.root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(path, write=True))
        directory = {
            "s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
            "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N"),
            OLD: dict(name="Old Common Stock", category="equity_candidate", exchange_code="N"),
        }
        ids.observe(path, "2026-12-28", directory)
        for key in VALUES:
            directory[key] = dict(name=cta_review.WI[key][0] + " Common Stock When-Issued",
                                  category="equity_candidate", exchange_code="N")
        for day in (FIRST, PRIOR, DAY):
            self.book = ids.observe(path, day, directory)
        self.old = Snapshot(path, data_dir=self.root)
        self.job = DailyUpdater(self.old, lambda: None, directory=directory)
        self.job.universe["s"].add(OLD)
        self.job._apply_directory()
        self.assertEqual(self.book[KBR].start, FIRST)
        self.assertEqual(self.book[TZIC].start, FIRST)
        self.responses = {cta_review.WI[k][3]: exchange(k) for k in VALUES}
        self.client = SimpleNamespace(
            consolidated=Mock(return_value=tape()), closing_batches=[], close=Mock(),
            attempts=0, blocked=set(), cache=path.parent / "incoming",
            nyse_when_issued=Mock(side_effect=lambda s: json.dumps(self.responses[s]).encode()))
        self.job.feeds = Mock(return_value=self.client)

    def plan(self, now=NOW):
        return SessionPlan(self.job, self.db, DAY, session_close(DAY), now, None)

    def check(self, added, step=3):
        plan = self.plan()
        cta_review.check(plan, self.client, close_review.read(self.db, DAY), step)
        self.assertEqual(plan.added, added)
        return close_review.read(self.db, DAY)

    def legacy(self, previous=None):
        review = dict(step=3, checked=CHECKED, market="ready", retry=0)
        if previous is not None:
            review["cta"] = previous
        close_review.save(self.db, DAY, review)
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                                [("directory_day", DAY), ("cta_attempt:" + DAY, "3")])

    def test_fresh_attempt_and_receipts_bind_raw_and_exchange_sizes(self):
        result = self.check(2)
        receipt = result["cta"]
        self.assertEqual(close_review.prior_only(result), {OLD})
        self.assertEqual(set(receipt["whenIssued"]), set(VALUES))
        for key, raw in ((KBR, "140.000000"), (TZIC, "200.125000")):
            shares = VALUES[key][-1]
            proof = receipt["whenIssued"][key]
            self.assertEqual(proof["volumeProof"], dict(source="nyse_quote_and_history",
                                                      shares=shares, consolidated=raw))
            bar = self.db.execute("SELECT open,high,low,close,volume,source FROM bars WHERE ticker=? AND day=?",
                                  (key, DAY)).fetchone()
            self.assertEqual(tuple(bar), (*VALUES[key], "cta_nyse"))

            def good(data, size=shares):
                return cta_review.confirmed_when_issued(data, DAY, key, self.book[key], shares=size)

            self.assertTrue(good(receipt))
            self.assertFalse(good(receipt, shares + 1))
            for field in ("receiptDigest", "volumeProof"):
                broken = deepcopy(receipt)
                del broken["whenIssued"][key][field]
                self.assertFalse(good(broken))
            for field, value in (("shares", shares + 1), ("shares", True), ("consolidated", "200.120000"),
                                 ("source", "cta")):
                broken = deepcopy(receipt)
                broken["whenIssued"][key]["volumeProof"][field] = value
                self.assertFalse(good(broken))
        close_review.save(self.db, DAY, dict(result, step=3, checked=CHECKED))
        self.assertEqual(self.check(0)["cta"], receipt)
        self.assertEqual(self.check(0, step=4)["cta"], receipt)
        self.client.consolidated.assert_called_once_with(DAY)

    def test_a_single_wrong_exchange_volume_does_not_block_any_other_key(self):
        self.responses["TZIC/I"]["quote"]["volume"] = "0"
        review = self.check(1)
        self.assertEqual(set(review["cta"]["whenIssued"]), {KBR})
        self.assertTrue(review["cta"]["retry"])
        self.assertEqual(close_review.prior_only(review), {OLD})
        self.assertIn(TZIC, self.plan().missing)
        self.responses["TZIC/I"] = exchange(TZIC)
        close_review.save(self.db, DAY, dict(review, step=3, checked=CHECKED))
        self.assertEqual(self.check(0), dict(review, step=3, checked=CHECKED))
        self.assertEqual(set(self.check(1, 4)["cta"]["whenIssued"]), set(VALUES))
        self.assertEqual(self.client.consolidated.call_count, 2)
        self.assertEqual(self.client.nyse_when_issued.call_count, 3)

    def test_old_whole_file_failure_gets_one_new_attempt_without_advancing_or_waking_other_feeds(self):
        self.legacy()
        before = self.plan()
        before.save([make_bar(k, DAY) for k in before.missing - VALUES.keys() - {OLD}])
        before.record({KBR, TZIC, OLD}, "quote", "absent", 7200)
        run = (DAY, 5, CHECKED, CHECKED + 21600, "", 0)
        with self.db:
            self.db.executemany("INSERT INTO runs VALUES(?,1,0,NULL,'',0)",
                                [(d,) for d in ("2026-12-24", "2026-12-28", FIRST, PRIOR)])
            self.db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?)", run)
        with patch.object(close_review, "references", return_value=[make_bar("s:AAPL", DAY)]), \
                patch.object(SessionPlan, "stocks", side_effect=AssertionError("ordinary retry")):
            self.assertTrue(self.job.run(NOW))
            self.assertEqual(self.job.status()["added"], 2)
            self.assertTrue(self.job.run(utc("2027-01-01T06:25")))
            self.assertEqual(self.job.status()["added"], 0)
        review = close_review.read(self.db, DAY)
        self.assertEqual(review["step"], 3)
        self.assertEqual(set(review["cta"]["whenIssued"]), set(VALUES))
        self.assertEqual(close_review.prior_only(review), {OLD})
        self.assertEqual(tuple(self.db.execute("SELECT * FROM runs WHERE day=?", (DAY,)).fetchone()), run)
        self.assertEqual(self.db.execute("SELECT value FROM metadata WHERE name=?",
                                         ("cta_attempt:" + DAY,)).fetchone()[0], "3")
        self.client.consolidated.assert_called_once_with(DAY)
        self.assertEqual(self.client.nyse_when_issued.call_count, 2)
        snap = self.old.refreshed()
        pool = {k[2:]: snap.items[k] for k in VALUES}
        self.assertFalse(point_in_time.membership_gaps(snap, DAY, pool, root=self.root / "screening"))

    def test_upgrade_requires_current_stage_receipt_age_and_exact_listing_edition(self):
        self.legacy()
        review = close_review.read(self.db, DAY)
        self.assertFalse(cta_review.upgrade_due(self.db, DAY, review, 3, CHECKED + 60))
        self.assertTrue(cta_review.upgrade_due(self.db, DAY, review, 3, CHECKED + 61))
        for stage in (1, 2, 4):
            self.assertFalse(cta_review.upgrade_due(self.db, DAY, review, stage, CHECKED + 500))
            self.assertFalse(cta_review.upgrade_due(self.db, DAY, dict(review, step=stage), 3, CHECKED + 500))
        self.job.identity_day = PRIOR
        self.check(0)
        self.client.consolidated.assert_not_called()

    def test_previous_receipt_is_never_overwritten_or_upgraded_from_another_file(self):
        receipt = dict(day=DAY, sha256=hashlib.sha256(tape()).hexdigest(), whenIssued={},
                       previous={OLD: {"line": 77}}, retry=False)
        self.legacy(receipt)
        self.client.consolidated.return_value = tape().replace(b"21:04:00", b"21:04:01")
        with self.assertLogs("daily", level="WARNING"):
            self.assertEqual(self.check(0)["cta"], receipt)
        self.client.consolidated.return_value = tape()
        self.assertEqual(self.check(0)["cta"], receipt)
        self.client.consolidated.assert_called_once_with(DAY)
        self.client.nyse_when_issued.assert_not_called()

    def test_upgrade_preserves_existing_receipts_and_does_not_suppress_final(self):
        receipt = dict(day=DAY, sha256=hashlib.sha256(tape()).hexdigest(), whenIssued={},
                       previous={OLD: {"line": 77}}, retry=False)
        self.legacy(receipt)
        result = self.check(2)["cta"]
        self.assertEqual(result["previous"], receipt["previous"])
        self.assertNotIn("regular", result)
        self.assertEqual(set(result["whenIssued"]), set(VALUES))
        cta_review.check(self.plan(), self.client, close_review.read(self.db, DAY), 4,
                         dated_only=True, need_regular=True)
        self.assertEqual(self.client.consolidated.call_count, 2)
        self.assertIn("regular", close_review.read(self.db, DAY)["cta"])

    def test_failure_is_classified_and_never_loops(self):
        self.legacy()
        self.client.consolidated.side_effect = Unavailable("no sensitive text in log")
        self.client.last_status = 429
        with self.assertLogs("daily", level="INFO") as out:
            self.assertNotIn("cta", self.check(0))
        self.assertIn("获取失败，响应状态 429", str(out.output))
        self.assertNotIn("sensitive", str(out.output))
        self.client.consolidated.side_effect = None
        self.assertNotIn("cta", self.check(0))
        self.client.consolidated.assert_called_once_with(DAY)
        self.assertIn("cta", self.check(2, step=4))

    def test_empty_response_and_parse_error_cannot_be_reported_as_no_trade(self):
        self.client.consolidated.return_value = b""
        with self.assertLogs("daily", level="INFO") as out:
            self.assertNotIn("cta", self.check(0))
        self.assertIn("未返回文件", str(out.output))
        close_review.save(self.db, DAY, dict(step=3, checked=CHECKED))
        self.assertNotIn("cta", self.check(0))
        self.client.consolidated.assert_called_once_with(DAY)
        self.client.consolidated.return_value = b"bad\n"
        with self.assertLogs("daily", level="INFO") as out:
            self.assertNotIn("cta", self.check(0, step=4))
        self.assertIn("解析失败，4 字节", str(out.output))
        self.assertEqual(self.client.consolidated.call_count, 2)
