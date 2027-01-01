"""Keep per-request failures distinct from conflicting closing trades."""

import json
import unittest
from unittest.mock import Mock, patch

import requests

import daily_sources as sources
import screen_data
import session_evidence
from daily_update import metadata
from market_sessions import session_close
from test_close_sequence import quote
import test_daily_recovery as recovery
import test_feed_budget as budget
import test_quote_labels as labels
from test_updates import NEXT, make_bar


class QuoteDiagnostics(unittest.TestCase):
    def setUp(self):
        self.case = budget.FeedBudget()
        self.addCleanup(self.case.doCleanups)

    def run_failed(self, f, feed):
        with self.assertLogs("daily", "WARNING"):
            f.plan().stocks(feed, f.day)
        record = metadata(f.db, "quote_problems:" + f.day)
        self.assertFalse(any(text in record for text in ("https", "s:", "secret", "cookie")))
        return json.loads(record)

    def test_http_code_attaches_only_to_the_batch_that_was_sent(self):
        f = self.case.universe(190)
        feed = self.case.feed(b"")
        limited = budget.response(b"secret", 429)
        limited.headers["Retry-After"] = "900"
        feed.client.get.side_effect = [budget.response(b'v_pv_none_match=""'), limited]
        with patch("daily_sources.time.time", return_value=1798610400):
            saved = self.run_failed(f, feed)
        self.assertEqual(feed.attempts, 2)
        self.assertEqual(saved["targets"], 190)
        self.assertEqual(saved["failures"], [
            dict(offset=75, count=75, mapped=75, kind="http", sent=True, http=429, retryAt=1798611301),
            dict(offset=150, count=40, mapped=0, kind="retry_after", sent=False, http=None, retryAt=1798611301)])
        rows = f.plan().checked
        self.assertEqual(rows["s:Q0074", "quote"][0], "absent")
        self.assertEqual(rows["s:Q0075", "quote_problem"][0], "failed")
        self.assertEqual(rows["s:Q0150", "quote_problem"][0], "blocked")

    def test_no_http_result_is_invented_for_timeout_or_circuit_break(self):
        f = self.case.universe(479)
        feed = self.case.feed(b"")
        feed.client.get.side_effect = requests.Timeout("secret cookie")
        saved = self.run_failed(f, feed)
        self.assertEqual([p["kind"] for p in saved["failures"]], ["timeout"] * 3 + ["endpoint_limit"])
        self.assertEqual([p["count"] for p in saved["failures"]], [75, 75, 75, 254])
        self.assertTrue(all(p["http"] is None for p in saved["failures"]))
        self.assertEqual(sum(p["sent"] for p in saved["failures"]), 3)

    def test_html_is_unavailable_even_on_http_success_and_good_rows_survive(self):
        f = self.case.universe(151)
        feed = self.case.feed(b"")
        feed.client.get.side_effect = [budget.response(b"<html>secret cookie</html>"),
                                       budget.response(b"maintenance"), budget.response(b'v_pv_none_match=""')]
        saved = self.run_failed(f, feed)
        self.assertEqual([(p["http"], p["kind"]) for p in saved["failures"]],
                         [(200, "html"), (200, "envelope")])
        self.assertEqual(f.plan().checked["s:Q0150", "quote"][0], "absent")


class DailyDiagnostics(unittest.TestCase):
    def setUp(self):
        self.f = f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.sid = f.job.identities[f.key].sid
        f.feed.kline = Mock(return_value=[make_bar(f.key, NEXT)])
        f.plan().record([f.key], "quote", "absent", 0)

    def compare(self, **changes):
        f = self.f
        f.write_close(**changes)
        plan = f.plan(checkpoint=True)
        plan.missing = {f.key}
        plan.stock_history(f.feed, NEXT)
        return f.plan().checked

    def test_repeated_daily_differences_are_private_and_clear_with_a_real_bar(self):
        key = self.f.key
        first = self.compare(volume=32)
        self.assertEqual(first[key, "daily"][0], "mismatch")
        self.assertEqual(json.loads(first[key, "daily_difference"][0]), [self.sid, ["volume"]])
        later = self.compare(price=10.5)
        data = later[key, "daily_difference"][0]
        self.assertEqual(json.loads(data), [self.sid, ["close", "volume"]])
        self.assertEqual(session_evidence.daily_differences(data, "other"), set())
        self.assertFalse(session_evidence.quote_differences(data, self.sid))
        self.assertIn(key, self.f.job.gaps(self.f.db, NEXT))
        self.assertNotIn((key, "daily_difference"), self.compare())
        self.assertNotIn(key, self.f.job.gaps(self.f.db, NEXT))

    def test_a_legacy_dispute_cannot_turn_into_a_volume_only_diagnosis(self):
        f = self.f
        f.plan().record([f.key], "daily", "mismatch", 0)
        for raw in (None, ["retired", ["close"]], [self.sid, ["archive_close"]], [self.sid, [{}]]):
            with self.subTest(raw=raw), f.db:
                f.db.execute("UPDATE checked SET result=? WHERE source='daily_difference'", (json.dumps(raw),))
                saved = self.compare(volume=100)
                self.assertEqual(json.loads(saved[f.key, "daily_difference"][0]),
                                 [self.sid, ["unclassified", "volume"]])

    def test_ranges_and_incomplete_observations_have_distinct_fields(self):
        bar = make_bar(self.f.key, NEXT)
        compare = session_evidence.compare_daily
        self.assertEqual(compare(bar, None, None), set())
        self.assertEqual(compare(bar, None, (10, 13, 8)), {"high", "low"})
        self.assertEqual(compare(bar, dict(price=10.5, volume=12345), (9, 12, 9)), {"open", "close"})


class PrintDiagnostics(unittest.TestCase):
    def test_invalid_numbers_are_neither_observations_nor_price_conflicts(self):
        close = session_close(NEXT)
        archive = {"s:AAPL": dict(price=11, volume=12345, time=NEXT + " 16:00:02")}
        for field, bad in (("price", "nan"), ("price", -5), ("price", 0), ("price", "inf"),
                           ("volume", "inf"), ("volume", -3), ("volume", 12345.5),
                           ("volume", 2**53), ("volume", "12345.00000000000000001")):
            with self.subTest(field=field, bad=bad):
                line = quote(**{field: bad})
                for packet in (line, line + b"\n" + line):
                    reject, reasons, mapping = set(), {}, {"AAPL": "s:AAPL"}
                    bars, empty = sources.parse_quotes(packet, close, mapping, rejected=reject,
                                                       refusals=reasons, archived=archive)
                    self.assertFalse(reasons or reject or empty or bars)
                    self.assertFalse(screen_data.parse_closing_quotes(packet, NEXT, mapping))
                    bars, _ = sources.parse_quotes(packet + b"\n" + quote(), close, mapping,
                                                    rejected=reject, archived=archive)
                    self.assertEqual(len(bars), 1)
                    self.assertFalse(reject)

    def test_one_archive_and_two_lines_are_attributed_without_saving_raw_prices(self):
        for origin, price, size, fields in [
                ("archive", 11.2, 12345, ["archive_close"]),
                ("archive", 11, 12346, ["archive_volume"]),
                ("batch", 11.2, 12346, ["batch_close", "batch_volume"])]:
            with self.subTest(origin=origin, fields=fields):
                case = labels.RejectionReasons()
                self.addCleanup(case.doCleanups)
                case.setUp()
                rows = [quote(price=price, volume=size)]
                if origin == "archive":
                    case.f.write_close(time=NEXT + " 16:00:02")
                else:
                    rows.append(quote())
                self.assertEqual(case.receive(*rows), ["price_or_size"])
                detail = case.f.plan().checked[case.f.key, "quote_difference"][0]
                self.assertEqual(json.loads(detail), [case.case.sid, fields])

    def test_later_size_changes_do_not_erase_a_price_objection_or_classify_a_legacy_record(self):
        case = labels.RejectionReasons()
        self.addCleanup(case.doCleanups)
        case.setUp()
        f, sid = case.f, case.case.sid
        f.write_close(time=NEXT + " 16:00:02")
        self.assertEqual(case.receive(quote(price=11.1)), ["price_or_size"])
        for old, expected in (([sid, ["archive_close"]], {"archive_close", "archive_volume"}),
                              (["other", ["archive_close"]], {"archive_volume", "unclassified"}),
                              ([sid, ["other"]], {"archive_volume", "unclassified"}),
                              (None, {"archive_volume", "unclassified"})):
            with self.subTest(old=old):
                with f.db:
                    f.db.execute("UPDATE checked SET result=? WHERE source='quote_difference'",
                                 (json.dumps(old),))
                case.case.feed.quote_differences.clear()
                self.assertEqual(case.receive(quote(volume=12346)), ["price_or_size"])
                raw = f.plan().checked[f.key, "quote_difference"][0]
                self.assertEqual(session_evidence.quote_differences(raw, sid), expected)
                self.assertEqual(session_evidence.quote_differences(raw, "someone-else"), set())

    def test_legacy_zero_has_no_price_requirement_but_the_share_counts_must_match(self):
        for s in ("0", "0.0"):
            packet = quote(price="", volume=s, partial=True)
            self.assertEqual(sources.parse_quotes(packet, session_close(NEXT), {"AAPL": "s:AAPL"}),
                             ([], {"s:AAPL"}))
