"""A restored database may have the review receipt but be missing its bar."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

import close_review
import market_cap
import test_daily_recovery as recovery
import test_preview_listing_changes as preview
import test_volume_review as volume
from test_market_cap import feed, quote
from test_updates import make_bar


class RetainedReviewTests(TestCase):
    def setUp(self):
        f = self.f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        k = self.key = f.key
        self.sid = f.job.identities[k].sid
        self.prior = dict(step=2, conflicts={k: "Nasdaq 与本地收盘价不符"},
                          conflictIds={k: self.sid}, conflictFields={k: ["c"]},
                          sourceFields={k: {"nasdaq": ["c"]}}, nasdaqDisputes={k: [15, 12345]})
        self.ref = replace(make_bar(k, f.day), source="marketparquet")

    def check_preserved(self, after):
        for name in ("conflicts", "conflictFields", "conflictIds", "sourceFields", "nasdaqDisputes"):
            self.assertEqual(after[name], self.prior[name])

    def test_first_download_and_cache_cannot_erase_an_unresolved_price(self):
        f = self.f
        close_review.save(f.db, f.day, self.prior.copy())
        f.feed.market_ready = True
        f.feed.gap = self.key
        for step in (3, 4):
            p = f.plan(checkpoint=True, finalizing=step == 4)
            p.stocks(f.feed, f.day, audit=True)
            self.assertIn(self.key, p.missing)
            self.assertNotIn(f.pref, p.missing)
            prior = close_review.read(f.db, f.day)
            f.job.review_day(f.db, f.day, step, prior, f.stamp + step, True, p, f.feed)
            after = close_review.read(f.db, f.day)
            self.check_preserved(after)
            self.assertEqual(after["compared"], 0)
            self.assertEqual(after["step"], step)
        self.assertEqual(sum(c[0] == "market" for c in f.feed.calls), 1)

    def test_absent_bar_cannot_sign_receipt_even_if_new_quote_agrees_with_market_file(self):
        f, k = self.f, self.key
        quote = {k: [self.ref.close, self.ref.volume]}
        after = close_review.compare(f.job, f.db, f.day, [self.ref], prior=self.prior, secondary=quote,
                                     fresh_late=(quote, f.stamp, {}))
        self.check_preserved(after)
        self.assertNotIn("screenReceipts", after)
        self.assertEqual(after["compared"], 0)

    def test_a_different_security_does_not_inherit_the_old_dispute(self):
        f, k = self.f, self.key
        other = dict(self.prior, conflictIds={k: "retired"})
        after = close_review.compare(f.job, f.db, f.day, [self.ref], prior=other)
        for field in ("conflicts", "conflictFields", "conflictIds", "sourceFields", "nasdaqDisputes"):
            self.assertFalse(after[field])

    def test_restored_bar_can_be_compared_after_a_temporary_hold(self):
        f, k = self.f, self.key
        f.plan().save([make_bar(k, f.day)])
        quote = {k: [self.ref.close, self.ref.volume]}
        with patch.object(f.job, "blocked", return_value=True):
            held = close_review.compare(f.job, f.db, f.day, [], prior=self.prior, secondary=quote)
        self.check_preserved(held)
        self.assertEqual(held["compared"], 0)
        after = close_review.compare(f.job, f.db, f.day, [self.ref], prior=held, secondary=quote,
                                     fresh_late=(quote, f.stamp, {}))
        self.assertEqual(after["compared"], 1)
        self.assertFalse(after["conflicts"])
        self.assertFalse(after["nasdaqDisputes"])
        self.assertEqual(after["screenReceipts"][k]["securityId"], self.sid)

    def test_legacy_receipt_is_preserved_without_inventing_an_identity_or_new_objection(self):
        f = self.f
        prior = {"conflicts": {f.key: "日文件与本地最高价不符"}}
        after = close_review.compare(f.job, f.db, f.day, [self.ref], prior=prior)
        self.assertEqual(after["conflicts"], prior["conflicts"])
        for field in ("conflictFields", "conflictIds", "sourceFields", "nasdaqDisputes"):
            self.assertFalse(after[field])

    def test_no_previous_day_claim_without_a_dated_sale(self):
        f, k = self.f, self.key
        for proof in (None, "bad", {}, {"previous": 12}, {"previous": f.day},
                      {"securityId": self.sid, "previous": "2026-02-31"}):
            with self.subTest(proof=proof):
                record = dict(cta=dict(day=f.day, previous={k: proof}))
                close_review.save(f.db, f.day, record)
                self.assertIn(k, close_review.prior_only(record, book=f.job.identities))
                self.assertNotIn(k, close_review.conflicts(record, book=f.job.identities))
                self.assertFalse(close_review.prior_dates(f.path, f.job.identities, f.day))
                f.job.report(f.db, f.day, f.now, f.now, 0, schedule=f.schedule)
                report = f.job.status()["review"]
                self.assertNotIn(k, report["priorCloseOnly"])
                self.assertNotIn(k, report["conflicts"])
                self.assertEqual(close_review.read(f.db, f.day), record)


class PerSymbolChecks(TestCase):
    def test_malformed_tape_entry_is_neither_a_price_nor_a_batch_failure(self):
        c = preview.PreviewListingChanges()
        self.addCleanup(c.doCleanups)
        c.prepare()
        f, k, day = c.f, preview.SLGL, preview.THU
        review = close_review.read(f.db, day)
        for proof in (None, {}, {"securityId": c.sids[k]}, {"previous": "not-a-day"}):
            close_review.save(f.db, day, dict(review, cta={"day": day, "previous": {k: proof}}))
            f.reload()
            packet = preview.packet(c.build()[1])
            self.assertNotIn(k, packet["rows"])
            self.assertNotIn(k, packet.get("isolatedCloses", {}))
            self.assertIn(preview.LGCY, packet["rows"])
            self.assertEqual(set(packet["pendingAdjustments"]), {preview.SLBT})

    def test_one_bad_share_count_does_not_cancel_a_valid_cap_batch(self):
        c = preview.PreviewListingChanges()
        self.addCleanup(c.doCleanups)
        c.prepare()
        f, k, day = c.f, preview.SLGL, preview.THU
        raw = feed(*(quote(s[2:], item["name"], "$" + str(item["close"]), "500")
                     for s, item in f.snap.items.items() if s.startswith("s:")), asof=day)
        before = market_cap._validate(f.snap, day, raw)["entries"]
        self.assertEqual(len(before), 4)
        with f.db:
            f.db.execute("UPDATE bars SET volume='missing' WHERE ticker=? AND day=?", (k, day))
        f.reload()
        after = market_cap._validate(f.snap, day, raw)
        self.assertEqual(after["entries"], {s: v for s, v in before.items() if s != k})
        self.assertEqual(after["skipped"][k], "missing_or_invalid_session")

    def test_unreadable_candle_is_not_a_volume_correction_or_comparison(self):
        f = volume.VolumeReviewTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        original = dict(conflicts={f.key: "日文件与本地成交量不符"}, conflictFields={f.key: ["v"]},
                        conflictIds={f.key: f.book[f.key].sid})
        # SQLite may order text above numbers. Keep the original range
        # constraints in force, including when all four prices are text.
        for values in (("missing", 10, 12, 9, 11), (10000, 10, "missing", 9, 11),
                       (10000, "missing", "missing", "missing", "missing")):
            with self.subTest(values=values):
                with f.db:
                    f.db.execute("UPDATE bars SET volume=?,open=?,high=?,low=?,close=? WHERE ticker=?",
                                 (*values, f.key))
                self.assertEqual(f.confirm(), 0)
                f.feed.get.assert_not_called()
                result = close_review.compare(f.owner, f.db, f.early.day, [f.ref], prior=original)
                self.assertEqual(result["compared"], 0)
                self.assertEqual(result["conflicts"], original["conflicts"])
        with f.db:
            f.db.execute("UPDATE bars SET volume=10000,open=10,high=12,low=9,close=11 WHERE ticker=?", (f.key,))
        self.assertEqual(f.confirm(), 1)
