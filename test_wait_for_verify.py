"""Offline tests for the local, anonymous pre-push check reader."""
from contextlib import redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
import ssl
import unittest
from unittest.mock import Mock, patch

from tools import wait_for_verify as verify


SHA = "a1" * 20


def run_record(number=1, **fields):
    return dict({"id": number, "name": "terminal-verify", "head_sha": SHA,
                 "app": {"slug": "github-actions"}, "status": "completed",
                 "conclusion": "success"}, **fields)


def packet(*runs):
    return {"check_runs": list(runs), "total_count": len(runs)}


def reply(data=None, status=200, mime="application/json; charset=utf-8"):
    response = Mock(status=status)
    response.getheader.return_value = mime
    response.read.return_value = data if isinstance(data, bytes) else json.dumps(data).encode()
    return response


class CheckReaderTests(unittest.TestCase):
    def setUp(self):
        self.https = self.enterContext(patch.object(http.client, "HTTPSConnection"))
        self.connection = self.https.return_value
        self.respond = self.connection.getresponse
        self.clock = 0
        self.enterContext(patch.object(verify.time, "monotonic", lambda: self.clock))
        self.sleep = self.enterContext(patch.object(verify.time, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.clock += seconds

    def test_only_one_complete_lowercase_commit_is_accepted(self):
        for args in ([], [SHA.upper()], [SHA[:39]], [SHA+"\n"], [SHA+"/../"], ["g"*40], [SHA, SHA]):
            with redirect_stderr(io.StringIO()):
                self.assertEqual(verify.main(args), 1)
        self.https.assert_not_called()

    def test_anonymous_fixed_request_and_success(self):
        self.respond.return_value = reply(packet(run_record(123)))
        output = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "unused", "HTTPS_PROXY": "https://unused.invalid"}), \
                redirect_stdout(output):
            self.assertEqual(verify.main([SHA]), 0)
        self.assertIn("#123 已通过", output.getvalue())
        self.https.assert_called_once_with("api.github.com", timeout=15)
        self.connection.request.assert_called_once_with(
            "GET", "/repos/niliangrui1995-web/american-dream-terminal/commits/" +
            SHA + "/check-runs?check_name=terminal-verify",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "terminal-verify-reader"})
        self.connection.close.assert_called_once()
        self.sleep.assert_not_called()

    def test_waits_for_newest_run_even_with_earlier_success(self):
        self.respond.side_effect = [
            reply(packet()),
            reply(packet(run_record(3, status="queued", conclusion=None), run_record())),
            reply(packet(run_record(), run_record(3, status="in_progress", conclusion=None))),
            reply(packet(run_record(3), run_record(2, conclusion="failure"))),
        ]
        self.assertEqual(verify.wait_for_verify(SHA), 3)
        self.assertEqual(self.clock, 210)
        self.assertEqual(self.connection.close.call_count, 4)

    def test_unsuccessful_latest_check_stops_immediately(self):
        for conclusion in ("cancelled", "failure", "stale", "skipped", "timed_out", "neutral", "action_required"):
            self.respond.return_value = reply(packet(run_record(2, conclusion=conclusion), run_record()))
            with self.assertRaisesRegex(verify.VerifyError, "terminal-verify #2"):
                verify.wait_for_verify(SHA)
        self.sleep.assert_not_called()

    def test_rejects_untrusted_partial_ambiguous_or_invalid_runs(self):
        bad_records = [run_record(**fields) for fields in (
            {"head_sha": "b"*40}, {"name": "another"}, {"app": None}, {"app": {"slug": "other"}},
            {"id": True}, {"id": 0}, {"conclusion": None}, {"conclusion": "unknown"},
            {"status": "waiting"}, {"status": "unknown", "conclusion": None})]
        for data in [None, [], {}, packet(None), packet(run_record(), run_record()),
                     dict(packet(run_record()), total_count=2), dict(packet(run_record()), total_count=True),
                     *map(packet, bad_records)]:
            with self.subTest(data=data), self.assertRaises(verify.VerifyError):
                verify.successful_run(data, SHA)

    def test_no_redirects_rate_limit_retries_or_raw_error_output(self):
        for response in (reply(status=301), reply(status=307), reply(status=403), reply(status=429),
                         reply(status=404), reply(mime="text/html"), reply(b"private response"),
                         reply(b"0" * (verify.MAX_BODY + 1))):
            self.respond.return_value = response
            errors = io.StringIO()
            with redirect_stderr(errors):
                self.assertEqual(verify.main([SHA]), 1)
            self.assertNotIn("private response", errors.getvalue())
        self.assertEqual(self.connection.request.call_count, 8)
        self.sleep.assert_not_called()

    def test_duplicate_json_fields_cannot_mask_an_unsuccessful_check(self):
        raw = json.dumps(packet(run_record())).replace(
            '"conclusion":', '"conclusion":"failure","conclusion":')
        self.respond.return_value = reply(raw.encode())
        with self.assertRaisesRegex(verify.VerifyError, "重复字段"):
            verify.wait_for_verify(SHA)
        self.sleep.assert_not_called()

    def test_temporary_failures_back_off_and_recover(self):
        self.respond.side_effect = [TimeoutError(), reply(status=503), http.client.IncompleteRead(b""),
                                    reply(packet(run_record()))]
        self.assertEqual(verify.wait_for_verify(SHA), 1)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [70, 140, 280])
        self.assertEqual(self.connection.close.call_count, 4)

    def test_tls_protocol_and_persistent_failures_do_not_pass(self):
        for error in (ssl.SSLError(), http.client.BadStatusLine("invalid")):
            self.respond.side_effect = error
            with self.assertRaises(verify.VerifyError):
                verify.wait_for_verify(SHA)
        self.sleep.assert_not_called()
        self.respond.side_effect = ConnectionResetError()
        with self.assertRaisesRegex(verify.VerifyError, "连续四次"):
            verify.wait_for_verify(SHA)
        self.assertEqual(self.sleep.call_count, 3)

    def test_missing_check_times_out_with_bounded_anonymous_budget(self):
        self.respond.return_value = reply(packet())
        with self.assertRaisesRegex(verify.VerifyError, "超时"):
            verify.wait_for_verify(SHA)
        self.assertEqual(self.clock, 45 * 60)
        self.assertEqual(self.respond.call_count, 39)
