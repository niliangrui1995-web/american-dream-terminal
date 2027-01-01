"""Endpoint limits must rotate within a security class without displacing the other class."""

from collections import Counter
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_review
import daily_store as store
from daily_sources import Feeds
from daily_update import DailyUpdater, metadata, remember
from market_sessions import session_close
import security_master as ids
from test_close_review import DelayedFeed
import test_daily_recovery as recovery
import test_feed_budget as budget
from test_tencent_daily import packet, ROW
from test_updates import make_bar, utc


class FeedFairness(unittest.TestCase):
    def setUp(self):
        self.case = budget.FeedBudget()
        self.addCleanup(self.case.doCleanups)

    def fixture(self, size, *, unsupported=False):
        f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        company = [f"s:Z{i:04}" for i in range(size)]
        other = [f"s:A{i:04}" for i in range(size)]
        directory = {key: dict(name="Test " + key[2:], exchange_code="Q", category="preferred")
                     for key in other}
        for i, key in enumerate(company):
            directory[key] = dict(name="Zinc " + key[2:], exchange_code="Q",
                                  category="equity_candidate" if i % 2 == 0 else "other")
        if unsupported:
            directory["s:AAA.U"] = dict(name="Unsupported", exchange_code="Q", category="other")
        f.day = f.job.identity_day = "2026-12-31"
        f.close = session_close(f.day)
        f.now = f.close + timedelta(hours=9)
        f.job.identities = ids.observe(f.path, f.day, directory)
        f.job.directory = directory
        f.job.universe = {"s": set(directory), "i": set()}
        return f, company, other

    def test_daily_limits_rotate_both_classes_and_both_cursors_across_restarts(self):
        for status, run in ((429, 1), (503, 3)):
            with self.subTest(status=status):
                f, company, other = self.fixture(2 * run)
                f.plan().record(f.job.universe["s"], "quote", "absent", 3600)
                sent = []
                for _ in range(4):
                    feed = self.case.feed(b"")
                    feed.client.get.side_effect = lambda *a, **kw: budget.response(b"", status)
                    with self.assertLogs("daily", "WARNING"):
                        f.plan().stock_history(feed, f.day)
                    self.assertEqual(feed.attempts, run)
                    sent.extend("s:" + call.args[0].split("param=us")[1].split(".")[0]
                                for call in feed.client.get.call_args_list)
                    f.now += timedelta(hours=1)
                self.assertEqual(sent, company[:run] + other[:run] + company[run:] + other[run:])
                self.assertFalse(any(s == "daily" for _, s in f.plan().checked))

    def test_quote_limits_keep_whole_batches_without_resetting_the_other_cursor(self):
        f, company, other = self.fixture(150)
        sent = []
        for _ in range(4):
            feed = self.case.feed(b"")
            feed.client.get.side_effect = [budget.response(b"", 429)]
            with self.assertLogs("daily", "WARNING"):
                f.plan().stocks(feed, f.day)
            feed.client.get.assert_called_once()
            batch = feed.client.get.call_args.args[0].split("q=")[1].split(",")
            self.assertEqual(len(batch), 75)
            sent.extend("s:" + name[2:] for name in batch)
            f.now += timedelta(hours=1)
        self.assertEqual(sent, other[:75] + company[:75] + other[75:] + company[75:])
        self.assertFalse(any(s == "quote" for _, s in f.plan().checked))

    def test_cooldown_without_a_request_does_not_advance_or_reset_a_turn(self):
        f, company, other = self.fixture(2)
        f.plan().record(f.job.universe["s"], "quote", "absent", 3600)
        limited = budget.response(b"", 429)
        limited.headers["Retry-After"] = "7200"

        def attempt(reply, checkpoint):
            stop = Mock()
            stop.is_set.return_value = stop.wait.return_value = False
            client = Feeds(stop, f.path.parent / "incoming")
            self.addCleanup(client.close)
            client.client.get = Mock(side_effect=[reply] if reply is not None else [])
            with patch("daily_sources.time.time", return_value=f.now.timestamp()):
                f.plan(checkpoint=checkpoint).stock_history(client, f.day)
            return client.client.get

        with self.assertLogs("daily", "WARNING"):
            self.assertIn(company[0][2:], attempt(limited, False).call_args.args[0])
        cursors = dict(f.db.execute("SELECT name,value FROM metadata WHERE name LIKE 'resume:%'"))
        f.now += timedelta(minutes=30)
        attempt(None, True).assert_not_called()
        self.assertEqual(dict(f.db.execute("SELECT name,value FROM metadata WHERE name LIKE 'resume:%'")), cursors)
        f.now += timedelta(hours=2)
        with self.assertLogs("daily", "WARNING"):
            self.assertIn(other[0][2:], attempt(budget.response(b"", 429), False).call_args.args[0])

    def test_unsupported_security_is_not_the_first_sent_request(self):
        f, company, other = self.fixture(2, unsupported=True)
        p = f.plan()
        p.record(p.missing, "quote", "absent", 3600)
        p.record(company, "daily", "absent", 1800)
        for expected in (other[0], company[0]):
            feed = self.case.feed(b"")
            feed.client.get.side_effect = [budget.response(b"", 429)]
            with self.assertLogs("daily", "WARNING"):
                f.plan().stock_history(feed, f.day)
            self.assertEqual(feed.attempts, 1)
            self.assertIn(expected[2:], feed.client.get.call_args.args[0])
            f.now += timedelta(minutes=30)

    def test_single_legacy_cursor_and_ineligible_receipts_are_scoped_to_their_day(self):
        f, company, other = self.fixture(3)
        p = f.plan()
        p.record(p.missing, "quote", "absent", 3600)
        p.record([company[0]], "daily", "absent", 7 * 86400)
        p.feed_problem([company[0], company[1], *other], "daily", "blocked")
        p.feed_problem([company[2]], "daily", "failed")
        remember(f.db, "resume:daily:" + f.day, other[1])
        remember(f.db, "resume:daily:2026-12-30:turn", "other")
        remember(f.db, "resume:quote:" + f.day + ":turn", "other")
        regular = f.plan()
        self.assertEqual(regular.request_order(regular.want("daily"), "daily"),
                         company[1:] + other[1:] + other[:1])
        checkpoint = f.plan(checkpoint=True)
        self.assertEqual(checkpoint.request_order(checkpoint.want("daily"), "daily"),
                         company + other[1:] + other[:1])
        self.assertEqual(regular.checked[company[0], "daily"], p.checked[company[0], "daily"])

    def test_limit_on_last_request_still_yields_the_next_turn(self):
        f, company, other = self.fixture(1)
        f.now = utc("2027-01-04T13:30")
        p = f.plan(checkpoint=True, finalizing=True)
        p.record(p.missing, "quote", "absent", 3600)
        first = self.case.feed(b"")
        first.client.get.side_effect = [budget.response(b'{"code":0,"data":{}}'), budget.response(b"", 429)]
        with self.assertLogs("daily", "WARNING"):
            p.stock_history(first, f.day)
        self.assertEqual(first.attempts, 2)
        self.assertEqual(p.checked[company[0], "daily"], ("absent", p.stamp + 1800))
        self.assertEqual(p.checked[other[0], "daily_problem"][0], "failed")
        f.now += timedelta(minutes=30)
        second = self.case.feed(b"")
        second.client.get.side_effect = [budget.response(b"", 429)]
        with self.assertLogs("daily", "WARNING"):
            f.plan(finalizing=True).stock_history(second, f.day)
        self.assertIn(other[0][2:], second.client.get.call_args.args[0])

    def test_holiday_checkpoint_recovers_a_company_after_partial_quote_and_daily_outages(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        path = root / "updates/daily.sqlite3"
        db = self.enterContext(store.connect(path, write=True))
        base, day, company = "2026-12-30", "2026-12-31", "s:ZZZZ"
        # A partial daily recovery fills 30 of the failed quote targets and
        # 75 of the blocked ones. One normal issuer is still owed a real retry.
        directory = {f"s:A{i:04}": dict(name=f"Issuer {i}", exchange_code="Q",
                                         category="equity_candidate" if i < 30 or 300 <= i < 375 else "preferred")
                     for i in range(583)}
        for key, issuer in (("s:AAPL", "Apple Inc."), (company, "Zinc Incorporated")):
            directory[key] = dict(name=issuer, category="equity_candidate", exchange_code="Q")
        for edition in (base, day):
            book = ids.observe(path, edition, directory)
        snapshot = SimpleNamespace(dbfile=path, data_dir=root, baseline={"i": base, "s": base},
                                   original={k: dict(last=base) for k in directory})
        remember(db, "directory_day", day)
        with db:
            db.executemany("INSERT INTO runs VALUES(?,?,?,?,?,?)",
                           [(base, 9, 0, None, "", 0), (day, 5, 0, 1, "", 0)])
            store.append(db, day, [make_bar("s:AAPL", day)], {"s:AAPL"}, book=book)
        close_review.save(db, day, dict(step=2))
        market = DelayedFeed(root)
        market.market_ready = True

        def run(at, *, initial=False, healthy=False):
            quotes, dailies = [], []

            def reply(url, **kwargs):
                if "/q=us" in url:
                    quotes.append(url.split("q=")[1].split(","))
                    if initial:
                        return budget.response(b"busy") if len(quotes) == 1 else budget.response(b"", 503)
                    return budget.response(b'v_pv_none_match=""')
                code = url.split("param=us")[1].split(",")[0]
                key = "s:" + code.split(".")[0]
                dailies.append(key)
                if len(dailies) > (105 if initial else int(healthy)):
                    return budget.response(b"", 429)
                row = packet(code, directory[key]["name"], day=[[day, *ROW[1:]]])
                return budget.response(budget.daily(row, code))

            client = self.case.feed(b"")
            client.cache = market.cache
            client.client.get.side_effect = reply
            client.stocks = market.stocks
            client.history = Mock(return_value=[])
            client.halt_feed = client.consolidated = Mock(return_value=b"")
            client.market_expansion = Mock(return_value=("", "", []))
            job = DailyUpdater(snapshot, lambda: None, directory=directory, feeds=lambda *_: client)
            with self.assertLogs("daily", "WARNING"):
                self.assertTrue(job.run(utc(at)))
            client.history.assert_not_called()
            self.assertEqual(job.status()["day"], day)
            return job, quotes, dailies

        job, _, sent = run("2027-01-01T02:07", initial=True)
        self.assertEqual(sent[-1], company)
        self.assertEqual(Counter(r[0] for r in db.execute(
            "SELECT result FROM checked WHERE day=? AND source='quote_problem'", (day,))),
            {"failed": 270, "blocked": 209})
        self.assertEqual(json.loads(metadata(db, "quote_problems:" + day))["targets"], 584)
        for at, key in (("01T06:00", company), ("02T06:00", "s:A0030"), ("03T06:00", company),
                        ("04T06:00", "s:A0031"), ("04T13:30", company), ("04T14:00", "s:A0032")):
            now = "2027-01-" + at
            self.assertEqual(job.next_tick, utc(now).timestamp())
            job, quotes, sent = run(now)
            self.assertEqual(sent, [key])
            self.assertEqual(job.status()["review"]["market"], "ready")
            if at == "01T06:00":
                self.assertIn("usZZZZ", quotes[0])
            if at == "04T13:30":
                self.assertEqual(job.status()["step"], 4)
        self.assertEqual(job.next_tick, utc("2027-01-04T14:30").timestamp())
        job, _, sent = run("2027-01-04T14:30", healthy=True)
        self.assertEqual(sent, [company, "s:A0033"])
        self.assertNotIn(company, job.status()["missingSymbols"])
        self.assertEqual(len(store.read_rows(company, path=path)), 1)
        self.assertEqual(job.next_tick, utc("2027-01-04T21:30").timestamp())
