"""Single-issue price arithmetic while the corporate-action ledger is delayed."""
import hashlib
import unittest

import close_preview
import close_review
import cloud_once as once
import preview_source
from screen_data import save_json
import test_continuous_preview as continuous
from test_market_cap import feed, quote
import test_preview_rebuild as rebuild
from test_screen_data import save_events
import test_preview_trail as trail
from test_when_issued_history import DAY, FIRST


K = "s:AAPL"


class SourceComparisons(unittest.TestCase):
    def setUp(self):
        self.edge = f = rebuild.PreviewRebuild()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.sid = f.f.first[K].sid
        self.home = f.f.home
        self.raw = [self.sid, FIRST, 12, DAY, 14]

    def read(self):
        f = self.edge
        return rebuild.packet(close_preview.build(f.snap, f.status, f.pending, f.base, f.now,
                                                  book=once.Actions(self.home))[1])

    def publish(self, pending=False, **fields):
        f = self.edge
        row = dict(quote("AAPL", "Apple Inc.", "$14", "2000"), netchange="2.00", pctchange="16.667%")
        row.update(fields)
        raw = feed(row, asof=DAY)
        path = f.nasdaq.with_name("pending-volume.json") if pending else f.nasdaq
        stamp = "2026-12-31T03:00:01+00:00" if pending else "2026-12-31T03:00:00+00:00"
        save_json(path, dict(day=DAY, captured=stamp, verified=not pending, transport="direct",
                             identityRevision=str(f.snap.issue_stamp), volumeRevision=f.snap.volume_revision,
                             payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest()))

    def late(self, day, sid, **fields):
        entry = dict(securityId=sid, captured=int(self.edge.now.timestamp()) - 300, **fields)
        entries = {K: entry}
        save_json(close_review.late_path(self.home, day), dict(
            day=day, entries=entries, digest=close_review.evidence_digest([day, entries])))
        return entry

    def assertSource(self, expected=True):
        data = self.read()
        self.assertIn(K, data["rows"])
        self.assertNotIn(K, data.get("moves", {}))
        self.assertNotIn(K, data.get("preciseMoves", {}))
        self.assertEqual(data.get("sourceMoves", {}).get(K), self.raw if expected else None)
        self.assertTrue(data["sourceMoves"].keys() - {K})

    def test_absent_batch_or_volume_difference_never_pretends_to_be_a_provider_move(self):
        old = self.read()
        self.assertNotIn("pendingAdjustments", old)
        self.assertIn(K, old["moves"])
        self.assertNotIn(K, old["sourceMoves"])
        self.publish(pending=True, volume="2300")
        self.assertSource()
        save_json(self.edge.nasdaq, {})
        self.assertSource()
        self.publish(pending=True, netchange="2.01")
        self.assertSource(False)
        self.publish(pending=True, name="Somebody Else Inc.", netchange="-8")
        self.assertSource()

    def test_positive_price_disagreement_only_affects_the_matching_listing(self):
        for change in (dict(netchange="1.98"), dict(pctchange="-16.667%"),
                       dict(lastsale="$14.0200000"), dict(lastsale="$14.02 ")):
            with self.subTest(change):
                self.publish(**change)
                self.assertSource(False)
        self.publish(name="Another Inc.", netchange="1.92")
        self.assertSource()
        self.publish(name="Apple Inc. Class B Common Stock", netchange="1.92")
        self.assertSource()
        self.assertTrue(preview_source._different({"lastsale": "$1,400.02"}, 1200., 1400.))
        self.assertFalse(preview_source._different({"lastsale": "$14", "netchange": "0"}, 14., 14.))

    def test_small_punctuation_differences_do_not_hide_a_real_objection(self):
        local = "Issuer, Inc. - 7.25% Series A Preferred Stock 1/1,000th"
        remote = "Issuer Inc. 7.25% Series A Preferred Stock 1/1000th"
        self.assertTrue(preview_source._same(local, {"name": remote}))
        for other in ("Issuer B", remote.replace("7.25", "725"), remote.replace(" A ", " B ")):
            self.assertFalse(preview_source._same(local, {"name": other}))

    def test_acknowledged_observation_stays_cleared_after_the_source_rolls(self):
        f = self.edge
        self.publish(netchange="2.01")
        entry = self.late(DAY, self.sid, c=[14, 15])
        self.assertSource(False)
        review = close_review.read(f.f.db, DAY)
        receipt = dict(securityId=self.sid, captured=int(f.now.timestamp()) - 60,
                       proof=close_review.evidence_digest([DAY, K, entry]),
                       quote=close_review.evidence_digest((14., 2000)))
        review["screenReceipts"] = {K: receipt}
        close_review.save(f.f.db, DAY, review)
        self.assertSource()
        save_json(f.nasdaq, {})
        self.assertSource()
        receipt["quote"] = close_review.evidence_digest((15., 2000))
        close_review.save(f.f.db, DAY, review)
        self.assertSource(False)
        receipt["securityId"] = "previous"
        close_review.save(f.f.db, DAY, review)
        self.assertSource(False)
        self.publish()
        self.assertSource(False)
        save_json(f.nasdaq, {})
        self.late(DAY, "previous", c=[14, 15])
        self.assertSource()

    def test_same_instant_receipt_requires_exact_observation_even_with_volume_difference(self):
        f = self.edge
        self.publish(volume="2002")
        review = close_review.read(f.f.db, DAY)
        receipt = dict(securityId=self.sid, captured=1798686000,
                       quote=close_review.evidence_digest((14., 2002)))
        review["screenReceipts"] = {K: receipt}
        close_review.save(f.f.db, DAY, review)
        self.assertSource()
        receipt["quote"] = close_review.evidence_digest((14., 2003))
        close_review.save(f.f.db, DAY, review)
        self.assertSource(False)

    def test_base_acknowledgement_must_match_both_identity_and_price(self):
        f = self.edge
        save_json(f.nasdaq, {})
        entry = self.late(FIRST, self.sid, c=[12, 13])
        review = close_review.read(f.f.db, FIRST)
        for sid, price in (("previous", 12.), (self.sid, 12.02), (self.sid, 12.)):
            with self.subTest(sid=sid, price=price):
                review["screenReceipts"] = {K: dict(
                    securityId=sid, captured=entry["captured"] + 1,
                    proof=close_review.evidence_digest([FIRST, K, entry]),
                    quote=close_review.evidence_digest((price, 2000)))}
                close_review.save(f.f.db, FIRST, review)
                self.assertSource(sid == self.sid and price == 12.)

    def test_volume_dispute_needs_the_same_base_price_and_a_positive_share_count(self):
        f = self.edge
        save_json(f.nasdaq, {})
        review = close_review.read(f.f.db, FIRST)
        review.update(conflicts={K: "volume"}, conflictIds={K: self.sid}, conflictFields={K: ["v"]})
        for observation in ([12, 2300], [12.05, 2300], [12, 0], [12], ["n/a", "?"]):
            with self.subTest(observation):
                review["nasdaqDisputes"] = {K: observation}
                close_review.save(f.f.db, FIRST, review)
                self.assertSource(observation == [12, 2300])

    def test_direct_nasdaq_comparison_obeys_dated_price_objections_only(self):
        f = self.edge
        review = close_review.read(f.f.db, FIRST)
        review.update(conflicts={K: "dispute"}, conflictIds={K: self.sid})
        for fields in (["v"], ["h", "l"], ["c"], ["v", "c"]):
            review["conflictFields"] = {K: fields}
            close_review.save(f.f.db, FIRST, review)
            if "c" in fields:
                self.assertSource(False)
            else:
                self.assertIn(K, self.read()["moves"])
        review["conflictIds"][K] = "previous"
        close_review.save(f.f.db, FIRST, review)
        self.assertIn(K, self.read()["moves"])
        self.late(FIRST, self.sid, c=[12, 13])
        self.assertSource(False)
        self.late(FIRST, self.sid, v=[2000, 2200])
        self.assertIn(K, self.read()["moves"])

    def test_price_checks_separate_issuer_and_share_count_from_close(self):
        save_json(self.edge.nasdaq, {})
        for day in (FIRST, DAY):
            self.late(day, self.sid, v=[2000, 3000])
            self.assertSource()
            self.late(day, self.sid, v=[2000, 0])
            self.assertSource(False)
            self.late(day, self.sid, c=[12, 15])
            self.assertSource(False)
            self.late(day, "previous", c=[12, 15])
            self.assertSource()
        archive = self.home / "closing_quotes" / (FIRST + ".json")
        record = dict(asof=FIRST, price=15, volume=1500, time=FIRST + " 16:00:01",
                      source="tencent_us", securityId="previous")
        save_json(archive, {"AAPL": record})
        self.assertSource()
        save_json(archive, {"AAPL": dict(record, securityId=self.sid)})
        self.assertSource(False)
        save_json(archive, {"AAPL": dict(record, securityId=self.sid, price=12)})
        self.assertSource()
        self.edge.quotes["AAPL"]["price"] = 14.05
        self.assertSource(False)

    def test_split_cannot_create_a_1x_return_even_if_action_evidence_conflicts(self):
        for factor, pending in (("5:6", True), ("1:2", False)):
            with self.subTest(factor):
                save_events(self.home, splits=[("AAPL", DAY, factor)], end=FIRST)
                self.publish()
                self.assertSource(False)
                self.assertEqual(self.read().get("pendingAdjustments", {}).get(K),
                                 [self.sid, [[DAY, "split"]]] if pending else None)
                save_json(self.edge.nasdaq, {})
                self.assertSource(False)
        save_events(self.home, cash=[("AAPL", DAY, .1)], end=FIRST)
        self.publish()
        data = self.read()
        self.assertEqual(data["pendingAdjustments"], {K: [self.sid, [[DAY, "cash"]]]})
        self.assertIn(K, data["moves"])
        self.assertNotIn(K, data["sourceMoves"])


class RollingSource(unittest.TestCase):
    def test_roll_uses_immediate_prior_and_preserves_every_existing_field(self):
        edge = continuous.ContinuousPreview()
        self.addCleanup(edge.doCleanups)
        edge.setUp()
        f = edge.f
        f.screen.mkdir(exist_ok=True)
        save_events(f.screen, cash=[("AAPL", trail.MIDDLE, .1)], end=trail.BASE)
        old, blob, _ = edge.build()
        summary, enriched, _ = close_preview.build(f.snap, edge.status, edge.pending, edge.before, edge.now,
                                                    book=once.Actions(f.screen))
        data = rebuild.packet(enriched)
        self.assertEqual(once._prior_comparisons(enriched), rebuild.packet(blob))
        self.assertEqual(data["pendingAdjustments"][trail.A][1], [[trail.MIDDLE, "cash"]])
        self.assertEqual(set(data["sourceMoves"]), {trail.B})
        prev = data["trail"][-1]["rows"][trail.B][7]
        self.assertEqual(data["sourceMoves"][trail.B], [f.book[trail.B].sid, trail.MIDDLE, prev,
                                                       trail.END, data["rows"][trail.B][7]])
        self.assertTrue(once._same_original_moves(f.snap, f.screen, summary, old, enriched, edge.status))
        for field in ("rows", "moves", "trail", "sourceMoves", "pendingAdjustments"):
            with self.subTest(field):
                altered = once.blocks.frame({"bars": once.blocks.pack(once.encode(dict(data, **{field: {}})))})
                active = dict(old, digest=once.blocks.digest(altered))
                self.assertFalse(once._same_original_moves(f.snap, f.screen, summary, active, enriched, edge.status))
