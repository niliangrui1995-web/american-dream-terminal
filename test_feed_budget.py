"""Offline tests for per-pass structural failures, independent of bar eligibility."""
from datetime import timedelta
from io import BytesIO
import json
import unittest
from unittest.mock import Mock

import requests

from daily_sources import Feeds, Unavailable
import daily_store as store
from market_sessions import session_close
from screen_data import save_json
import security_master as ids
import test_daily_recovery as recovery
from test_tencent_daily import DAY, ROW, listing, packet


def daily(body, code="CAE.OQ"):
    return json.dumps({"code": 0, "data": {"us" + code: body}}).encode()


def response(body, status=200):
    result = requests.Response()
    result.status_code = status
    result.raw = BytesIO(body)
    return result


class FeedBudget(unittest.TestCase):
    def feed(self, body):
        stop = Mock()
        stop.wait.return_value = stop.is_set.return_value = False
        feed = Feeds(stop, ".")
        self.addCleanup(feed.close)
        feed.client.get = Mock(side_effect=lambda *_a, **_k: response(body))
        return feed

    def test_repeated_rejections_and_mixed_failures_stop_before_the_next_request(self):
        for body in (b"", b"<html>unavailable</html>", b'{"code":-1,"data":{}}',
                     b'{"code":0}', b"not json", None):
            with self.subTest(body=body):
                feed = self.feed(body)
                if body is None:
                    feed.client.get.side_effect = [response(b) for b in (b"<html/>", b"{}", b"", b"?") * 3]
                for n in range(12):
                    with self.assertRaises(Unavailable):
                        feed.kline(f"s:ST{n}", DAY, "Q")
                self.assertEqual(feed.attempts, 8)
                self.assertEqual(feed.client.get.call_count, 8)

    def test_a_valid_envelope_resets_the_budget_even_without_a_usable_bar(self):
        feed = self.feed(b"")
        for body in (b'{"code":0,"data":{}}', daily(packet(day=[])), daily(packet(qfqday=[ROW])),
                     daily(packet(day=[[DAY, 0, 0, 0, 0, 0]])), daily(packet(day=[ROW, ROW])),
                     daily(packet(label="Different name", day=[ROW]))):
            feed.client.get.side_effect = [response(b"{}") for _ in range(7)] + [response(body)]
            for n in range(7):
                with self.assertRaises(Unavailable):
                    feed.kline(f"s:BAD{n}", DAY, "Q")
            self.assertEqual(feed.kline("s:CAE", DAY, "Q", issue=listing()), [])
        feed.client.get.side_effect = [response(daily(packet(day=[ROW])))]
        self.assertEqual(feed.kline("s:CAE", DAY, "Q", issue=listing())[0].volume, 113)

    def test_market_raw_endpoint_and_new_pass_are_independent(self):
        feed = self.feed(b"{}")
        for n in range(10):
            with self.assertRaises(Unavailable):
                feed.kline(f"s:BAD{n}", DAY, "Q")
        other = daily(packet("EX.N", day=[ROW]), "EX.N")
        good = daily(packet(day=[ROW]))
        feed.client.get.side_effect = [response(other), response(good), response(b'v_pv_none_match=""')]
        self.assertEqual(feed.kline("s:EX", DAY, "N")[0].close, 11)
        self.assertEqual(feed.kline("s:CAE", DAY, "Q", raw=True)[0].close, 11)
        self.assertEqual(feed.quotes({"s:CAE": listing()}, session_close(DAY)), ([], set()))
        self.assertEqual(feed.attempts, 11)
        self.assertEqual(self.feed(good).kline("s:CAE", DAY, "Q")[0].close, 11)

    def test_closing_batches_do_not_count_individual_rejections_or_no_matches(self):
        feed = self.feed(b"")
        close = session_close(DAY)
        book = {"s:CAE": listing()}
        for reply in (b'v_pv_none_match=""', b'v_usCAE="partial"', b'v_usCAE="";'):
            feed.client.get.side_effect = [response(b"blocked") for _ in range(7)] + [response(reply)]
            for _ in range(7):
                with self.assertRaises(Unavailable):
                    feed.quotes(book, close)
            self.assertEqual(feed.quotes(book, close), ([], set()))
        feed.client.get.side_effect = [response(b"<html/>") for _ in range(10)]
        for _ in range(10):
            with self.assertRaises(Unavailable):
                feed.quotes(book, close)
        self.assertEqual(feed.attempts, 32)
        self.assertEqual(len(feed.closing_batches), 3)
        feed.client.get.side_effect = [response(b'v_pv_none_match=""'), response(daily(packet(day=[ROW])))]
        other = {"s:EX": listing("EX", venue="N")}
        self.assertEqual(feed.quotes(other, close), ([], set()))
        self.assertEqual(feed.kline("s:CAE", DAY, "Q")[0].close, 11)

    def test_existing_http_guards_remain_stricter(self):
        for status, count in ((429, 1), (403, 1), (503, 3)):
            with self.subTest(status=status):
                feed = self.feed(b"")
                feed.client.get.side_effect = [response(b"", status) for _ in range(12)]
                for _ in range(12):
                    with self.assertRaises(Unavailable):
                        feed.kline("s:CAE", DAY, "Q")
                self.assertEqual(feed.attempts, count)
                self.assertIn("腾讯日线", feed.blocked)
                self.assertEqual(feed.bad_responses["腾讯日线", "Q"], count)

    def universe(self, count, *, other=False, mixed=False, preferred=False, venue_run=1):
        f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.day = "2026-12-29"
        f.close = session_close(f.day)
        f.now = f.close + timedelta(hours=9)
        names = {f"s:Q{i:04}": dict(name=f"Test Company {i}", exchange_code="N" if mixed and i // venue_run % 2 else "Q",
                                    category="equity_candidate")
                 for i in range(count)}
        if other:
            names["s:ZZNY"] = dict(name="Other Inc.", exchange_code="N", category="equity_candidate")
        if preferred:
            names["s:APREF"] = dict(name="Test Preferred", exchange_code="Q", category="preferred")
        f.job.identities = ids.observe(f.path, f.day, names)
        f.job.identity_day = f.day
        f.job.directory = names
        f.job.universe = {"s": set(names), "i": set()}
        return f

    def test_consumed_daily_requests_and_deferred_keys_preserve_timers_and_committed_bars(self):
        f = self.universe(20, other=True)
        plan = f.plan(checkpoint=True)
        plan.record(plan.missing, "quote", "absent", 3600)
        plan.record(["s:Q0011"], "daily", "mismatch", 3600)
        plan.record(["s:Q0012"], "daily", "absent", 7 * 86400)
        plan.record(["s:Q0013"], "quote", "empty", 7 * 86400)
        old = dict(plan.checked)
        calls = []

        def packet_for(url, **_):
            code = url.split("param=us")[1].split(",")[0]
            key = "s:" + code.split(".")[0]
            calls.append(key)
            if "s:Q0001" <= key <= "s:Q0008":
                return response(b'{"code":-1,"data":{}}')
            row = [f.day, *ROW[1:]]
            return response(daily(packet(code, f.job.directory[key]["name"], day=[row]), code))

        feed = self.feed(b"")
        feed.client.get.side_effect = packet_for
        with self.assertLogs("daily", "WARNING"):
            plan.stock_history(feed, f.day)
        self.assertEqual(calls, [f"s:Q{n:04}" for n in range(9)] + ["s:ZZNY"])
        self.assertEqual(plan.added, 2)
        records = f.plan().checked
        self.assertEqual(records["s:Q0008", "daily_problem"][0], "failed")
        self.assertEqual(records["s:Q0009", "daily_problem"][0], "blocked")
        self.assertNotIn(("s:Q0009", "daily"), records)
        self.assertNotIn(("s:Q0013", "daily_problem"), records)
        for k in (("s:Q0011", "daily"), ("s:Q0012", "daily"),
                  ("s:Q0013", "quote"), ("s:Q0013", "quote_sid")):
            self.assertEqual(records[k], old[k])
        calls.clear()
        fresh = self.feed(b"")
        fresh.client.get.side_effect = packet_for
        with self.assertLogs("daily", "WARNING"):
            f.plan().stock_history(fresh, f.day)
        self.assertEqual(calls[0], "s:Q0009")
        self.assertNotIn("s:Q0011", calls)
        self.assertNotIn("s:Q0012", calls)
        self.assertNotIn("s:Q0013", calls)
        for key in ("s:Q0000", "s:Q0009", "s:Q0019", "s:ZZNY"):
            self.assertEqual(len(store.read_rows(key, path=f.path)), 1)
            self.assertNotIn((key, "daily_problem"), f.plan().checked)

    def test_closing_batches_resume_at_an_untried_code_and_accept_normal_empty_replies(self):
        f = self.universe(700)
        feed = self.feed(b"server busy")
        with self.assertLogs("daily", "WARNING"):
            f.plan().stocks(feed, f.day)
        self.assertEqual(feed.attempts, 8)
        receipts = f.plan().checked
        self.assertEqual(receipts["s:Q0599", "quote_problem"][0], "failed")
        self.assertEqual(receipts["s:Q0600", "quote_problem"][0], "blocked")
        self.assertFalse(any(source == "quote" for _, source in receipts))
        healthy = self.feed(b'v_pv_none_match=""')
        f.plan().stocks(healthy, f.day)
        self.assertEqual(healthy.attempts, 10)
        self.assertIn("/q=usQ0600,", healthy.client.get.call_args_list[0].args[0])
        self.assertEqual({(src, value) for (_, src), (value, _) in f.plan().checked.items()},
                         {("quote", "absent")})

    def test_sustained_outage_moves_through_every_venue_without_new_absence_receipts(self):
        f = self.universe(48, mixed=True)
        f.plan().record(f.job.universe["s"], "quote", "absent", 3600)
        requests_sent = set()
        for _ in range(3):
            feed = self.feed(b"<html/>")
            with self.assertLogs("daily", "WARNING"):
                f.plan().stock_history(feed, f.day)
            self.assertEqual(feed.attempts, 16)
            requests_sent.update(call.args[0] for call in feed.client.get.call_args_list)
        self.assertEqual(len(requests_sent), 48)
        self.assertFalse(any(src == "daily" for _, src in f.plan().checked))

    def test_endpoint_backoff_rotates_through_other_venues_across_restarts(self):
        # A failed Q prefix blocks N too. Replacing Q's old failure with
        # "blocked" on the next pass must not send us straight back to Q.
        for status, run in ((429, 1), (503, 3)):
            with self.subTest(status=status):
                f = self.universe(18, mixed=True, venue_run=run)
                f.plan().record(f.job.universe["s"], "quote", "absent", 3600)
                calls = []

                def packet_for(url, *, f=f, calls=calls, run=run, status=status, **_):
                    code = url.split("param=us")[1].split(",")[0]
                    key = "s:" + code.split(".")[0]
                    calls.append(key)
                    if int(key[3:]) < 2 * run:
                        return response(b"", status)
                    return response(daily(packet(code, f.job.directory[key]["name"],
                                                 day=[[f.day, *ROW[1:]]]), code))

                for n in range(3):
                    feed = self.feed(b"")
                    feed.client.get.side_effect = packet_for
                    with self.assertLogs("daily", "WARNING"):
                        f.plan().stock_history(feed, f.day)
                    self.assertIn("腾讯日线", feed.blocked)
                    if n < 2:
                        self.assertEqual(feed.attempts, run)
                    f.now += timedelta(minutes=31)
                self.assertEqual(calls[:18], sorted(f.job.universe["s"]))
                self.assertEqual(len(f.job.gaps(f.db, f.day)), 2 * run)

    def test_blocked_quote_groups_keep_their_place_after_another_market_fails(self):
        f = self.universe(300, mixed=True, venue_run=75)
        first = []
        for _ in range(3):
            feed = self.feed(b"")
            feed.client.get.side_effect = lambda url, **_: (
                response(b"", 403) if url.split("/q=us")[1][:5] in ("Q0000", "Q0075")
                else response(b'v_pv_none_match=""'))
            with self.assertLogs("daily", "WARNING"):
                f.plan().stocks(feed, f.day)
            first.append(feed.client.get.call_args_list[0].args[0].split("/q=us")[1][:5])
            f.now += timedelta(minutes=31)
        self.assertEqual(first, ["Q0000", "Q0075", "Q0150"])
        self.assertEqual(f.plan().checked["s:Q0299", "quote"][0], "absent")
        self.assertNotIn(("s:Q0000", "quote"), f.plan().checked)

    def test_preblocked_endpoint_cannot_retire_a_different_days_retry(self):
        f = self.universe(12)
        plan = f.plan()
        plan.missing.intersection_update({"s:Q0003"})
        feed = self.feed(b"")
        feed.client.get.side_effect = [response(b"", 429)]
        with self.assertRaises(Unavailable):
            feed.kline("s:Q0000", "2026-12-30", "Q")
        plan.failed = Mock()
        plan.stock_history(feed, "2026-12-30")
        plan.finish()
        plan.failed.assert_not_called()
        self.assertEqual(feed.attempts, 1)
        self.assertNotIn(("s:Q0003", "daily"), f.plan().checked)
        self.assertEqual(f.plan().checked["s:Q0003", "daily_problem"][0], "blocked")
        self.assertIsNotNone(f.db.execute("SELECT retry FROM runs WHERE day=?", (f.day,)).fetchone()[0])

    def test_one_historical_slot_can_serve_another_venue_without_spending_twice(self):
        f = self.universe(2, mixed=True)
        quotes = {k[2:]: dict(asof=f.day, price=11, volume=113, time=f.day+" 16:01:00",
                              source="tencent_us", securityId=issue.sid)
                  for k, issue in f.job.identities.items() if k in f.job.universe["s"]}
        save_json(f.root / "screening/closing_quotes" / (f.day + ".json"), quotes)
        plan = f.plan()
        for source in ("quote", "daily"):
            plan.record(plan.missing, source, "absent", 1800)
        with f.db:
            f.db.execute("INSERT INTO runs VALUES(?,10,0,NULL,'',0)", (f.day,))
        latest = "2026-12-30"
        f.job.identities = ids.observe(f.path, latest, f.job.directory)
        f.job.identity_day = latest
        now = session_close(latest) + timedelta(hours=1)
        feed = self.feed(b"{}")
        for i in range(8):
            with self.assertRaises(Unavailable):
                feed.kline(f"s:Q{i:04}", latest, "Q")
        row = packet("Q0001.N", "Test Company 1", day=[[f.day, *ROW[1:]]])
        feed.client.get.side_effect = [response(daily(row, "Q0001.N"))]
        retry = f.job.retry_daily(f.db, feed, {f.day: f.close}, latest, now, session_close("2026-12-31"))
        self.assertEqual(feed.attempts, 9)
        self.assertIn("Q0001.N", feed.client.get.call_args.args[0])
        self.assertEqual(len(store.read_rows("s:Q0001", path=f.path)), 1)
        self.assertEqual(f.plan().checked, {key: value for key, value in plan.checked.items()
                                           if key[0] == "s:Q0000"})
        self.assertEqual(retry, int(now.timestamp()) + 1800)

    def test_a_persistently_bad_priority_prefix_does_not_starve_the_venue(self):
        f = self.universe(8, preferred=True)
        f.plan().record(f.job.universe["s"], "quote", "absent", 3600)
        first = self.feed(b"{}")
        with self.assertLogs("daily", "WARNING"):
            f.plan().stock_history(first, f.day)
        self.assertIn("param=usQ0000.OQ", first.client.get.call_args_list[0].args[0])
        self.assertEqual(f.plan().checked["s:APREF", "daily_problem"][0], "blocked")
        second = self.feed(b"")
        second.client.get.side_effect = lambda url, **_: response(
            b'{"code":0,"data":{}}' if "usAPREF.OQ" in url else b"{}")
        with self.assertLogs("daily", "WARNING"):
            f.plan().stock_history(second, f.day)
        self.assertIn("param=usAPREF.OQ", second.client.get.call_args_list[0].args[0])
        self.assertEqual(second.attempts, 9)
        self.assertEqual(f.plan().checked["s:APREF", "daily"][0], "absent")

    def test_already_deferred_endpoint_does_not_spend_the_late_retry(self):
        f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.write_close()
        f.now = f.close + timedelta(hours=7)
        plan = f.plan()
        for src in ("quote", "daily"):
            plan.record([f.key], src, "absent", 3600)
        old = dict(plan.checked)
        feed = self.feed(b"{}")
        for i in range(8):
            with self.assertRaises(Unavailable):
                feed.kline(f"s:Q{i:04}", f.day, "Q")
        plan.failed = Mock()
        plan.stock_history(feed, f.day, late_only=True)
        self.assertEqual(feed.attempts, 8)
        plan.failed.assert_not_called()
        self.assertEqual(plan.issues, {"个股日线"})
        self.assertEqual(f.plan().checked, {**old, (f.key, "daily_problem"): ("blocked", plan.stamp)})
        self.assertIn(f.key, f.plan().late_candidates(f.day))

    def test_healthy_dailies_keep_running_after_closing_outage_and_many_empty_series(self):
        f = self.universe(20)
        feed = self.feed(b"{}")
        for i in range(8):
            key = f"s:Q{i:04}"
            with self.assertRaises(Unavailable):
                feed.quotes({key: f.job.identities[key]}, f.close)
        plan = f.plan()
        plan.failed = Mock()
        plan.stocks(feed, f.day)
        plan.failed.assert_not_called()
        self.assertEqual(feed.attempts, 8)
        self.assertEqual(plan.issues, {"收盘报价"})
        self.assertNotIn(("s:Q0019", "quote"), plan.checked)

        def individual(url, **_):
            code = url.split("param=us")[1].split(",")[0]
            label = f.job.directory["s:" + code.split(".")[0]]["name"]
            rows = [[f.day, *ROW[1:]]] if code == "Q0019.OQ" else []
            return response(daily(packet(code, label, day=rows), code))

        feed.client.get.side_effect = individual
        plan.stock_history(feed, f.day)
        self.assertEqual(feed.attempts, 28)
        self.assertEqual(plan.added, 1)
        records = f.plan().checked
        self.assertFalse(any(k == "s:Q0019" or src == "daily_problem" for k, src in records))
        for i in range(19):
            key = f"s:Q{i:04}"
            self.assertEqual(records[key, "daily"][0], "absent")
            self.assertEqual(records[key, "quote_problem"][0], "blocked")
