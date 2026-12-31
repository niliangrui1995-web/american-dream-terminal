"""Local simulations of incomplete upstream responses during a scheduled close."""
import csv
from datetime import timedelta
import json
import unittest
from unittest.mock import Mock, patch

import daily_sources as src
import daily_store
import security_master as ids
import test_daily_recovery as recovery
import test_updates as fixtures


class IndexIsolation(unittest.TestCase):
    def setUp(self):
        self.run_at = fixtures.TestUpdates()
        self.addCleanup(self.run_at.doCleanups)
        self.run_at.setUp()
        self.feed = self.run_at.feed

    def test_primary_shape_failures_and_out_of_range_time_allow_a_fallback(self):
        key = "i:SPX"
        stub = Mock()
        self.feed.cnyes = lambda k, day: src.Feeds.cnyes(stub, k, day)
        for raw in (None, [], "busy", {"s": "err"}, {"s": "ok", "t": []},
                    {"s": "ok", "t": [1798416000000], "o": [10], "l": [9], "h": [11], "c": [10]},
                    {"s": "ok", "t": [1798416000], "o": [1], "l": [1], "h": [2], "c": [True]}):
            with self.subTest(raw=raw), self.assertRaises(src.Unavailable):
                src.parse_cnyes({"data": raw}, key, fixtures.NEXT)
        with self.assertRaises(src.Unavailable):
            src.parse_cnyes(None, key, fixtures.NEXT)
        stub.get.return_value = b'{"data":null}', {}
        f = self.run_at
        with self.assertLogs("daily", "WARNING"):
            self.assertTrue(f.job.run(f.now))
        self.assertIn(("kline", key, fixtures.NEXT), self.feed.calls)
        self.assertEqual(f.job.status()["phase"], "current")
        self.assertEqual((f.ss.version, f.job.status()["gapReasons"]), (5, {}))
        self.assertFalse(f.query("SELECT * FROM checked WHERE source='index_problem'"))

    def test_recovered_index_does_not_assign_a_failure_to_an_unrelated_gap(self):
        f = self.run_at
        self.feed.cnyes = Mock(side_effect=src.Unavailable("busy"))
        self.feed.kaggle = Mock(return_value=[])
        with self.assertLogs("daily", "WARNING"):
            self.assertTrue(f.job.run(f.now))
        report = f.job.status()
        self.assertEqual((f.ss.version, report["stocks"], report["indices"]), (4, 2, 2))
        self.assertEqual(report["gapReasons"], {"unanswered": ["i:RUA"]})
        self.assertEqual((report["phase"], report["error"]), ("partial", ""))
        self.assertNotIn("待重试", report["message"])

    def test_provider_error_cannot_pose_as_a_successful_empty_index_lookup(self):
        feed = src.Feeds(Mock(), self.feed.cache)
        self.addCleanup(feed.close)
        feed.get = Mock()
        key, day = "i:SPX", fixtures.NEXT
        row = [day, 10, 11, 12, 9, 50]
        wrong = {"day": [row], "qt": {"usINX": ["", "", ".NDX"]}}
        for raw in ({"code": 429, "data": {}}, {"code": 0, "data": None},
                    {"code": 0, "data": {"usINX": None}}, {"code": 0, "data": {"usINX": wrong}}):
            feed.get.return_value = json.dumps(raw).encode(), {}
            with self.subTest(raw=raw), self.assertRaises(src.Unavailable):
                feed.kline(key, day)
        for body in (b'{"code":0,"data":{}}', b'{"code":0,"data":{"usINX":{"day":[]}}}'):
            feed.get.return_value = body, {}
            self.assertEqual(feed.kline(key, day), [])
        for body in (b'{"statusCode":503,"data":{"s":"no_data"}}',
                     b'{"data":{"s":"no_data","t":[1]}}',
                     b'{"data":null,"data":{"s":"no_data"}}'):
            feed.get.return_value = body, {}
            with self.subTest(body=body), self.assertRaises((src.Unavailable, ValueError)):
                feed.cnyes(key, day)
        feed.get.return_value = b'{"statusCode":200,"data":{"s":"no_data","t":[]}}', {}
        self.assertEqual(feed.cnyes(key, day), [])

    def test_single_index_failure_reopens_after_restart_and_retires_after_success(self):
        f = self.run_at
        self.feed.cnyes = Mock(side_effect=src.Unavailable("busy"))
        self.feed.kline = Mock(return_value=[])
        kaggle = self.feed.kaggle
        self.feed.kaggle = lambda key, *args: [] if key == "i:SPX" else kaggle(key, *args)
        with self.assertLogs("daily", "WARNING"):
            self.assertTrue(f.job.run(f.now))
        report = f.job.status()
        self.assertEqual(report["gapReasons"], {"unavailable": ["i:SPX"]})
        self.assertEqual((report["phase"], report["error"]), ("partial", ""))
        self.assertIn("待重试", report["message"])
        self.assertIsNotNone(report["retry"])
        self.assertEqual(f.ss.items["s:AAPL"]["last"], fixtures.NEXT)
        self.assertEqual(f.ss.items["i:SPX"]["last"], fixtures.BASE)
        self.feed.cnyes = lambda key, day: src.parse_cnyes({"data": {"s": "no_data"}}, key, day)
        self.feed.calls.clear()
        retry = f.worker()
        self.assertTrue(retry.run(f.now + timedelta(minutes=21)))
        self.assertEqual(retry.status()["gapReasons"], {"unanswered": ["i:SPX"]})
        self.feed.cnyes = lambda key, day: [fixtures.make_bar(key, day)]
        final = f.worker()
        self.assertTrue(final.run(f.now + timedelta(hours=2)))
        self.assertEqual(final.status()["gapReasons"], {})
        self.assertEqual((f.ss.version, final.status()["added"]), (5, 1))
        self.assertFalse(any(c[0] in ("stocks", "quotes", "cboe") for c in self.feed.calls))
        self.assertFalse(f.query("SELECT * FROM checked WHERE source='index_problem'"))

    def test_widespread_index_outage_is_still_reported(self):
        f = self.run_at
        self.feed.cnyes = self.feed.cboe = self.feed.kaggle = Mock(side_effect=src.Unavailable("offline"))
        self.feed.kline = Mock(return_value=[])
        with self.assertLogs("daily", "WARNING"):
            self.assertTrue(f.job.run(f.now))
        report = f.job.status()
        self.assertEqual((report["phase"], report["stocks"], report["indices"]), ("error", 2, 0))
        self.assertEqual(report["gapReasons"], {"unavailable": ["i:RUA", "i:SPX", "i:VIX"]})
        self.assertEqual(report["emptySymbols"], [])
        self.assertIsNotNone(report["retry"])

    def test_index_read_errors_are_scoped_to_remote_data_only(self):
        stub = Mock()
        stub.get.return_value = b"[" * 2000 + b"]" * 2000, {}
        with self.assertRaises(src.Unavailable):
            src.Feeds.cnyes(stub, "i:SPX", fixtures.NEXT)
        with self.assertRaises(src.Unavailable):
            src.parse_index_tail(b"x" * (csv.field_size_limit() + 1), "i:RUA", {fixtures.NEXT})
        append = daily_store.append

        def fail_index_write(db, target, candidates, *args, **kwargs):
            rows = list(candidates)
            if any(b.ticker == "i:SPX" for b in rows):
                raise OSError("disk")
            return append(db, target, rows, *args, **kwargs)

        with patch("daily_update.store.append", side_effect=fail_index_write):
            with self.assertRaisesRegex(OSError, "disk"):
                self.run_at.job.run(self.run_at.now)
        self.assertEqual(self.run_at.ss.items["s:AAPL"]["last"], fixtures.NEXT)


class DirectoryIsolation(unittest.TestCase):
    header = "Symbol|Security Name|Listing Exchange|ETF|Test Issue"
    trailer = "File Creation Time: 1230202616:00|"

    def test_unusable_optional_sec_table_never_supplies_an_issuer(self):
        feed = Mock()
        for body in (b"null", b"[]", b'"busy"', b"[" * 2000 + b"]" * 2000):
            feed.get.return_value = (body, {})
            self.assertEqual(src.fetch_ciks(feed), {})
        columns = ["cik", "name", "ticker", "exchange"]
        for row in (None, [1, "Apple"], [True, "Apple", "AAPL", "Nasdaq"],
                    [2**64, "Apple", "AAPL", "Nasdaq"], [1, "Apple", ["AAPL"], "Nasdaq"]):
            with self.subTest(row=row), self.assertRaises(ValueError):
                ids.parse_sec(json.dumps({"fields": columns, "data": [row]}))
        self.assertEqual(ids.parse_sec(json.dumps({"fields": columns, "data": [
            [320193, "Apple", "AAPL", "Nasdaq"], [1000, "Unlisted", None, None]]})),
                         {("AAPL", "Nasdaq"): 320193})

    def test_bad_directory_shape_cannot_silently_drop_a_ticker(self):
        lines = [self.header, *(f"T{i}|Sample {i}|Q|N|N" for i in range(3000))]
        def read(rows):
            return ids.parse_listings("\n".join([*rows, self.trailer]).encode())
        self.assertEqual(len(read(lines)[1]), 3000)
        for malformed in ("AAPL", "AAPL||Q|N|N", "AAPL|Apple||N|N", "AAPL|Apple|Q|N|",
                          "AAPL|Apple|Q|N|N|extra", "AAPL|" + "X" * (csv.field_size_limit() + 1) + "|Q|N|N"):
            with self.assertRaises(ValueError):
                read([self.header, malformed, *lines[1:]])
        with self.assertRaises(ValueError):
            read([self.header + "|Symbol", *lines[1:]])

    def test_required_directory_retries_without_promoting_unverified_history(self):
        f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        names = {k: dict(name=r.name, category=r.category, exchange_code=r.exchange_code)
                 for k, r in f.job.identities.items()}
        f.job.feeds = lambda *args: f.feed
        f.feed.listings = lambda: ("2026-12-29", names)
        f.feed.get = Mock(return_value=(b"null", {}))
        self.assertTrue(f.job.run(fixtures.utc("2026-12-29T21:31")))
        self.assertEqual(f.job.status()["stocks"], 2)
        self.assertEqual(f.feed.get.call_count, 1)
        dated = ids.directory(f.path, "2026-12-29", exact=True)
        f.feed.get = Mock(return_value=(f"{self.header}\nAAPL\n{self.trailer}".encode(), {}))
        f.feed.listings = lambda: src.Feeds.listings(f.feed)
        when = fixtures.utc("2026-12-30T21:31")
        self.assertTrue(f.job.run(when))
        report = f.job.status()
        self.assertEqual((report["stocks"], report["indices"]), (0, 3))
        self.assertEqual(report["identityHolds"], sorted(names))
        self.assertIn("代码目录", report["error"])
        self.assertFalse(ids.directory(f.path, "2026-12-30", exact=True)[0])
        self.assertEqual(dated, ids.directory(f.path, "2026-12-29", exact=True))
        f.feed.listings = lambda: ("2026-12-30", names)
        f.feed.get = Mock(return_value=(b"[]", {}))
        self.assertTrue(f.job.run(when + timedelta(minutes=90)))
        recovered = f.job.status()
        self.assertEqual((recovered["stocks"], recovered["directoryDay"]), (2, "2026-12-30"))
        self.assertEqual((recovered["identityHolds"], recovered["gapReasons"]), ([], {}))
