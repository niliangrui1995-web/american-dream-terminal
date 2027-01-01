"""A late independent price can confirm a return, never rewrite historical data."""

import json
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
from test_feed_budget import response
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
        self.get = sources.Feeds.get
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
        # The old pricing generation predates the separate share-class
        # annotation. All of its price fields must still replay exactly.
        self.assertEqual(before.pop("listingChanges"), {"s:SLBT": [
            before["rows"]["s:SLBT"][0], DAY, "SL Science Holding Limited - Ordinary Shares",
            "Nasdaq", "SL Science Holding Limited - Class A Ordinary Shares", "Nasdaq"]})
        self.assertEqual(t.read(original_pricing=True), before)

    def test_current_day_supplement_may_supply_the_second_observation(self):
        _, _, proof = self.t.retain_append(DAY)
        self.t.save_append(DAY, proof)
        self.t.check(False)
        self.attempt()
        self.t.check(True)
        self.still_original()

    def outcome(self):
        row = self.db.execute("SELECT value FROM metadata WHERE name=?", ("preview_price_result:" + DAY,)).fetchone()
        return json.loads(row[0])

    def test_unavailable_defers_one_retry_without_losing_neighbor_or_redating(self):
        before = self.t.check(False)
        self.request.side_effect = sources.Unavailable("limited")
        self.assertIs(self.attempt(), self.status)
        first = self.outcome()
        self.assertEqual(first, {"at": int(self.now.timestamp()), "anchor": PRIOR, "attempt": 1,
                                 "result": "unavailable"})
        self.request.side_effect = None
        self.attempt(now=self.now + timedelta(seconds=3599))
        self.request.assert_called_once()
        self.assertEqual(self.t.check(False), before)
        self.assertIn(OTHER, before["preciseMoves"])
        self.assertEqual(close_review.read(self.db, DAY), self.review)
        later = self.now + timedelta(hours=1)
        self.attempt(now=later)
        self.assertEqual(self.outcome(), {"at": int(later.timestamp()), "anchor": PRIOR, "attempt": 2,
                                          "result": "verified", "previous": first})
        self.assertEqual(close_review.read(self.db, DAY)["previousPrices"]["at"], int(later.timestamp()))
        self.t.check(True)
        self.attempt(now=later + timedelta(hours=2))
        self.assertEqual(self.request.call_count, 2)
        self.still_original()

    def test_legacy_attempt_without_a_receipt_can_recover_on_the_next_job(self):
        old = utc("2026-12-31T18:38")
        with self.db:
            self.db.execute("INSERT INTO metadata VALUES(?,?)",
                            ("preview_price_attempt:" + DAY, str(int(old.timestamp()))))
        self.attempt(now=old + timedelta(minutes=5))
        self.request.assert_not_called()
        self.attempt(now=utc("2026-12-31T20:00"))
        self.request.assert_called_once()
        self.assertEqual(self.outcome()["previous"]["result"], "unknown")
        self.assertEqual(self.outcome()["attempt"], 2)
        self.t.check(True)
        self.still_original()

    def test_http_limit_is_diagnostic_only_and_server_retry_time_is_respected(self):
        limited = response(b"", 429)
        limited.headers["Retry-After"] = "Thu, 31 Dec 2026 15:16:05 GMT"
        with patch.object(sources.Feeds, "get", self.get), patch.object(
                once.requests.Session, "get", side_effect=[limited, response(self.new)]) as http:
            self.attempt()
            first = self.outcome()
            stamp = utc("2026-12-31T15:16") + timedelta(seconds=5)
            self.assertEqual((first["result"], first["http"], first["retryAt"]),
                             ("unavailable", 429, int(stamp.timestamp())))
            self.attempt(now=stamp - timedelta(seconds=1))
            http.assert_called_once()
            self.assertEqual(close_review.read(self.db, DAY), self.review)
            self.attempt(now=stamp)
            self.assertEqual(http.call_count, 2)
            self.assertEqual(self.outcome()["previous"], first)
        self.t.check(True)
        self.still_original()

    def test_retry_after_delay_has_a_safe_minimum_and_never_logs_response_content(self):
        with patch.object(sources.time, "time", return_value=1234.7):
            self.assertEqual(sources._retry_at("7200"), 8435)
            for value in ("-2", "tomorrow", "", None):
                self.assertEqual(sources._retry_at(value), 0)
        body = b"<html>unexpected body</html>"
        with patch.object(sources.Feeds, "get", self.get), patch.object(
                once.requests.Session, "get", return_value=response(body)), self.assertLogs("daily", "WARNING") as log:
            self.attempt()
        self.assertEqual((self.outcome()["result"], self.outcome()["http"]), ("unavailable", 200))
        self.assertNotIn("unexpected body", str(self.outcome()) + str(log.output))
        self.assertEqual(close_review.read(self.db, DAY), self.review)

    def test_retry_requires_a_current_candidate_and_a_still_open_final_window(self):
        self.request.side_effect = sources.Unavailable("network")
        self.attempt()
        first = self.outcome()
        self.request.side_effect = None
        later = self.now + timedelta(hours=2)
        with patch.dict(self.snap.items[KEY], securityId="new"):
            self.attempt(now=later)
        self.attempt(now=utc("2026-12-31T21:30"))
        self.request.assert_called_once()
        self.assertEqual(self.outcome(), first)
        self.assertEqual(close_review.read(self.db, DAY), self.review)
        self.still_original()

    def test_second_failure_ends_the_budget_and_does_not_reclassify_a_stock(self):
        before = self.t.check(False)
        self.request.side_effect = [sources.Unavailable("network"), (b"PAR1badPAR1", {})]
        for hours in (0, 1, 2, 5, 7):
            self.assertIs(self.attempt(now=self.now + timedelta(hours=hours)), self.status)
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(self.outcome()["result"], "invalid")
        self.assertEqual(self.t.check(False), before)
        self.assertEqual(close_review.read(self.db, DAY), self.review)
        self.still_original()

    def test_no_new_observations_is_a_completed_check_not_a_source_failure(self):
        self.request.return_value = self.original, {}
        self.attempt()
        self.assertEqual(self.outcome()["result"], "unchanged")
        self.attempt(now=self.now + timedelta(hours=2))
        self.request.assert_called_once()
        self.assertEqual(close_review.read(self.db, DAY), self.review)
        self.t.check(False)
        self.still_original()

    def test_incomplete_or_mismatched_markers_never_authorize_extra_calls(self):
        ts = int(self.now.timestamp())
        old = {"at": ts, "anchor": PRIOR, "attempt": 1, "result": "started"}
        with self.db:
            self.db.execute("INSERT INTO metadata VALUES(?,?)", ("preview_price_attempt:" + DAY, str(ts)))
        later = self.now + timedelta(hours=2)
        for raw in ("{", "null", '{"attempt":1,"attempt":1}', *(
                json.dumps(dict(old, **delta)) for delta in [
                    {"at": ts - 1}, {"attempt": True}, {"attempt": 2}, {"previous": {}}, {"retryAt": "never"},
                    {"anchor": DAY}, {"result": "no_match"}, {"result": "verified"}, {"result": "unchanged"}])):
            with self.subTest(raw=raw):
                with self.db:
                    self.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", ("preview_price_result:" + DAY, raw))
                self.attempt(now=later)
                self.request.assert_not_called()
        # A crash after reserving the first call still has a bounded recovery path.
        with self.db:
            retry._save_attempt(self.db, DAY, old)
        self.attempt(now=later)
        self.request.assert_called_once()
        self.assertEqual(self.outcome()["attempt"], 2)
        self.t.check(True)
        self.still_original()

    def test_new_file_must_verify_its_price_and_not_replace_a_previous_row(self):
        # A well-formed later print is still not proof of the required prior.
        self.t.market(PRIOR, 0.2346, 905)
        self.request.return_value = self.path.read_bytes(), {}
        self.path.write_bytes(self.original)
        self.attempt()
        self.assertEqual(self.outcome()["result"], "no_match")
        self.attempt(now=self.now + timedelta(hours=2))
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
                    self.db.execute("DELETE FROM metadata WHERE name IN (?,?)",
                                    ("preview_price_attempt:" + DAY, "preview_price_result:" + DAY))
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
