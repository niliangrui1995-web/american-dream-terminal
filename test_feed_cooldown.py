"""Offline checks for endpoint Retry-After and no-charge deferrals."""
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

import cloud_once
from daily_sources import BatchDeferred, Feeds, Unavailable
from market_sessions import session_close
import screen_data
import screen_service
import session_evidence
import tencent_caps
from test_close_sequence import quote
from test_feed_budget import response
import test_session_evidence as sessions
from test_tencent_daily import listing
from test_updates import NEXT
import test_zero_review as zeros


BOOK = {"s:CAE": listing()}
CLOSE = session_close(NEXT)
URL = "https://qt.gtimg.cn/q=usCAE"
EMPTY = b'v_pv_none_match=""'


def limited(status=503, header="600"):
    result = response(b"untrusted body", status)
    if header is not None:
        result.headers["Retry-After"] = header
    return result


class FeedCooldown(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cache = self.root / "updates" / "incoming"
        self.now = self.enterContext(patch("daily_sources.time.time", return_value=int(CLOSE.timestamp()) + 10))
        self.enterContext(patch.object(requests.Session, "request", side_effect=AssertionError("network")))

    def feed(self, *replies, cache=None):
        stop = Mock()
        stop.wait.return_value = stop.is_set.return_value = False
        client = Feeds(stop, self.cache if cache is None else cache)
        self.addCleanup(client.close)
        client.client.get = Mock(side_effect=replies)
        return client

    def test_explicit_wait_survives_restart_and_isolates_other_hosts_and_workspaces(self):
        first = self.feed(limited(), response(b'{"code":0,"data":{}}'))
        until = self.now.return_value + 601
        with self.assertRaises(Unavailable):
            first.quotes(BOOK, CLOSE)
        self.assertEqual(first.request_info(), dict(kind="http", sent=True, http=503, retryAt=until))
        with self.assertRaises(BatchDeferred):
            first.quotes(BOOK, CLOSE)
        held = dict(kind="retry_after", sent=False, http=None, retryAt=until)
        self.assertEqual(first.request_info(), held)
        self.assertEqual(first.request_info("腾讯收盘"), held)
        self.assertEqual(first.bad_responses, {("腾讯收盘", "Q"): 1})
        first.stop.wait.assert_called_once()
        self.assertFalse(first.kline("s:CAE", NEXT, "Q"))
        self.assertEqual(first.attempts, 2)
        other = self.feed(response(EMPTY), cache=self.root / "other" / "updates" / "incoming")
        self.assertEqual(other.quotes(BOOK, CLOSE), ([], set()))
        self.now.return_value = until - 1
        for folder, name in ((self.root / "screening", "腾讯收盘复核"),
                             (self.cache.parent / "market_caps", "腾讯美股市值"),
                             (self.cache, "腾讯收盘")):
            client = self.feed(response(EMPTY), cache=folder)
            with self.assertRaises(BatchDeferred):
                client.get(name, URL)
            self.assertEqual(client.request_info(), held)
            client.client.get.assert_not_called()
            client.stop.wait.assert_not_called()
        self.now.return_value = until
        self.assertEqual(client.quotes(BOOK, CLOSE), ([], set()))
        self.assertEqual(client.request_info(), dict(kind="ok", sent=True, http=200, retryAt=0))

    def test_http_date_blocks_raw_and_regular_but_not_quotes(self):
        until = self.now.return_value + 60
        header = format_datetime(datetime.fromtimestamp(until, timezone.utc), usegmt=True)
        feed = self.feed(limited(429, header))
        with self.assertRaises(Unavailable):
            feed.kline("s:CAE", NEXT, "Q")
        self.assertEqual(feed.request_info()["retryAt"], until)
        feed = self.feed(response(EMPTY), response(b'{"code":0,"data":{}}'))
        for raw in (True, False):
            with self.assertRaises(BatchDeferred):
                feed.kline("s:EX", NEXT, "N", raw=raw)
            self.assertFalse(feed.request_info()["sent"])
        self.assertFalse(feed.bad_responses)
        self.assertEqual(feed.quotes(BOOK, CLOSE), ([], set()))
        self.now.return_value = until
        self.assertFalse(feed.kline("s:EX", NEXT, "N", raw=True))
        self.assertEqual(feed.attempts, 2)

    def test_sibling_rate_limit_during_request_spacing_is_not_a_network_failure(self):
        client = self.feed()
        other = self.feed(limited())

        def rate_limit(_):
            with self.assertRaises(Unavailable):
                other.quotes(BOOK, CLOSE)
            return False

        client.stop.wait.side_effect = rate_limit
        client.next_time["腾讯收盘"] = 101
        with patch("daily_sources.time.monotonic", return_value=100), self.assertRaises(BatchDeferred):
            client.quotes(BOOK, CLOSE)
        client.client.get.assert_not_called()
        self.assertFalse(client.bad_responses)
        self.assertEqual(client.request_info()["kind"], "retry_after")

    def test_only_owned_expired_markers_are_retired_in_the_data_directory(self):
        self.assertIsNone(self.feed(cache=".")._retry_dir)
        with patch("daily_sources.__file__", str(self.root / "daily_sources.py")):
            self.assertIsNone(self.feed(cache=self.cache)._retry_dir)
        folder = self.cache.parent / "feed-retry"
        folder.mkdir(parents=True)
        unknown = folder / "quotes-123"
        unknown.write_bytes(b"unrelated")
        future = folder / f"quotes-{self.now.return_value + 2500}"
        future.write_bytes(b"unrelated")
        with self.assertRaises(Unavailable):
            self.feed(limited()).quotes(BOOK, CLOSE)
        self.assertEqual(len(list(folder.iterdir())), 3)
        self.now.return_value += 601
        self.feed(response(EMPTY)).quotes(BOOK, CLOSE)
        self.assertEqual(set(folder.iterdir()), {unknown, future})

    def test_without_a_valid_header_the_original_limits_and_aliases_still_apply(self):
        for status, header, count in ((403, None, 1), (429, "-5", 1), (503, "invalid", 3),
                                      (503, "Thu, 01 Jan 1970 01:00:00 GMT", 3), (503, "9"*100, 3)):
            with self.subTest(status=status, header=header):
                client = self.feed(*(limited(status, header) for _ in range(count)), response(EMPTY))
                for _ in range(count):
                    with self.assertRaises(Unavailable):
                        client.quotes(BOOK, CLOSE)
                with self.assertRaises(BatchDeferred):
                    client.quotes(BOOK, CLOSE)
                self.assertEqual(client.request_info(), dict(kind="endpoint_limit", sent=False, http=None, retryAt=0))
                self.assertEqual(client.attempts, count)
                self.assertEqual(client.get("腾讯收盘复核", URL)[0], EMPTY)
                self.feed(response(EMPTY)).quotes(BOOK, CLOSE)
        self.assertFalse(self.cache.parent.exists())

    def test_diagnostics_are_per_call_and_never_include_server_or_exception_text(self):
        cases = ((response(b"<html>secret"), "html", 200), (response(b"secret"), "envelope", 200),
                 (response(b""), "empty", 200), (response(b"secret", 404), "http", 404),
                 (response(b"s" * 1048577), "too_large", 200), (requests.Timeout("secret"), "timeout", None),
                 (requests.ConnectionError("secret"), "connection", None),
                 (requests.exceptions.ChunkedEncodingError("secret"), "transport", None))
        for result, kind, status in cases:
            client = self.feed(result)
            with self.assertRaises(Unavailable):
                client.quotes(BOOK, CLOSE)
            self.assertEqual(client.request_info(), dict(kind=kind, sent=True, http=status, retryAt=0))
            self.assertEqual(client.quotes({"s:NE.A": None}, CLOSE), ([], set()))
            self.assertEqual(client.request_info(), dict(kind="skipped", sent=False, http=None, retryAt=0))
        client = self.feed(*(response(b"secret") for _ in range(8)))
        for _ in range(8):
            with self.assertRaises(Unavailable):
                client.quotes(BOOK, CLOSE)
        with self.assertRaises(BatchDeferred):
            client.quotes(BOOK, CLOSE)
        self.assertEqual(client.request_info(), dict(kind="venue_limit", sent=False, http=None, retryAt=0))

    def test_held_recheck_preserves_incoming_quotes_and_cap_attempts(self):
        with self.assertRaises(Unavailable):
            self.feed(limited()).quotes(BOOK, CLOSE)
        root = self.root / "screening"
        client = self.feed(cache=root)
        state = {}
        saved = screen_data.sync_closing_quotes(root, NEXT, {"AAPL"}, client, str, batches=[quote()],
                                               recheck={"AAPL"}, retry_state=state)
        self.assertEqual(saved["AAPL"]["volume"], 12345)
        self.assertFalse(state.get("sent"))
        self.assertFalse(client.attempts)
        path = self.cache.parent / "market_caps" / "backup.json"
        tencent_caps.collect(path, NEXT, {"CAE": ("s:CAE", "test", "OQ", BOOK["s:CAE"])},
                             (), {}, CLOSE, lambda rows: rows)
        self.assertFalse(path.with_name("tencent-attempt.json").exists())

    def test_only_sent_cap_batch_consumes_its_per_listing_budget(self):
        path = self.cache.parent / "market_caps" / "backup.json"
        codes = {f"Q{i:03d}": (f"s:Q{i:03d}", str(i), "OQ", BOOK["s:CAE"]) for i in range(80)}
        with patch.object(requests.Session, "get", side_effect=[limited()]) as call:
            tencent_caps.collect(path, NEXT, codes, (), {}, CLOSE, lambda rows: rows)
        call.assert_called_once()
        receipt = screen_data.read_json(path.with_name("tencent-attempt.json"))
        self.assertEqual(set(receipt["securities"]), {str(i) for i in range(75)})

    def test_deferred_raw_does_not_consume_a_slot_or_replace_the_receipt(self):
        f = sessions.GapTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.prices.return_value = {f.key: (11., 113)}
        f.quote()
        f.feed.kline.side_effect = BatchDeferred("腾讯日线")
        self.assertEqual(session_evidence.reconcile(f.plan, f.feed), 0)
        f.feed.kline.assert_called_once()
        self.assertNotIn((f.key, "raw"), f.new_plan().checked)
        f.feed.kline.side_effect = None
        self.assertEqual(session_evidence.reconcile(f.plan, f.feed), 1)
        self.assertEqual(f.plan.added, 1)

    def test_deferred_zero_is_not_charged_an_hour(self):
        f = zeros.Reconciliation()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.feed.kline.side_effect = BatchDeferred("腾讯日线")
        self.assertEqual(f.fix(), 0)
        self.assertNotIn("retry", f.review["zeroPending"][f.key])
        f.feed.kline.side_effect = None
        self.assertEqual(f.fix(stamp=101), 1)

    def test_only_a_sent_retry_consumes_a_desktop_or_cloud_attempt(self):
        root = self.root / "screening"
        snap = SimpleNamespace(files={"s": [self.root / "stocks"]})
        result = dict(day=NEXT, total=1)
        service = screen_service.ScreenService(root)
        service.result = result
        service.state = Mock(return_value=dict(day=NEXT, preliminary=True, stale=False, ready=True, step=2,
                                              running=False, error="", waitingFor=[]))
        progress = {}

        def execute(*args, retry_state, **kwargs):
            client = self.feed(response(EMPTY), cache=root)
            screen_data.sync_closing_quotes(root, NEXT, {"AAPL"}, client, str, recheck={"AAPL"},
                                            retry_state=retry_state)
            return result

        self.enterContext(patch.object(cloud_once, "ScreenService", return_value=service))
        self.enterContext(patch.object(cloud_once, "retry_due", return_value=True))
        self.enterContext(patch.object(cloud_once.screener, "execute", side_effect=execute))
        self.enterContext(patch.object(screen_service, "execute", side_effect=execute))
        self.enterContext(patch.object(screen_service, "quote_delay", return_value=0))
        with self.assertRaises(Unavailable):
            self.feed(limited()).quotes(BOOK, CLOSE)
        for attempts in (0, 1):
            cloud_once.screen_once(snap, NEXT, CLOSE, progress)
            service._work(snap, (), True)
            self.assertEqual(service.error, "")
            self.assertEqual((progress["quoteAttempts"], service.quote_attempts), (attempts, attempts))
            self.now.return_value += 601
