"""A retained market file must respect the evidence for the session it fills."""

import unittest
from unittest.mock import Mock, patch

import close_review
import daily_store as store
from daily_update import DailyUpdater, SessionPlan
from market_sessions import session_close
from market_snapshot import Snapshot
import security_master as ids
import session_evidence
from test_support import start_case
import test_daily_recovery as recovery
from test_session_evidence import NOW, rss
from test_updates import NEXT, make_bar, utc


LATER = "2026-12-29"
ROLL = utc("2026-12-29T21:35")


class MarketReceipts(unittest.TestCase):
    def setUp(self):
        self.f = f = start_case(self, recovery.RecoveryTests())
        f.now = NOW
        f.stamp = int(NOW.timestamp())
        p = f.plan()
        p.save([make_bar(f.pref, NEXT, 42)])
        for source in ("quote", "daily"):
            p.record([f.key], source, "absent", 86400)
        self.names = {k: dict(name=i.name, category=i.category, exchange_code=i.exchange_code)
                      for k, i in f.job.identities.items()}

    def halt(self):
        f = self.f
        feed = Mock(closing_batches=[], blocked=set())
        feed.halt_feed.return_value = rss()
        with patch.object(session_evidence.clock, "time", return_value=NOW.timestamp()):
            session_evidence.reconcile(f.plan(checkpoint=True), feed)
        self.assertIn(f.key, f.plan().halted)

    def read_twice(self, expected, *, latest=LATER):
        f = self.f
        if latest != NEXT and ids.directory(f.path)[0] != latest:
            ids.observe(f.path, latest, self.names)
        # A prior attempt already cached a valid file. A fresh plan must not
        # gain permission to append a disputed row by reading that file again.
        f.feed.market_ready = True
        f.feed.stocks(NEXT, f.job.universe["s"])
        f.feed.calls.clear()
        now = NOW if latest == NEXT else ROLL
        results = []
        for _ in range(2):
            job = DailyUpdater(Snapshot(f.path, data_dir=f.root), lambda: None)
            plan = SessionPlan(job, f.db, NEXT, f.close, now, {"attempts": 10})
            plan.stocks(f.feed, latest)
            self.assertFalse(f.feed.calls)
            results.append(store.read_rows(f.key, path=f.path))
            self.assertEqual(store.read_rows(f.pref, path=f.path)[0][-3:], (42, 12345, "test"))
        self.assertEqual(results, [expected, expected])

    def test_retained_nasdaq_objection_survives_a_rollover_and_cache_replay(self):
        f = self.f
        f.write_close()
        f.job.remember_history_closes(f.db, NEXT, {f.key: (17, 25251)}, f.stamp)
        self.assertIn((f.key, "history_close"), f.plan().checked)
        self.read_twice([])
        self.assertIn((f.key, "history_close"), f.plan().checked)

    def test_historical_nasdaq_alone_can_contradict_the_market_row(self):
        f = self.f
        f.job.remember_history_closes(f.db, NEXT, {f.key: (17, 25251)}, f.stamp)
        self.assertIn((f.key, "history_close"), f.plan().checked)
        self.read_twice([])

    def test_current_cache_does_not_supersede_a_retained_countercheck(self):
        f = self.f
        f.write_close()
        f.job.remember_history_closes(f.db, NEXT, {f.key: (17, 25251)}, f.stamp)
        self.read_twice([], latest=NEXT)
        self.assertIn((f.key, "history_close"), f.plan().checked)

    def test_historical_tencent_disagreement_cannot_be_overwritten(self):
        self.f.write_close(volume=25000)
        self.read_twice([])

    def test_same_day_cache_replay_keeps_a_tencent_objection(self):
        self.f.write_close(volume=25000)
        self.read_twice([], latest=NEXT)

    def test_same_day_cache_replay_checks_nasdaq_before_retiring_the_gap(self):
        self.f.write_nasdaq(26000)
        self.read_twice([], latest=NEXT)
        self.assertIn((self.f.key, "history_close"), self.f.plan().checked)

    def test_historical_halt_cannot_be_overwritten(self):
        self.halt()
        self.read_twice([])

    def test_current_halt_cannot_be_overwritten(self):
        self.halt()
        self.read_twice([], latest=NEXT)

    def test_exchange_change_cannot_relabel_the_original_session(self):
        f = self.f
        self.names[f.key]["exchange_code"] = "N"
        ids.observe(f.path, LATER, self.names)
        ids.resolve(f.path, f.key, expected_id=f.job.identities[f.key].sid, expected_name="Apple Inc.",
                    effective=LATER, new_issue=False, evidence="https://example.test/transfer")
        self.read_twice([])

    def test_reissued_ticker_cannot_inherit_the_previous_issuers_candle(self):
        f = self.f
        self.names[f.key]["name"] = "Replacement Stock"
        ids.observe(f.path, LATER, self.names)
        ids.resolve(f.path, f.key, expected_id=f.job.identities[f.key].sid, expected_name="Replacement Stock",
                    effective=LATER, new_issue=True, evidence="https://example.test/reissue")
        self.read_twice([])

    def test_matching_historical_receipts_allow_exactly_one_new_bar(self):
        f = self.f
        f.write_close()
        f.job.remember_history_closes(f.db, NEXT, {f.key: (11, 12345)}, f.stamp)
        self.read_twice([(NEXT, 10, 15, 9, 11, 12345, "marketparquet")])

    def test_current_file_fills_only_the_missing_listing(self):
        self.f.write_close()
        self.read_twice([(NEXT, 10, 15, 9, 11, 12345, "marketparquet")], latest=NEXT)

    def skipped(self, gap=LATER, day="2026-12-30"):
        f = self.f
        ids.observe(f.path, day, self.names)
        f.feed.market_ready = True
        job = DailyUpdater(Snapshot(f.path, data_dir=f.root), lambda: None)
        plan = SessionPlan(job, f.db, gap, session_close(gap), utc(day + "T21:35"), None)
        plan.stocks(f.feed, day)
        self.assertEqual(ids.directory(f.path, gap, exact=True)[0], "")
        return {r[0] for r in f.db.execute("SELECT ticker FROM bars WHERE day=?", (gap,))}

    def test_skipped_session_can_use_a_single_file_between_matching_editions(self):
        self.assertEqual(self.skipped(), set(self.names))
        self.assertEqual([c[0] for c in self.f.feed.calls], ["market"])
        self.assertEqual(self.f.feed.calls[0][2], set(self.names))
        self.assertFalse(close_review.read(self.f.db, LATER))

    def test_skipped_session_checks_both_directories_even_for_one_requested_spelling(self):
        # The alternate spelling is first seen after the missed session. It is
        # outside the candidate set, but still makes the market row ambiguous.
        self.names["s:ABR.D"] = dict(name="Other Inc.", exchange_code="Q", category="equity_candidate")
        self.assertEqual(self.skipped(), {self.f.key})
        self.assertEqual(self.f.feed.calls, [("market", LATER, {self.f.key})])

    def test_skipped_session_cannot_ignore_an_alias_that_has_since_disappeared(self):
        prior = dict(self.names)
        prior["s:ABR.D"] = dict(name="Other Inc.", exchange_code="Q", category="equity_candidate")
        ids.observe(self.f.path, LATER, prior)
        self.names["s:NEW"] = dict(name="New Inc.", exchange_code="Q", category="equity_candidate")
        self.assertEqual(self.skipped("2026-12-30", "2026-12-31"), {self.f.key})
        self.assertEqual(self.f.feed.calls, [("market", "2026-12-30", {self.f.key})])

    def test_skipped_session_rechecks_aliases_before_saving_a_returned_row(self):
        self.names["s:ABR.D"] = dict(name="Other Inc.", exchange_code="Q", category="equity_candidate")
        fetch = self.f.feed.stocks
        self.f.feed.stocks = lambda day, keys: fetch(day, keys | {self.f.pref})
        self.assertEqual(self.skipped(), {self.f.key})

    def test_missing_directory_for_a_reviewed_day_is_not_a_skipped_session(self):
        close_review.save(self.f.db, LATER, {"step": 3})
        self.assertFalse(self.skipped())
        self.assertFalse(any(self.f.pref in keys for _, _, keys in self.f.feed.calls))

    def test_review_during_download_stops_the_skipped_session_fallback(self):
        fetch = self.f.feed.stocks

        def reviewed(day, keys):
            result = fetch(day, keys)
            close_review.save(self.f.db, day, {"step": 3})
            return result

        self.f.feed.stocks = reviewed
        self.assertFalse(self.skipped())
        self.assertEqual(close_review.read(self.f.db, LATER)["step"], 3)

    def test_no_fallback_to_todays_venue_on_skipped_day(self):
        self.names[self.f.key]["exchange_code"] = "N"
        self.assertNotIn(self.f.key, self.skipped())
