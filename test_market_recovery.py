"""A delayed market batch is optional and may only retire verified gaps."""
from datetime import timedelta
from dataclasses import replace
import hashlib
import json
from threading import Event
import unittest
from unittest.mock import Mock, patch

import close_review
import cta_review
from daily_sources import Feeds, Unavailable
import daily_store as store
from daily_update import DailyUpdater, remember
import market_recovery as recovery
from market_snapshot import Snapshot
import security_master as ids
import test_cta_review as cta
from test_cta_regular import regular
import test_daily_recovery as samples
import test_market_expansion as files
from test_updates import BASE, NEXT, utc, make_bar


class LateFile(unittest.TestCase):
    def setUp(self):
        self.f = f = samples.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.source = files.MarketExpansion()
        self.addCleanup(self.source.doCleanups)
        self.source.setUp()
        self.feed = Feeds(Event(), f.path.parent / "incoming")
        self.addCleanup(self.feed.close)
        self.feed.cache.mkdir(parents=True, exist_ok=True)
        self.main = self.feed.cache / (NEXT + ".parquet")
        self.original = self.source.pack([files.row("ABR.D")])
        self.main.write_bytes(self.original)
        self.more = self.source.pack([files.row("ABR.D"), files.row("AAPL")])
        self.feed.get = Mock(return_value=(self.more, {}))
        f.now = utc("2026-12-29T13:30")
        self.step = {"market": "ready", "step": 3}
        close_review.save(f.db, NEXT, self.step)
        f.write_nasdaq(12345)

    def attempt(self):
        f = self.f
        p = f.plan(finalizing=True)
        n = recovery.due(f.job, f.db, self.feed, NEXT, self.step, p.stamp)
        if n:
            recovery.supplement(p, self.feed, self.step, n)
        self.assertEqual(self.main.read_bytes(), self.original)
        return p.added

    def test_fresh_edition_original_digest_and_receipt_are_bound(self):
        f = self.f
        f.write_close()
        self.assertEqual(self.attempt(), 1)
        f.now += timedelta(hours=2)
        self.assertEqual(self.attempt(), 0)
        self.feed.get.assert_called_once()
        self.assertEqual(store.read_rows(f.key, path=f.path), [(NEXT, 10, 13, 9, 11, 12345, "marketparquet")])
        saved = json.loads(f.db.execute("SELECT value FROM metadata WHERE name=?",
                                        ("market_expansion:" + NEXT,)).fetchone()[0])
        self.assertEqual(saved["accepted"], {f.key: f.job.identities[f.key].sid})
        self.assertEqual(saved["base"], hashlib.sha256(self.original).hexdigest())
        self.assertEqual(saved["expanded"], hashlib.sha256(self.more).hexdigest())
        self.assertNotIn((f.key, "history_close"), f.plan().checked)

    def test_failure_and_no_growth_share_a_bounded_retry(self):
        self.feed.get.side_effect = [Unavailable("busy"), (self.original, {})]
        for delta in (0, 3599, 1, 7200):
            self.f.now += timedelta(seconds=delta)
            self.assertFalse(self.attempt())
        self.assertEqual(self.feed.get.call_count, 2)
        self.assertEqual(close_review.read(self.f.db, NEXT), self.step)

    def test_failed_retry_does_not_erase_price_evidence_from_the_first_probe(self):
        # One extra share prevents a new candle. The dated price edition is
        # still usable by an independent comparison with an existing candle.
        f = self.f
        f.write_nasdaq(12346)
        self.feed.get.side_effect = [(self.more, {}), Unavailable("busy")]
        self.assertFalse(self.attempt())

        def saved():
            return json.loads(f.db.execute("SELECT value FROM metadata WHERE name=?",
                                           ("market_expansion:" + NEXT,)).fetchone()[0])

        first = saved()
        self.assertEqual(hashlib.sha256(self.more).hexdigest(), first["expanded"])
        self.assertNotIn("accepted", first)
        f.now += timedelta(hours=1)
        self.assertFalse(self.attempt())
        self.assertEqual(saved(), first)
        f.now += timedelta(hours=2)
        self.assertFalse(self.attempt())
        self.assertEqual(self.feed.get.call_count, 2)
        self.assertEqual(store.read_rows(f.key, path=f.path), [])

    def test_next_eligible_run_can_add_after_unchanged_file(self):
        self.feed.get.side_effect = [(self.original, {}), (self.more, {})]
        self.assertFalse(self.attempt())
        self.f.now += timedelta(hours=1)
        self.assertEqual(self.attempt(), 1)

    def test_legacy_first_attempt_and_newer_retry_share_one_budget(self):
        f = self.f
        first = dict(at=int(f.now.timestamp()), attempt=1)
        with f.db:
            recovery._write(f.db, NEXT, first)
        self.assertFalse(self.attempt())
        self.feed.get.assert_not_called()
        f.now += timedelta(hours=1)
        self.feed.get.side_effect = Unavailable("offline")
        self.assertFalse(self.attempt())
        f.now += timedelta(hours=2)
        self.assertFalse(self.attempt())
        self.feed.get.assert_called_once()

    def test_evidence_disagreement_is_not_forgotten(self):
        f = self.f
        f.write_close(volume=12347)
        self.assertFalse(self.attempt())
        self.assertIn((f.key, "history_close"), f.plan().checked)
        f.write_close()
        f.write_nasdaq(12348, hour=23)
        f.now += timedelta(hours=2)
        self.assertFalse(self.attempt())
        self.assertEqual(store.read_rows(f.key, path=f.path), [])
        # Even a forced cache read tomorrow must not see the supplemental file.
        self.assertEqual([r.ticker for r in self.feed.stocks(NEXT, f.job.universe["s"])], [f.pref])

    def test_one_sided_or_wrong_day_data_stays_out(self):
        self.f.write_nasdaq(12345, day=BASE)
        self.assertFalse(self.attempt())
        self.assertIn(self.f.key, self.f.plan().missing)

    def test_a_one_share_difference_cannot_verify_a_new_candle(self):
        self.f.write_nasdaq(12346)
        self.assertFalse(self.attempt())
        self.assertIn(self.f.key, self.f.plan().missing)

    def test_archive_io_failure_is_local_to_the_optional_probe(self):
        with patch.object(self.feed, "market_expansion", side_effect=OSError("read failed")):
            self.assertFalse(self.attempt())
        self.assertIn(self.f.key, self.f.plan().missing)

    def test_reject_a_new_objection_during_the_request(self):
        f = self.f
        f.plan().record([f.key], "daily", "absent", 3600)

        def reply(*args, **kwargs):
            f.job.remember_history_closes(f.db, NEXT, {f.key: (15, 99999)}, int(f.now.timestamp()))
            self.assertIn((f.key, "history_close"), f.plan().checked)
            return self.more, {}
        self.feed.get.side_effect = reply
        self.assertFalse(self.attempt())
        self.assertIn((f.key, "history_close"), f.plan().checked)

    def test_lost_edition_or_empty_evidence_cannot_be_overridden(self):
        f = self.f
        f.job.identity_missing = True
        self.assertFalse(self.attempt())
        f.job.identity_missing = False
        f.plan().record([f.key], "quote", "empty", 120)
        self.assertFalse(self.attempt())
        self.feed.get.assert_not_called()

    def test_objection_before_commit_rolls_back_just_the_market_supplement(self):
        f = self.f
        f.write_close()
        original = store.append
        def change(*args, **kwargs):
            f.write_close(volume=12367)
            return original(*args, **kwargs)
        with patch.object(store, "append", side_effect=change):
            self.assertFalse(self.attempt())
        self.assertEqual(store.read_rows(f.key, path=f.path), [])
        self.assertIn((f.key, "history_close"), f.plan().checked)

    def change_during_match(self, change):
        f = self.f
        f.write_close()
        original = recovery._match
        def match(*args, **kwargs):
            ok = original(*args, **kwargs)
            self.assertTrue(ok)
            change()
            return ok
        with patch.object(recovery, "_match", side_effect=match) as observed:
            recovery.supplement(f.plan(), self.feed, self.step, 1)
            observed.assert_called_once()
        self.assertEqual(store.read_rows(f.key, path=f.path), [])
        self.assertIn((f.key, "history_close"), f.plan().checked)

    def test_archived_print_changed_while_matching(self):
        self.change_during_match(lambda: self.f.write_close(volume=26000))

    def test_nasdaq_batch_changed_while_matching(self):
        self.change_during_match(lambda: self.f.write_nasdaq(26000, hour=23))

    def test_base_file_changed_while_matching(self):
        self.change_during_match(lambda: self.main.write_bytes(b"corrupt"))

    def test_added_file_changed_while_matching(self):
        expansion = self.main.parent / "expansions" / f"{NEXT}.{hashlib.sha256(self.more).hexdigest()}.parquet"
        self.change_during_match(lambda: expansion.write_bytes(b"corrupt"))

    def test_retained_objection_changed_while_matching(self):
        f = self.f
        def change():
            with f.db:
                f.job._history_close(f.db, NEXT, f.key, f.job.identities[f.key].sid, (11, 26000),
                                     int(f.now.timestamp()))
        self.change_during_match(change)

    def test_another_issuers_dispute_is_not_a_veto(self):
        f = self.f
        self.step.update(conflicts={f.key: "old"}, conflictIds={f.key: "retired"},
                         zeroPending={f.key: {"securityId": "retired"}})
        close_review.save(f.db, NEXT, self.step)
        self.assertEqual(self.attempt(), 1)

    def test_unbound_dispute_still_blocks_the_row(self):
        self.step.update(conflicts={self.f.key: "unknown"})
        close_review.save(self.f.db, NEXT, self.step)
        self.assertFalse(self.attempt())
        self.feed.get.assert_not_called()

    def test_extreme_close_does_not_interrupt_the_batch(self):
        f = self.f
        f.write_close()
        self.main.write_bytes(self.source.pack([files.row("ABR.D"), (*files.row("AAPL")[:3], *(1e30,)*4, 12345.)]))
        f.plan().stocks(self.feed, "2026-12-29")
        self.assertEqual(store.read_rows(f.key, path=f.path), [])
        self.assertEqual(len(store.read_rows(f.pref, path=f.path)), 1)

    def set_stopped(self, step):
        f = self.f
        p = f.plan()
        p.save([make_bar(k, NEXT) for k in p.missing if k != f.key])
        remember(f.db, "directory_day", NEXT)
        for day in (BASE, NEXT):
            with f.db:
                f.db.execute("INSERT OR REPLACE INTO runs VALUES(?,10,0,NULL,'',0)", (day,))
        close_review.save(f.db, NEXT, dict(self.step, step=step, checked=f.stamp))
        return DailyUpdater(Snapshot(f.path, data_dir=f.root), lambda: None, feeds=lambda *_: self.feed)

    def test_upgrade_after_final_checks_only_the_supplement(self):
        f = self.f
        job = self.set_stopped(4)
        self.assertTrue(job.run(f.now))
        self.assertEqual(store.read_rows(f.key, path=f.path)[0][-1], "marketparquet")
        self.assertEqual(job.status()["step"], 4)
        self.assertEqual(job.status()["missing"], 0)
        self.assertEqual(close_review.read(f.db, NEXT)["seq"], Snapshot(f.path, data_dir=f.root).version)
        self.feed.get.assert_called_once()
        self.assertTrue(job.run(f.now + timedelta(seconds=20), force=True))
        self.feed.get.assert_called_once()

    def test_no_poll_before_final_and_then_resume_on_rollover(self):
        f = self.f
        job = self.set_stopped(3)
        self.assertTrue(job.run(f.now - timedelta(minutes=1)))
        self.feed.get.assert_not_called()
        job.finish_previous(NEXT, utc("2026-12-29T21:35"))
        self.assertEqual(len(store.read_rows(f.key, path=f.path)), 1)
        self.assertEqual(ids.directory(f.path)[0], NEXT)
        self.assertEqual(close_review.read(f.db, NEXT)["step"], 4)
        self.feed.get.assert_called_once()


class RegularTape(unittest.TestCase):
    def setUp(self):
        self.f = f = cta.CTAReview()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.plan.missing.discard(cta.WI)
        f.client.consolidated.return_value = cta.file(
            regular("EX.A", "NYSE"), "Tue Dec 29 20:45:22 EDT 2026 prod")
        self.bar = store.DailyBar(cta.OLD, cta.DAY, 8.9, 9, 7, 8, 111, "marketparquet")

    def test_ordinary_open_always_comes_from_the_vendor_row(self):
        f, bar = self.f, self.bar
        f.run_check()
        self.assertIn(cta.OLD, f.plan.missing)
        record, issue = f.review["cta"], f.book[cta.OLD]
        self.assertTrue(cta_review.market_match(record, bar, issue))
        for change in (dict(day=NEXT), dict(volume=112), dict(close=7), dict(high=10), dict(low=6)):
            self.assertFalse(cta_review.market_match(record, replace(bar, **change), issue))
        for change in (dict(sid="different"), dict(exchange_code="F"), dict(status="held")):
            self.assertFalse(cta_review.market_match(record, bar, replace(issue, **change)))
        self.assertEqual(recovery._admit(f.plan, [bar], extension=True), {bar.ticker: (bar, None)})
        self.assertFalse(recovery._admit(f.plan, [replace(bar, high=10)], extension=True))
        f.run_check(4)
        f.client.consolidated.assert_called_once()

    def test_legacy_file_is_rechecked_once_and_never_replaces_a_different_digest(self):
        f = self.f
        f.run_check()
        receipt = f.review["cta"]
        receipt.pop("regular")
        close_review.save(f.db, cta.DAY, f.review)
        f.client.consolidated.return_value = f.client.consolidated.return_value.replace(b"20:45:22", b"20:45:23")
        for _ in range(2):
            cta_review.check(f.plan, f.client, f.review, 4, dated_only=True, need_regular=True)
        self.assertEqual(f.client.consolidated.call_count, 2)
        self.assertNotIn("regular", close_review.read(f.db, cta.DAY)["cta"])
        self.assertFalse(recovery._admit(f.plan, [self.bar], extension=True))
