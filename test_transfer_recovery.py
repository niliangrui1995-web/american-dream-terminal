"""Restore a pre-transfer session only under the original listing and venue."""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_review
from daily_sources import Feeds
import daily_store as store
from daily_update import DailyUpdater, SessionPlan, remember
import market_recovery
from market_sessions import session_close
import screen_data
import security_master as ids
from test_listing_continuity import BASE, MON, TUE, WED, record
from test_tencent_daily import packet


KEY, THU = "s:LGCY", "2026-12-31"
OLD = "Legacy Education Inc. Common Stock"
NEW = "Legacy Education Inc. - Common Stock"


class TransferRecovery(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(self.path, write=True))
        self.root = root / "screening"
        self.close = session_close(WED)
        self.now = session_close(THU) + timedelta(hours=2)
        old, new = {KEY: record(KEY, OLD, "A")}, {KEY: record(KEY, NEW, "Q")}
        for day in (BASE, MON, TUE, WED):
            self.old = ids.observe(self.path, day, old)[KEY]
        ids.observe(self.path, THU, new)
        snap = SimpleNamespace(dbfile=self.path, original={KEY: {"last": BASE}},
                               baseline={"s": BASE, "i": BASE}, data_dir=root)
        self.job = DailyUpdater(snap, lambda: None, directory=new)
        issue = self.job.identities[KEY]
        self.assertEqual((issue.status, issue.exchange_code, issue.sid), ("", "Q", self.old.sid))
        self.feed = Feeds(Event(), self.path.parent / "incoming")
        self.addCleanup(self.feed.close)
        self.bar = store.DailyBar(KEY, WED, 10, 12, 9, 11, 113, "marketparquet")
        self.trade = dict(time=WED + " 16:00:01", asof=WED, price=11, volume=113,
                          source="tencent_us", securityId=issue.sid)
        screen_data.save_json(self.root / "closing_quotes" / (WED + ".json"), {"LGCY": self.trade})
        self.reply()

    def reply(self, suffix="AM", volume=113, day=WED):
        code = "LGCY." + suffix
        body = packet(code, "Legacy Education Inc.", day=[[day, 10, 11, 12, 9, volume]])
        self.feed.get = Mock(return_value=(json.dumps({"code": 0, "data": {"us" + code: body}}).encode(), {}))

    def plan(self):
        return SessionPlan(self.job, self.db, WED, self.close, self.now, None)

    def dates(self, version=None):
        return close_review.missing_trade_dates(
            self.path, self.root, self.job.identities, BASE, THU, {}, version=version)

    def test_original_quote_blocks_comparison_until_exact_bar_arrives(self):
        self.assertEqual(self.dates(), {KEY: [WED]})
        self.assertTrue(self.job.past_checks(self.db, WED, [KEY]))
        self.assertTrue(self.job.past_checks(self.db, WED, [KEY], stopped=True))
        self.plan().stock_history(self.feed, THU)
        self.feed.get.assert_called_once()
        self.assertIn("param=usLGCY.AM,day," + WED, self.feed.get.call_args.args[1])
        self.assertEqual(store.read_rows(KEY, path=self.path), [(WED, 10, 12, 9, 11, 113, "tencent")])
        self.assertFalse(self.dates())
        self.assertEqual(self.dates(version=0), {KEY: [WED]})
        self.assertEqual(self.job.identities[KEY].exchange_code, "Q")

    def test_new_venue_bar_cannot_resolve_yesterdays_trade(self):
        self.reply(suffix="OQ", day=THU)
        plan = SessionPlan(self.job, self.db, THU, session_close(THU), self.now, None)
        plan.record([KEY], "quote", "absent", 0)
        plan.stock_history(self.feed, THU)
        self.assertIn("param=usLGCY.OQ,day," + THU, self.feed.get.call_args.args[1])
        self.assertEqual(store.read_rows(KEY, path=self.path), [(THU, 10, 12, 9, 11, 113, "tencent")])
        self.assertEqual(self.dates(), {KEY: [WED]})

    def test_stopped_session_charges_its_own_venue_and_does_not_wake_again(self):
        plan = self.plan()
        for source in ("quote", "daily"):
            plan.record([KEY], source, "absent", 0)
        with self.db:
            self.db.execute("INSERT INTO runs VALUES(?,10,0,NULL,'',0)", (WED,))

        def retry():
            return self.job.retry_daily(self.db, self.feed, {WED: self.close}, THU, self.now,
                                        session_close("2027-01-04"))

        with patch.object(self.feed, "batch_deferred", side_effect=lambda _, venue: venue == "A") as deferred:
            self.assertEqual(retry(), int(self.now.timestamp()) + 1800)
            deferred.assert_called_once_with("腾讯日线", "A")
            self.feed.get.assert_not_called()
        self.assertIsNone(retry())
        self.assertIsNone(retry())
        self.feed.get.assert_called_once()
        self.assertNotIn(KEY, self.job.gaps(self.db, WED))

    def test_market_and_fallback_recheck_original_price_and_quantity(self):
        bar = replace(self.bar, source="market_history")
        self.assertTrue(self.job.history_matches(self.db, self.feed, KEY, WED, [bar]))
        for fields in (dict(volume=114), dict(close=10), dict(day=THU)):
            with self.subTest(fields=fields):
                self.assertFalse(self.job.history_matches(self.db, self.feed, KEY, WED, [replace(bar, **fields)]))
                self.assertFalse(market_recovery.save_primary(self.plan(), [replace(self.bar, **fields)], THU))
        self.assertEqual(market_recovery.save_primary(self.plan(), [self.bar], THU), 1)
        self.assertFalse(self.dates())

    def test_old_day_cannot_take_todays_market_or_disagreeing_volume(self):
        for suffix, volume in (("OQ", 113), ("AM", 114)):
            with self.subTest(suffix=suffix):
                self.reply(suffix=suffix, volume=volume)
                with self.db:
                    self.db.execute("DELETE FROM checked WHERE day=?", (WED,))
                self.plan().stock_history(self.feed, THU)
                self.feed.get.assert_called_once()
                self.assertIn("param=usLGCY.AM,day,", self.feed.get.call_args.args[1])
                self.assertIn(KEY, self.job.gaps(self.db, WED))

    def test_exact_edition_is_required_even_with_a_previously_checked_transfer(self):
        # A restored directory may lose one date after the master was loaded.
        with closing(sqlite3.connect(ids.path_for(self.path))) as master, master:
            master.execute("DELETE FROM editions WHERE day=?", (WED,))
            master.execute("DELETE FROM observations WHERE day=?", (WED,))
        self.assertFalse(self.dates())
        self.assertFalse(self.job.past_checks(self.db, WED, [KEY]))
        self.assertFalse(market_recovery.save_primary(self.plan(), [self.bar], THU))
        self.plan().stock_history(self.feed, THU)
        self.feed.get.assert_not_called()
        # On restart the transfer is no longer provable. A skipped day
        # between known, different venues cannot use the new suffix either.
        self.job.identity_day, self.job.identities = ids.directory(self.path)
        self.reply(suffix="OQ")
        self.plan().stock_history(self.feed, THU)
        self.feed.get.assert_not_called()
        self.assertIn(KEY, self.job.gaps(self.db, WED))
        with closing(sqlite3.connect(ids.path_for(self.path))) as master, master:
            master.execute("DELETE FROM editions WHERE day<?", (WED,))
            master.execute("DELETE FROM observations WHERE day<?", (WED,))
        self.job.identity_day, self.job.identities = ids.directory(self.path)
        self.plan().stock_history(self.feed, THU)
        self.feed.get.assert_not_called()

    def test_wrong_dated_observation_or_missing_provenance_cannot_bridge(self):
        original = self.job.identities[KEY]
        for changes in (dict(market_transfer=None), dict(cik=1), dict(sid="retired")):
            with self.subTest(changes=changes), patch.dict(self.job.identities, {KEY: replace(original, **changes)}):
                self.assertFalse(self.dates())
                self.assertFalse(self.job.past_checks(self.db, WED, [KEY]))
                self.assertFalse(market_recovery.save_primary(self.plan(), [self.bar], THU))
        with closing(sqlite3.connect(ids.path_for(self.path))) as master, master:
            master.execute("UPDATE observations SET observed_exchange=NULL WHERE day=? AND ticker=?", (WED, KEY))
        self.assertFalse(self.dates())
        with closing(sqlite3.connect(ids.path_for(self.path))) as master, master:
            master.execute("UPDATE observations SET observed_exchange='A',observed_name=? WHERE day=? AND ticker=?",
                           (OLD + " Class B", WED, KEY))
        self.assertFalse(self.dates())
        self.assertFalse(self.job.past_checks(self.db, WED, [KEY]))
        self.assertFalse(market_recovery.save_primary(self.plan(), [self.bar], THU))

    def test_nasdaq_halt_can_never_close_out_a_pre_transfer_gap(self):
        proof = dict(day=WED, start=WED, symbol="LGCY", name=OLD, sid=self.old.sid, code="T12")
        remember(self.db, "halts:" + WED, json.dumps({"proofs": {KEY: proof}}))
        screen_data.save_json(self.root / "closing_quotes" / (WED + ".json"), {})
        self.assertFalse(self.plan().halted)
