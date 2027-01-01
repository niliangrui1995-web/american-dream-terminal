"""Rejected quotes and unrelated issuers cannot discredit a verified daily row."""
from datetime import timedelta
import json
from threading import Event
import unittest
from unittest.mock import Mock

import close_review
from daily_sources import Feeds
import daily_store as store
import session_evidence
import test_daily_recovery as samples
from test_close_sequence import quote
from test_session_evidence import NOW, rss
from test_tencent_daily import packet
from test_updates import NEXT, make_bar


class DailyEvidence(unittest.TestCase):
    def setUp(self):
        self.f = f = samples.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.sid = f.job.identities[f.key].sid
        self.plan = f.plan(checkpoint=True)
        self.plan.save(make_bar(k, NEXT) for k in self.plan.missing if k != f.key)

    def report(self, **verdict):
        f = self.f
        close_review.save(f.db, NEXT, verdict)
        f.job.report(f.db, NEXT, f.now + timedelta(hours=8), f.now, 0, schedule=f.schedule)
        self.assertEqual(close_review.read(f.db, NEXT), verdict)
        return f.job.status()

    def test_retired_issuer_cannot_reopen_a_filled_day_or_invent_a_dispute(self):
        key = self.f.key
        self.plan.save([make_bar(key, NEXT)])
        old = {key: {"securityId": "retired"}}
        status = self.report(conflicts={key: "price"}, conflictIds={key: "retired"}, zeroPending=old,
                             cta={"day": NEXT, "previous": {key: dict(old[key], previous="2026-12-24")}})
        self.assertEqual(status["phase"], "current")
        self.assertFalse(status["missingSymbols"] or status["gapReasons"])
        self.assertEqual(status["stocks"], status["stockTotal"])
        for name in ("conflicts", "priorCloseOnly", "zeroPending"):
            self.assertEqual(status["review"][name], [])

    def test_each_source_needs_its_own_binding_to_dismiss_an_objection(self):
        key = self.f.key
        for proof in ({"securityId": self.sid}, {}, None):
            status = self.report(conflicts={key: "old"}, conflictIds={key: "retired"},
                                 zeroPending={key: proof})
            self.assertEqual(status["review"]["zeroPending"], [key])
            self.assertEqual(status["gapReasons"], {"conflict": [key]})
        for ids in ({}, {key: self.sid}):
            status = self.report(conflicts={key: "price"}, conflictIds=ids,
                                 zeroPending={key: {"securityId": "retired"}})
            self.assertEqual(status["review"]["conflicts"], [key])
            self.assertEqual(status["review"]["zeroPending"], [])
            self.assertEqual(status["gapReasons"], {"conflict": [key]})

    def test_unbound_tape_objection_is_retained_without_assigning_it_to_an_issuer(self):
        f = self.f
        status = self.report(cta={"day": NEXT, "previous": {f.key: {"previous": "2026-12-24"}}})
        self.assertEqual(status["review"]["conflicts"], [f.key])
        self.assertEqual(close_review.prior_dates(f.path, f.job.identities, NEXT), {})

    def recover(self, *lines, archive=True, shares=12345, name="Apple Inc.", previous=None):
        f = self.f
        if archive:
            f.write_close(time=NEXT+" 16:00:03")
        if previous:
            self.plan.record([f.key], "daily", previous, 60)
        feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(feed.close)
        candle = packet("AAPL.OQ", name, day=[[NEXT, "10", "11", "12", "9", str(shares)]])
        payload = json.dumps({"code": 0, "data": {"usAAPL.OQ": candle}}).encode()
        feed.get = Mock(side_effect=[(b"\n".join(lines), {}), (payload, {})])
        self.plan.stocks(feed, NEXT)
        self.assertEqual(self.plan.checked[f.key, "quote"][0], "mismatch")
        self.assertFalse(store.read_rows(f.key, path=f.path))
        self.assertIn(f.key, feed.rejected_quotes)
        self.assertNotIn(b"v_usAAPL", b"".join(feed.closing_batches))
        self.plan.stock_history(feed, NEXT)
        return feed, store.read_rows(f.key, path=f.path)

    def test_older_identical_print_does_not_veto_a_separately_verified_day(self):
        feed, rows = self.recover(quote())
        self.assertEqual(rows, [(NEXT, 10, 12, 9, 11, 12345, "tencent")])
        self.assertEqual([c.args[0] for c in feed.get.call_args_list], ["腾讯收盘", "腾讯日线"])

    def test_unrelated_venue_does_not_veto_a_valid_day_or_prove_a_trade(self):
        f = self.f
        feed, rows = self.recover(quote(volume=5).replace(b"AAPL.OQ", b"AAPL.N"), archive=False)
        self.assertEqual(rows, [(NEXT, 10, 12, 9, 11, 12345, "tencent")])
        self.assertFalse(session_evidence.dated_prints(f.root / "screening", NEXT, f.job.identities, {f.key}))
        self.assertEqual(feed.get.call_count, 2)

    def test_fresh_foreign_venue_can_reopen_a_legacy_unverified_close(self):
        feed, rows = self.recover(quote(volume=5).replace(b"AAPL.OQ", b"AAPL.N"),
                                  archive=False, previous="close_conflict")
        self.assertEqual(rows, [(NEXT, 10, 12, 9, 11, 12345, "tencent")])
        self.assertEqual(feed.get.call_count, 2)

    def test_a_real_objection_survives_a_missing_day_and_an_unrelated_quote(self):
        k = self.f.key
        self.plan.record([k], "quote", "mismatch", 0, refusals={k: {"price_or_size"}})
        feed, rows = self.recover(quote(volume=5).replace(b"AAPL.OQ", b"AAPL.N"),
                                  archive=False, previous="absent")
        self.assertFalse(rows)
        self.assertEqual(feed.get.call_count, 1)
        self.assertEqual(self.plan.checked[k, "daily"][0], "close_conflict")
        self.assertIn("price_or_size", self.plan.checked[k, "quote_rejection"][0])

    def test_a_legacy_conflict_and_partial_trade_need_more_than_a_wrong_market(self):
        k = self.f.key
        self.plan.record([k], "quote_positive", self.sid, 0)
        feed, rows = self.recover(quote().replace(b"AAPL.OQ", b"AAPL.N"),
                                  archive=False, previous="close_conflict")
        self.assertFalse(rows)
        self.assertEqual(feed.get.call_count, 1)

    def test_unrelated_venue_cannot_erase_a_paired_no_trade_receipt(self):
        f = self.f
        self.plan.record([f.key], "quote", "empty", 0)
        feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(feed.close)
        feed.get = Mock(return_value=(quote().replace(b"AAPL.OQ", b"AAPL.N"), {}))
        self.plan.stocks(feed, NEXT)
        self.plan.stock_history(feed, NEXT)
        self.assertEqual(session_evidence.no_trade(f.db, NEXT, f.job.identities)[0], {f.key})
        self.assertEqual(self.plan.checked[f.key, "quote"][0], "empty")
        self.assertEqual(feed.get.call_count, 1)

    def test_rejected_quote_never_supplies_missing_daily_identity(self):
        feed, rows = self.recover(quote(), name="Different Corp")
        self.assertEqual(feed.get.call_count, 2)
        self.assertFalse(rows)

    def test_a_matching_old_quote_does_not_override_an_archived_quantity(self):
        _, rows = self.recover(quote(), shares=12344)
        self.assertFalse(rows)
        self.assertEqual(self.plan.checked[self.f.key, "daily"][0], "mismatch")

    def test_complete_old_quote_with_same_close_can_still_contradict_the_range(self):
        old = quote().split(b"~")
        old[33] = b"12.5"
        _, rows = self.recover(b"~".join(old))
        self.assertFalse(rows)
        self.assertEqual(self.plan.checked[self.f.key, "daily"][0], "mismatch")

    def test_missing_range_in_an_old_print_is_not_a_price_difference(self):
        _, rows = self.recover(quote(partial=True))
        self.assertEqual(rows, [(NEXT, 10, 12, 9, 11, 12345, "tencent")])

    def test_invalid_day_and_archive_absence_never_create_a_trade(self):
        _, rows = self.recover(quote(volume=5).replace(b"AAPL.OQ", b"AAPL.N"), archive=False,
                               name="Apple Inc. Class B")
        self.assertFalse(rows)
        self.assertFalse(session_evidence.no_trade(self.f.db, NEXT, self.f.job.identities)[0])

    def test_conflicting_print_even_beside_a_foreign_line_vetoes_the_daily_row(self):
        feed, rows = self.recover(quote().replace(b"AAPL.OQ", b"AAPL.N"), quote(),
                                  quote(at="16:00:03", volume=12346))
        self.assertFalse(rows)
        self.assertEqual(feed.get.call_count, 1)
        self.assertEqual(self.plan.checked[self.f.key, "daily"][0], "close_conflict")

    def test_old_identical_quote_does_not_clear_an_earlier_disagreement(self):
        feed, rows = self.recover(quote(), previous="close_conflict")
        self.assertFalse(rows)
        self.assertEqual(feed.get.call_count, 1)

    def test_only_a_dated_complete_halt_can_certify_a_new_listing(self):
        f = self.f
        def check(proof, *, strict=True):
            with f.db:
                f.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                             ("halts:" + NEXT, json.dumps({"proofs": {f.key: proof}})))
            return session_evidence.confirmed(f.db, NEXT, f.job.identities, strict=strict)

        for deleted in (False, True):
            parsed = session_evidence.parse_halts(rss(deleted=deleted), NEXT, NOW.timestamp(), deletions=deleted)
            original = dict(parsed[f.key], sid=self.sid)
            self.assertEqual(check(original), {f.key})
            legacy = {k: v for k, v in original.items() if k not in ("sha256", "at", "published")}
            self.assertEqual(check(legacy, strict=False), {f.key})
            self.assertFalse(check(legacy))
            for incomplete in (None, {}, {"sid": self.sid}, dict(original, start=None)):
                self.assertFalse(check(incomplete))
                self.assertFalse(check(incomplete, strict=False))
            for bad in (dict(code="T3"), dict(sid="former"), dict(symbol="BETA"), dict(sha256="not-a-hash"),
                        dict(at="08:30:00+00:00"), dict(at="25:00:00"), dict(start="2026-02-31"),
                        dict(start=NEXT, at="09:30:00"), dict(published=int(f.close.timestamp())-1),
                        dict(published=10**25), dict(published=True)):
                self.assertFalse(check(dict(original, **bad)), bad)
            self.assertEqual(bool(check(dict(original, start=NEXT, at="08:30:00"))), not deleted)
