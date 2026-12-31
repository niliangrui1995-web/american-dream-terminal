"""A late independent price can confirm a return, never rewrite historical data."""

import unittest
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import close_review
import cloud_once as once
import daily_sources as sources
import daily_store as store
import preview_recheck as retry
import test_price_moves as fixtures
from test_preview_nasdaq import DAY, KEY, OTHER, PRIOR
from test_updates import utc


class PreviousPrice(unittest.TestCase):
    def setUp(self):
        self.t = t = fixtures.PriceMoves()
        self.addCleanup(t.doCleanups)
        t.pair()
        self.now = t.now = utc("2026-12-31T13:40")
        t.review(DAY, step=4)
        self.db, self.snap = t.f.db, t.f.snap
        self.review = close_review.read(self.db, DAY)
        self.prior = close_review.read(self.db, PRIOR)
        self.status = {"day": DAY, "step": 4, "review": {"market": "ready", "checked": self.review["checked"]}}
        self.path, self.extra, _ = t.retain_append(PRIOR)
        self.original, self.new = self.path.read_bytes(), self.extra.read_bytes()
        self.extra.unlink()
        self.request = self.enterContext(patch.object(sources.Feeds, "get", return_value=(self.new, {})))
        self.enterContext(patch.object(once.requests.Session, "request", side_effect=AssertionError("network")))

    def attempt(self, status=None, now=None):
        return retry.previous_prices(self.snap, status or self.status, now or self.now)

    def still_original(self):
        self.assertEqual(close_review.read(self.db, PRIOR), self.prior)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertIs(self.snap.refreshed(), self.snap)
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM metadata WHERE name IN (?,?)",
                ("market_expansion:" + PRIOR, "market_expansion_attempt:" + PRIOR),
            ).fetchone()
        )

    def test_only_missing_independent_price_is_added_once(self):
        t = self.t
        before = t.check(False)
        status = self.attempt()
        after = t.check(True)
        moves = after.pop("priceMoves")
        self.assertEqual(moves, {KEY: t.expected})
        self.assertEqual(after, before)
        at = int(self.now.timestamp())
        self.assertEqual(status["review"]["checked"], at)
        self.assertEqual(self.status["review"]["checked"], self.review["checked"])
        self.assertEqual(self.extra.read_bytes(), self.new)
        self.assertEqual(self.attempt(status, self.now + timedelta(minutes=35)), status)
        self.request.assert_called_once()
        self.assertEqual(self.request.call_args.args[1], sources.MARKET_URL.format(PRIOR))
        proof = close_review.read(self.db, DAY)
        self.assertEqual(proof["previousPrices"]["issues"], {KEY: t.sid})
        self.assertEqual(proof["previousPrices"]["anchor"], PRIOR)
        self.assertEqual(proof["checked"], at)
        self.assertEqual(close_review.inputs(self.review), close_review.inputs(proof))
        self.still_original()
        self.assertEqual(t.read(original_pricing=True), before)

    def test_current_day_supplement_may_supply_the_second_observation(self):
        _, _, proof = self.t.retain_append(DAY)
        self.t.save_append(DAY, proof)
        self.t.check(False)
        self.attempt()
        self.t.check(True)
        self.still_original()

    def test_bad_response_spends_one_attempt_without_losing_neighbor_or_redating(self):
        before = self.t.check(False)
        self.request.side_effect = sources.Unavailable("limited")
        self.assertIs(self.attempt(), self.status)
        self.request.side_effect = None
        self.attempt(now=self.now + timedelta(hours=1))
        self.request.assert_called_once()
        self.assertEqual(self.t.check(False), before)
        self.assertIn(OTHER, before["preciseMoves"])
        self.assertEqual(close_review.read(self.db, DAY), self.review)
        self.still_original()

    def test_new_file_must_verify_its_price_and_not_replace_a_previous_row(self):
        # A well-formed later print is still not proof of the required prior.
        self.t.market(PRIOR, 0.2346, 905)
        self.request.return_value = self.path.read_bytes(), {}
        self.path.write_bytes(self.original)
        self.attempt()
        self.request.assert_called_once()
        self.t.check(False)
        self.assertEqual(close_review.read(self.db, DAY), self.review)
        self.still_original()

    def test_archive_or_marker_change_between_download_and_save_keeps_last_verdict(self):
        request = sources.Feeds.market_expansion

        def replace(client, day, keys):
            result = request(client, day, keys)
            self.extra.write_bytes(self.original)
            return result

        def invalidate(client, day, keys):
            result = request(client, day, keys)
            with self.db:
                self.db.execute("UPDATE metadata SET value='0' WHERE name=?", ("preview_price_attempt:" + DAY,))
            return result

        for callback in (replace, invalidate):
            with self.subTest(during=callback.__name__), patch.object(sources.Feeds, "market_expansion", callback):
                with self.db:
                    self.db.execute("DELETE FROM metadata WHERE name=?", ("preview_price_attempt:" + DAY,))
                self.extra.unlink(missing_ok=True)
                self.assertIs(self.attempt(), self.status)
                self.assertEqual(close_review.read(self.db, DAY), self.review)
                self.t.check(False)
                self.still_original()
        self.assertEqual(self.request.call_count, 2)

    def test_enforce_actual_exchange_checkpoint_even_if_cache_says_final(self):
        for when in ("2026-12-31T06:00", "2026-12-31T13:29"):
            self.assertIs(self.attempt(now=utc(when)), self.status)
        self.request.assert_not_called()
        self.attempt(now=utc("2026-12-31T13:30"))
        self.request.assert_called_once()
        self.t.check(True)

    def test_next_open_skips_holiday_and_weekend_and_closes_the_window(self):
        for when, due in (
            ("2026-12-31T23:00", False),
            ("2027-01-01T13:30", False),
            ("2027-01-04T13:29", False),
            ("2027-01-04T13:30", True),
            ("2027-01-04T21:29", True),
            ("2027-01-04T21:30", False),
        ):
            self.assertEqual(retry.preview_precision.final_window("2026-12-31", utc(when).timestamp()), due)

    def test_failed_http_request_is_counted_once_but_does_not_change_review_clock(self):
        def limited(client, day, keys):
            client.attempts += 1
            raise sources.Unavailable("limited")

        status = dict(self.status, requests=10)
        with patch.object(sources.Feeds, "market_expansion", limited):
            self.assertEqual(self.attempt(status), dict(status, requests=11))
            self.assertIs(self.attempt(status), status)
        self.assertEqual(close_review.read(self.db, DAY), self.review)
        self.still_original()

    def test_old_metadata_is_not_enough_to_claim_a_new_market_observation(self):
        for values in ({"seq": self.review["seq"] + 1}, {"checked": True}):
            close_review.save(self.db, DAY, dict(self.review, **values))
            self.attempt()
        close_review.save(self.db, DAY, self.review)
        self.request.assert_not_called()
        self.still_original()

    def test_a_review_from_before_either_close_is_not_a_valid_checkpoint(self):
        for day, record in ((PRIOR, self.prior), (DAY, self.review)):
            with self.subTest(day=day):
                premature = int(utc(day + "T21:29").timestamp())
                close_review.save(self.db, day, dict(record, checked=premature))
                try:
                    self.assertIs(self.attempt(), self.status)
                    self.request.assert_not_called()
                finally:
                    close_review.save(self.db, day, record)
        self.still_original()

    def test_unfinished_stale_unmatched_or_previously_checked_sessions_do_not_download(self):
        for status in (
            dict(self.status, step=3),
            dict(self.status, day=PRIOR),
            dict(self.status, review={"market": "waiting"}),
        ):
            self.assertIs(self.attempt(status), status)
        for now in (utc("2026-12-30T21:29"), utc("2026-12-31T21:30"), utc("2027-01-01T14:30")):
            self.assertIs(self.attempt(now=now), self.status)
        for changes in (
            {"step": 3},
            {"checked": int(self.now.timestamp()) + 1},
            {"identity": "other"},
            {"conflicts": {KEY: "disputed"}, "conflictIds": {KEY: self.t.sid}},
        ):
            close_review.save(self.db, DAY, dict(self.review, **changes))
            self.attempt()
        close_review.save(self.db, DAY, self.review)
        with patch.dict(self.snap.items[KEY], securityId="retired"):
            self.attempt()
        with patch.dict(self.snap.trades, {KEY: self.snap.trades[KEY][-1:]}):
            self.attempt()
        with store.writer_lock(self.snap.dbfile):
            self.attempt()
        for field in ("market_expansion:", "market_expansion_attempt:"):
            with self.db:
                self.db.execute("INSERT INTO metadata VALUES(?,?)", (field + PRIOR, "{}"))
            self.attempt()
            with self.db:
                self.db.execute("DELETE FROM metadata WHERE name=?", (field + PRIOR,))
        self.request.assert_not_called()
        self.still_original()

    def test_matching_price_alone_does_not_prove_a_return(self):
        for changes in (
            {"name": "Other Inc."},
            {"volume": "2492"},
            {"netchange": "0.001"},
            {"pctchange": "-5.117%"},
            {"lastsale": "0.2465"},
            {"netchange": "1e999999"},
        ):
            with self.subTest(changes=changes):
                self.t.publish(**changes)
                self.attempt()
        self.request.assert_not_called()
        self.still_original()

    def test_wrong_version_horizon_id_or_archive_drops_only_this_comparison(self):
        self.attempt()
        self.t.check(True)
        full = close_review.read(self.db, DAY)
        proof = full["previousPrices"]
        for changes in (
            {"day": PRIOR},
            {"anchor": DAY},
            {"issues": {KEY: "old"}},
            {"at": True},
            {"at": full["checked"] + 1},
            {"at": full["checked"] - 1},
            {"base": "1" * 64},
            {"expanded": "../"},
            {"current": "2" * 64},
        ):
            with self.subTest(changes=changes):
                self.t.review(DAY, previousPrices=dict(proof, **changes))
                self.assertIn(OTHER, self.t.check(False)["preciseMoves"])
        close_review.save(self.db, DAY, full)
        self.extra.write_bytes(b"not the saved bytes")
        self.assertIn(OTHER, self.t.check(False)["preciseMoves"])
        self.extra.write_bytes(self.new)
        self.t.check(True)
        self.t.review(
            PRIOR, conflictIds={KEY: self.t.sid}, conflicts={KEY: "prior close"}, conflictFields={KEY: ["c"]}
        )
        self.t.check(False)

    def test_only_an_online_actions_wait_reaches_the_probe(self):
        root = self.snap.dbfile.parent.parent
        self.enterContext(patch.object(once, "DATA", root))
        self.enterContext(patch.object(once, "recover_previous", return_value=self.snap))
        self.enterContext(patch.object(once, "recheck_absences", side_effect=lambda snap, status, root: status))
        self.enterContext(patch.object(once.market_cap, "ensure_backup"))
        self.enterContext(patch.object(once.market_cap, "revalidate_stored"))
        self.enterContext(patch.object(once.DailyUpdater, "run", return_value=True))
        self.enterContext(patch.object(once.DailyUpdater, "status", side_effect=lambda: deepcopy(self.status)))
        self.enterContext(patch.object(once, "closed_status", side_effect=lambda *args: deepcopy(self.status)))
        ready = SimpleNamespace(result={"signature": "complete"})
        screen = self.enterContext(patch.object(once, "screen_once", return_value=ready))
        once.update_once(self.snap, self.now)
        self.request.assert_not_called()
        screen.side_effect = once.screener.ActionsPending(DAY, PRIOR, {})
        with self.assertRaises(once.screener.ActionsPending):
            once.update_once(self.snap, self.now, offline=True)
        self.request.assert_not_called()
        _, status, pending = once.update_once(self.snap, self.now)
        self.assertIsInstance(pending, once.screener.ActionsPending)
        self.assertEqual(status["review"]["checked"], int(self.now.timestamp()))
        self.request.assert_called_once()
        self.t.check(True)
        self.still_original()
