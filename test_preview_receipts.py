"""A damaged or restored Nasdaq cache never supersedes a valid disagreement."""
from datetime import datetime
import hashlib
import unittest
from unittest.mock import patch

import preview_nasdaq
from screen_data import read_json, save_json
import test_preview_pairs as cases
import test_preview_source as single


KEY, PEER, DAY, PRIOR = cases.KEY, cases.PEER, cases.DAY, cases.PRIOR


class PreviewReceipts(unittest.TestCase):
    def setUp(self):
        self.c = c = cases.IndependentPairs()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.folder = c.f.path.parent / "market_caps"
        self.saved = self.folder / "preview-evidence"

    def fixture(self, *, pending=False):
        return self.folder / ("pending-volume.json" if pending else "source.json")

    def read(self, *, remember=False, allowed=False, is_close=True):
        packet = cases.packet(self.c.build(remember_quotes=remember)[1])
        self.assertIn(PEER, packet["isolatedMoves"])
        self.assertEqual(allowed, KEY in packet["isolatedMoves"])
        self.assertEqual(is_close, KEY in packet["isolatedCloses"])
        return packet

    def disagree(self, pending=False):
        self.c.batch(DAY, 12., pending=pending, netchange="-1", pctchange="-7.692%")

    def correct(self, pending=False):
        self.c.batch(DAY, 12., pending=pending, netchange="1", pctchange="9.091%")

    def at(self, clock, *, pending=False):
        path = self.fixture(pending=pending)
        save_json(path, dict(read_json(path), captured=DAY+"T"+clock+"+00:00"))

    def test_each_receipt_can_veto_after_restart_and_a_new_authenticated_record_can_correct_it(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                self.disagree(pending)
                if pending:
                    self.at("22:12:00", pending=True)
                expected = self.read(remember=True)
                path = self.fixture(pending=pending)
                rec = self.saved / path.name
                original = rec.read_bytes()
                save_json(path, dict(read_json(path), sha256="0"*64))
                self.assertEqual(self.read(), expected)
                self.assertEqual(self.read(remember=True), expected)
                self.assertEqual(rec.read_bytes(), original)
                path.unlink()
                self.assertEqual(self.read(), expected)
                self.correct(pending)
                self.at("22:13:00" if pending else "22:11:00", pending=pending)
                self.read(remember=True, allowed=True)
                path.unlink()
                self.read(allowed=True)
                self.assertNotEqual(rec.read_bytes(), original)

    def test_eligible_is_never_reconstructed_from_a_retained_copy_or_an_unverified_proposal(self):
        self.correct()
        self.read(remember=True, allowed=True)
        self.fixture().unlink()
        batch = preview_nasdaq.read_batch(self.c.f.snap, DAY, PRIOR)
        self.assertFalse(batch.verified)
        self.assertFalse(batch.eligible())
        self.assertIsNone(batch.captured)
        self.assertTrue(any(KEY in quotes for quotes, _ in batch.observations()))
        self.correct(True)
        self.read(allowed=True)
        self.assertFalse(preview_nasdaq.read_batch(self.c.f.snap, DAY, PRIOR).eligible())

    def test_replay_never_writes_and_broken_receipts_do_not_accuse_a_listing(self):
        self.disagree()
        self.read()
        self.assertFalse(self.saved.exists())
        self.read(remember=True)
        path = self.fixture()
        path.unlink()
        rec = self.saved / path.name
        stored = read_json(rec)
        for changes in (dict(verified=False), dict(identityRevision="different"), dict(volumeRevision=9),
                        dict(day=PRIOR), dict(previewDigest=""), dict(sha256="0"*64),
                        dict(captured=PRIOR+"T23:00:00+00:00")):
            save_json(rec, dict(stored, **changes))
            self.read(allowed=True)
        rec.write_bytes(b"{")
        self.read(allowed=True)
        self.disagree()
        self.read(remember=True)
        path.unlink()
        self.read()

    def test_current_disagreement_survives_an_unwritable_backup_without_blocking_peers(self):
        self.disagree()
        with patch.object(preview_nasdaq.screen_data, "atomic", side_effect=PermissionError):
            with self.assertLogs("daily", "WARNING"):
                self.read(remember=True)
        self.assertFalse(self.saved.exists())

    def test_lost_primary_and_pending_remain_distinct_and_an_earlier_pending_cannot_veto_a_newer_record(self):
        self.disagree()
        self.correct(True)
        expected = self.read(remember=True)
        self.fixture().unlink()
        self.fixture(pending=True).unlink()
        self.assertEqual(self.read(), expected)
        self.correct()
        self.disagree(True)
        self.read(remember=True)
        self.fixture(pending=True).unlink()
        self.read()
        path = self.fixture()
        save_json(path, dict(read_json(path), captured=DAY+"T23:00:00+00:00"))
        self.read(remember=True, allowed=True)
        path.unlink()
        self.read(allowed=True)

    def test_a_different_price_removes_only_this_close_and_an_unrelated_issuer_cannot_veto_it(self):
        self.c.batch(DAY, 10.)
        expected = self.read(remember=True, is_close=False)
        self.fixture().unlink()
        self.assertEqual(self.read(is_close=False), expected)
        self.c.batch(DAY, 10., name="Somebody Else Inc.")
        self.at("22:11:00")
        self.read(remember=True, allowed=True)
        self.fixture().unlink()
        self.read(allowed=True)

    def test_older_primary_or_proposal_cannot_erase_a_more_recent_objection(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                path = self.fixture(pending=pending)
                self.c.batch(DAY, 10., pending=pending)
                self.at("22:25:00" if pending else "22:15:00", pending=pending)
                expected = self.read(remember=True, is_close=False)
                receipt = self.saved / path.name
                original = receipt.read_bytes()
                self.correct(pending)
                self.at("22:24:00" if pending else "22:14:00", pending=pending)
                self.assertEqual(self.read(remember=True, is_close=False), expected)
                self.assertEqual(receipt.read_bytes(), original)
                path.unlink()
                self.assertEqual(self.read(is_close=False), expected)
                self.correct(pending)
                self.at("22:26:00" if pending else "22:16:00", pending=pending)
                self.read(remember=True, allowed=True)

    def test_same_instant_disputed_change_survives_losing_either_copy_but_keeps_the_sale(self):
        for pending in (False, True):
            with self.subTest(pending=pending):
                clock = "22:25:00" if pending else "22:15:00"
                path = self.fixture(pending=pending)
                self.correct(pending)
                self.at(clock, pending=pending)
                self.read(remember=True, allowed=True)
                receipt = self.saved / path.name
                before = receipt.read_bytes()
                first = read_json(path)
                self.disagree(pending)
                self.at(clock, pending=pending)
                expected = self.read()
                self.assertEqual(receipt.read_bytes(), before)
                self.assertEqual(self.read(remember=True), expected)
                self.assertEqual(read_json(receipt)["payload"], first["payload"])
                tied = receipt.read_bytes()
                self.assertNotEqual(tied, before)
                path.unlink()
                self.assertEqual(self.read(), expected)
                save_json(path, first)
                self.assertEqual(self.read(remember=True), expected)
                self.assertEqual(receipt.read_bytes(), tied)
                self.at("22:26:00" if pending else "22:16:00", pending=pending)
                self.read(remember=True, allowed=True)
                self.assertNotIn("previewVetoes", read_json(receipt))

    def test_price_can_match_after_a_rollback_while_the_provider_return_is_disputed(self):
        self.disagree()
        self.at("22:30:00")
        self.read(remember=True)
        self.correct()
        self.at("22:25:00")
        live = preview_nasdaq.read_batch(self.c.f.snap, DAY, PRIOR, remember=True)
        self.assertIn(KEY, live.verified)
        self.assertNotIn(KEY, live.eligible())
        self.read(allowed=False, is_close=True)

    def test_only_changed_symbols_lose_provider_authority_after_rollback_or_a_tie(self):
        def write(price, clock):
            self.correct()
            rows = [cases.quote(symbol, name, "$"+str(value), "500")
                    for symbol, name, value in ((KEY[2:], cases.NAME, price), (PEER[2:], "Example Holdings", 12))]
            payload = cases.feed(*rows, asof=DAY)
            save_json(self.fixture(), dict(read_json(self.fixture()), payload=payload.decode(),
                                           sha256=hashlib.sha256(payload).hexdigest()))
            self.at(clock)
            return preview_nasdaq.read_batch(self.c.f.snap, DAY, PRIOR, remember=True)

        write(10, "22:25:00")
        for clock in ("22:24:00", "22:25:00"):
            with self.subTest(clock=clock):
                batch = write(12, clock)
                self.assertEqual(set(batch.verified), {PEER})
                self.assertEqual(set(batch.eligible()), {PEER})
                self.read(is_close=False)
        self.fixture().unlink()
        self.read(is_close=False)
        self.assertFalse(preview_nasdaq.read_batch(self.c.f.snap, DAY, PRIOR).eligible())
        self.assertEqual(set(write(12, "22:25:01").eligible()), {KEY, PEER})

    def test_historical_objections_require_the_original_identity_time_and_signed_role(self):
        snap = self.c.f.snap
        revision = snap.issue_stamp
        self.disagree()
        self.c.batch(DAY, 10., pending=True)
        self.at("22:15:00", pending=True)
        self.read(remember=True, is_close=False)
        self.correct()
        self.correct(True)
        stamp = datetime.fromisoformat(DAY+"T22:10:00+00:00").timestamp()

        def prices(identity, since):
            return [rows[KEY]["lastsale"] for rows, _ in
                    preview_nasdaq.retained_objections(snap, DAY, PRIOR, identity, since)]

        with patch.object(snap, "issue_stamp", revision+1):
            self.assertEqual(prices(revision, stamp), ["$12.0", "$10.0"])
            self.assertEqual(prices(revision, stamp+1), ["$10.0"])
            self.assertFalse(prices(revision+1, stamp))
            self.assertFalse(prices(revision, stamp+301))
            path = self.saved / self.fixture().name
            save_json(path, dict(read_json(path), previewDigest="broken"))
            self.assertEqual(prices(revision, stamp), ["$10.0"])


class SourceReceipts(unittest.TestCase):
    def test_remembered_objection_cannot_become_a_nasdaq_comparison_or_prevent_a_later_correction(self):
        fixture = single.SourceComparisons()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.publish(netchange="-2", pctchange="-16.667%")
        source = fixture.edge.nasdaq
        preview_nasdaq.read_batch(fixture.edge.snap, single.DAY, single.FIRST, remember=True)
        source.write_bytes(b"invalid")
        fixture.assertSource(False)
        fixture.publish()
        fixture.assertSource(False)
        save_json(source, dict(read_json(source), captured="2026-12-31T03:00:01+00:00"))
        data = fixture.read()
        self.assertIn(single.K, data.get("moves", {}))
        preview_nasdaq.read_batch(fixture.edge.snap, single.DAY, single.FIRST, remember=True)
        source.unlink()
        fixture.assertSource(True)
