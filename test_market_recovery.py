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
from daily_update import DailyUpdater, metadata, remember
import market_recovery as recovery
from market_snapshot import Snapshot
import preview_precision
import security_master as ids
from test_support import start_case
import test_cta_review as cta
from test_cta_regular import regular
import test_daily_recovery as samples
import test_market_expansion as files
from test_updates import BASE, NEXT, utc, make_bar


class LateFile(unittest.TestCase):
    def setUp(self):
        self.f = f = start_case(self, samples.RecoveryTests())
        self.source = start_case(self, files.MarketExpansion())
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

    def test_alias_preflight_does_not_spend_either_expansion_attempt(self):
        f = self.f
        f.write_close()
        keys = f.job.universe["s"]
        mark = "market_expansion_attempt:" + NEXT
        self.feed.get.side_effect = [(self.original, {}), (self.more, {})]
        for attempt in (1, 2):
            before = metadata(f.db, mark)
            keys.add("s:ABR.D")  # The existing preferred share uses s:ABR$D.
            with self.assertLogs("daily", "WARNING"):
                self.assertFalse(self.attempt())
            self.assertEqual(metadata(f.db, mark), before)
            self.assertEqual(self.feed.get.call_count, attempt - 1)
            keys.remove("s:ABR.D")
            self.assertEqual(self.attempt(), attempt - 1)
            self.assertEqual(json.loads(metadata(f.db, mark))["attempt"], attempt)
            f.now += timedelta(hours=1)
        self.assertEqual(self.feed.get.call_count, 2)
        self.assertEqual(self.receipt()["accepted"], {f.key: f.job.identities[f.key].sid})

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

    def receipt(self):
        return json.loads(self.f.db.execute("SELECT value FROM metadata WHERE name=?",
                                             ("market_expansion:" + NEXT,)).fetchone()[0])

    def supplemental_prices(self, cutoff):
        result = {}
        preview_precision._add_missing(self.f.db, self.feed.cache, NEXT, {self.f.key, self.f.pref},
                                       result, cutoff)
        return {k: b.close for k, b in result.items()}

    def no_growth(self, response):
        f = self.f
        f.write_nasdaq(12346)
        self.feed.get.side_effect = [(self.more, {}), (response, {})]
        self.assertEqual(self.attempt(), 0)
        before = self.receipt()
        self.assertEqual(self.supplemental_prices(before["at"]), {f.key: 11})
        f.now += timedelta(hours=1)
        self.assertEqual(self.attempt(), 0)
        self.assertEqual(self.receipt(), before)
        self.assertEqual(self.supplemental_prices(before["at"]), {f.key: 11})
        self.assertEqual(self.supplemental_prices(before["at"] - 1), {})
        f.now += timedelta(hours=2)
        self.assertEqual(self.attempt(), 0)
        self.assertEqual(self.feed.get.call_count, 2)

    def test_regressed_reply_does_not_withdraw_an_earlier_observation(self):
        self.no_growth(self.original)

    def test_old_receipt_without_any_archived_addition_does_not_veto_a_later_file(self):
        # Earlier versions also recorded distinct digests for empty additions.
        # Such a response did not create an expansion on disk.
        f = self.f
        first = {"at": int(f.now.timestamp()), "attempt": 1, "base": hashlib.sha256(self.original).hexdigest(),
                     "expanded": "a"*64, "candidates": 0}
        with f.db:
            recovery._write(f.db, NEXT, first)
        f.now += timedelta(hours=1)
        f.write_close()
        self.assertEqual(self.attempt(), 1)
        self.assertEqual(self.receipt()["attempt"], 2)
        self.feed.get.assert_called_once()

    def test_identical_rows_in_another_order_preserve_the_receipt(self):
        reordered = self.source.pack([files.row("AAPL"), files.row("ABR.D")])
        self.assertNotEqual(reordered, self.more)
        self.no_growth(reordered)

    def test_identical_reply_does_not_redate_the_first_observation(self):
        self.no_growth(self.more)

    def two_editions(self, *changes):
        f = self.f
        base = [files.row("XYZ")]
        self.original = self.source.pack(base)
        self.main.write_bytes(self.original)
        first = self.source.pack(base + [files.row("AAPL")])
        second = self.source.pack(base + [files.row("ABR.D"), *changes])
        self.feed.get.side_effect = [(first, {}), (second, {})]
        f.write_nasdaq(12346)
        self.assertEqual(self.attempt(), 0)
        at = self.receipt()["at"]
        f.now += timedelta(hours=1)
        self.assertEqual(self.attempt(), 0)
        self.assertEqual(self.feed.get.call_count, 2)
        self.assertEqual(self.supplemental_prices(at - 1), {})
        self.assertEqual(self.supplemental_prices(at), {f.key: 11})
        self.assertEqual(self.supplemental_prices(at + 3599), {f.key: 11})
        self.assertFalse(store.read_rows(f.key, path=f.path))
        return self.supplemental_prices(at + 3600)

    def test_two_subsets_reconstruct_only_observations_available_at_the_cutoff(self):
        self.assertEqual(self.two_editions(), {self.f.key: 11, self.f.pref: 11})

    def test_changed_close_excludes_that_price_only(self):
        self.assertEqual(self.two_editions(files.row("AAPL", close=12)), {self.f.pref: 11})

    def test_changed_high_does_not_refute_a_matching_close(self):
        amended = (*files.row("AAPL")[:4], 14., *files.row("AAPL")[5:])
        self.assertEqual(self.two_editions(amended), {self.f.key: 11, self.f.pref: 11})

    def test_bad_previous_reference_cannot_allow_a_superseded_close(self):
        self.assertEqual(self.two_editions(files.row("AAPL", close=12)), {self.f.pref: 11})
        record = self.receipt()
        for changes in ({"at": record["at"]}, {"base": "0"*64}, {"attempt": True},
                        {"previous": {}}, {"expanded": "not-a-digest"}, {"expanded": record["base"]}):
            with self.subTest(changes=changes), self.f.db as db:
                recovery._write(db, NEXT, dict(record, previous=dict(record["previous"], **changes)))
                self.assertNotIn(self.f.key, self.supplemental_prices(record["at"]))

    def test_later_price_observations_are_rechecked_even_without_a_new_candle(self):
        f = self.f
        f.write_nasdaq(12346)
        job = self.set_stopped(4)
        self.feed.get.side_effect = [(self.original, {}), (self.more, {})]
        start = int(f.now.timestamp())
        for offset in range(4):
            with self.subTest(hour=offset):
                self.assertTrue(job.run(f.now + timedelta(hours=offset)))
                review = close_review.read(f.db, NEXT)
                self.assertEqual(review["checked"], start + min(offset, 1) * 3600)
                self.assertEqual(self.supplemental_prices(review["checked"]), {f.key: 11} if offset else {})
                self.assertEqual(review["step"], 4)
                self.assertFalse(store.read_rows(f.key, path=f.path))
        self.assertEqual(self.feed.get.call_count, 2)

    def test_legacy_zero_candidate_price_edition_advances_final_review_once(self):
        f = self.f
        f.plan().save([make_bar(f.key, NEXT)])
        job = self.set_stopped(4)
        self.assertTrue(job.run(f.now))
        before = close_review.read(f.db, NEXT)
        f.now += timedelta(hours=1)
        base, expanded, _ = self.feed.market_expansion(NEXT, f.job.identities)
        # Pre-upgrade receipt, price for an already covered stock.
        record = {"at": int(f.now.timestamp()), "attempt": 2, "base": base, "expanded": expanded, "candidates": 0}
        with f.db:
            recovery._write(f.db, NEXT, record)
        self.assertEqual(self.supplemental_prices(before["checked"]), {})
        for offset in (0, 1):
            self.assertTrue(job.run(f.now + timedelta(hours=offset)))
            after = close_review.read(f.db, NEXT)
            self.assertEqual(after, dict(before, checked=record["at"]))
            self.assertEqual(self.supplemental_prices(after["checked"]), {f.key: 11})
        self.feed.get.assert_called_once()
        self.assertEqual(self.receipt(), record)

    def test_observation_count_cannot_replace_a_dated_authenticated_file(self):
        f = self.f
        f.write_nasdaq(12346)
        self.assertFalse(self.attempt())
        record = self.receipt()
        at = record["at"]

        def later(last=at-1, stamp=at):
            return recovery.later_prices(f.job, f.db, NEXT, last, stamp)

        self.assertFalse(later())  # Still at stage 3.
        close_review.save(f.db, NEXT, dict(self.step, step=4, checked=at-1))
        self.assertTrue(later())
        self.assertFalse(later(last=at))
        self.assertFalse(later(stamp=at-1))
        with patch.object(ids, "directory", return_value=(BASE, f.job.identities)):
            self.assertFalse(later())
        with patch.object(ids, "directory", return_value=(NEXT, {f.pref: f.job.identities[f.pref]})):
            self.assertFalse(later())
        with f.db:
            recovery._write(f.db, NEXT, dict(record, at=at+1))
            self.assertFalse(later(stamp=at+1))
        for changes in ({"attempt": True}, {"base": "a"*64}, {"expanded": "b"*64},
                        {"previous": {}}, {"expanded": record["base"]}):
            with self.subTest(changes=changes), f.db:
                recovery._write(f.db, NEXT, dict(record, **changes))
                self.assertFalse(later())
        with f.db:
            recovery._write(f.db, NEXT, record)
        f.now += timedelta(hours=1)
        self.feed.get.side_effect = Unavailable("busy")
        self.assertFalse(self.attempt())
        self.assertEqual(self.feed.get.call_count, 2)
        self.assertFalse(later(stamp=at+3599))  # An attempt from the future is inconsistent.
        self.assertTrue(later(stamp=at+3600))  # A failed second request leaves the first proof valid.
        self.main.write_bytes(b"damaged original")
        self.assertFalse(later(stamp=at+3600))

    def test_invalid_first_receipt_cannot_be_treated_as_a_missing_attempt(self):
        f = self.f
        changed = self.source.pack([files.row("ABR.D"), files.row("AAPL", close=12)])
        self.feed.get.side_effect = [(changed, {}), (self.more, {})]
        self.assertFalse(self.attempt())
        first = self.receipt()
        f.now += timedelta(hours=1)
        f.write_close()
        for changes in ({"at": first["at"]+1}, {"at": first["at"]-1},
                        {"attempt": False}, {"attempt": 2}, {"previous": {}}):
            with self.subTest(changes=changes):
                with f.db:
                    recovery._write(f.db, NEXT, dict(first, **changes))
                self.assertFalse(self.attempt())
                self.feed.get.assert_called_once()
        with f.db:
            recovery._write(f.db, NEXT, first)
        # Re-encoding the base preserves all values but breaks the proof chain.
        self.original = self.source.pack([files.row("ABR.D")],
                                         "* REPLACE(CAST(close AS DECIMAL(19,6)) AS close)")
        self.main.write_bytes(self.original)
        self.assertFalse(self.attempt())
        self.assertEqual(self.receipt(), first)
        self.assertFalse(store.read_rows(f.key, path=f.path))

    def test_newer_file_cannot_replace_a_different_supplementary_candle(self):
        f = self.f
        changed = self.source.pack([files.row("ABR.D"), files.row("AAPL", close=12)])
        self.feed.get.side_effect = [(changed, {}), (self.more, {})]
        self.assertFalse(self.attempt())
        f.now += timedelta(hours=1)
        f.write_close()
        self.assertFalse(self.attempt())
        self.assertEqual(self.supplemental_prices(int(f.now.timestamp())), {})
        self.assertFalse(store.read_rows(f.key, path=f.path))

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

    def test_legacy_unchanged_file_allows_the_one_later_attempt(self):
        f = self.f
        base = hashlib.sha256(self.original).hexdigest()
        first = {"at": int(f.now.timestamp()), "attempt": 1, "base": base, "expanded": base, "candidates": 0}
        with f.db:
            recovery._write(f.db, NEXT, first)
        f.now += timedelta(hours=1)
        self.assertEqual(self.attempt(), 1)
        self.assertNotIn("previous", self.receipt())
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
        self.f = f = start_case(self, cta.CTAReview())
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
