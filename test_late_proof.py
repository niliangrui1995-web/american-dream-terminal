"""Boundaries for late prints, exact dates, share counts and immutable cutoffs."""
from dataclasses import replace
from datetime import timedelta
import json
import unittest
from unittest.mock import patch

import close_review
import late_print
import market_cap
from market_sessions import session_close
from market_snapshot import Snapshot
import screen_data
import security_master as ids
import test_late_print as runs
import volume_review


class LateEvidence(unittest.TestCase):
    def fixture(self, *, carried=False, status="mismatch"):
        f = runs.LatePrint()
        self.addCleanup(f.doCleanups)
        f.prepare(carried=carried, status=status)
        f.market_file()
        f.publish(f.volume)
        return f

    def test_signature_and_rebinding_require_the_same_early_trade(self):
        f = self.fixture()
        f.qt_override[True] = {5: str(f.price)}
        previous = Snapshot(f.job.path, data_dir=f.job.data_root)
        f.checkpoint()
        latest = previous.refreshed()
        self.assertEqual(latest.volume_revision, 0)
        self.assertEqual(late_print.signature(f.db, previous, f.day), [])
        self.assertEqual(late_print.signature(f.db, latest, "2026-12-24"), [])
        self.assertEqual(dict(late_print.signature(f.db, latest, f.day)), f.proofs())
        archive = screen_data.read_json(f.archive)
        self.assertEqual(volume_review.confirmed_quotes(latest, f.day, archive)[f.symbol]["volume"], 7)
        self.assertEqual(archive[f.symbol]["volume"], 6)
        for change in (dict(time=f.day + " 16:00:02"), dict(volume=5), dict(price=11.001),
                       dict(securityId="retired"), dict(source="other")):
            changed = {f.symbol: dict(archive[f.symbol], **change)}
            self.assertEqual(volume_review.confirmed_quotes(latest, f.day, changed), changed)
        for change in (dict(status="pending"), dict(sid="new"), dict(start="2026-12-29")):
            with patch.dict(latest.issues, {f.key: replace(f.issue, **change)}):
                self.assertEqual(volume_review.confirmed_quotes(latest, f.day, archive), archive)
        # An acknowledged venue move can use the original dated listing.
        with patch.dict(latest.issues, {f.key: replace(f.issue, exchange_code="N")}):
            self.assertEqual(volume_review.confirmed_quotes(latest, f.day, archive)[f.symbol]["volume"], 7)
            with patch("security_master.directory", return_value=("", {})):
                self.assertEqual(volume_review.confirmed_quotes(latest, f.day, archive), archive)

    def test_changed_bar_or_missing_hold_cannot_authorize_a_correction(self):
        f = self.fixture(carried=True)
        f.checkpoint()
        snap = Snapshot(f.job.path, data_dir=f.job.data_root)
        original = screen_data.read_json(f.archive)
        review = close_review.read(f.db, f.day)
        close_review.save(f.db, f.day, {})
        with self.assertRaisesRegex(ValueError, "CTA"):
            volume_review.confirmed_quotes(snap, f.day, original)
        close_review.save(f.db, f.day, review)
        name, raw = next(iter(f.proofs().items()))
        proof = json.loads(raw)
        with f.db:
            f.db.execute("UPDATE metadata SET value=? WHERE name=?",
                         (json.dumps(dict(proof, market="Q")), name))
        with self.assertRaisesRegex(ValueError, "凭据损坏"):
            volume_review.confirmed_quotes(snap, f.day, original)
        with f.db:
            f.db.execute("UPDATE metadata SET value=? WHERE name=?", (raw, name))
            f.db.execute("UPDATE bars SET high=high+1 WHERE seq=?", (proof["seq"],))
        with self.assertRaisesRegex(ValueError, "原始日线"):
            volume_review.confirmed_quotes(snap, f.day, original)

    def test_a_newer_unverified_batch_can_only_veto(self):
        for captured, expected in [(21, True), (22, False), (23, False)]:
            with self.subTest(hour=captured):
                f = self.fixture()
                source = f.job.path.parent / "market_caps/source.json"
                f.publish(8, hour=captured)
                pending = dict(screen_data.read_json(source), verified=False, volumeRevision=0,
                               identityRevision=str(ids.stamp(f.job.path)), transport="direct")
                screen_data.save_json(source.with_name("pending-volume.json"), pending)
                f.publish(7)
                with patch("market_cap._now", return_value=session_close(f.day) + timedelta(hours=9)):
                    f.checkpoint()
                self.assertEqual(bool(f.proofs()), expected)
                if not expected:
                    f.assert_gap()

    def test_empty_adjusted_response_still_checks_both_issuer_labels_and_range(self):
        for fields in ({1: "中文", 46: ""}, {1: "中文", 46: "Apple Inc. Class B"},
                       {33: "12", 34: "9"}, {5: "11"}):
            with self.subTest(fields=fields):
                f = self.fixture(status="absent")
                f.regular = []
                f.qt_override[False] = fields
                f.checkpoint()
                f.assert_gap()

    def test_unrounded_raw_values_duplicates_and_contradictory_ranges_are_vetoes(self):
        for kind in ("extra", "volume", "price", "high", "open", "duplicate", "boolean"):
            with self.subTest(kind=kind):
                f = self.fixture()
                if kind == "extra":
                    f.repeat += f.print_body(8)
                elif kind in ("price", "volume"):
                    index, value = (2, "11.0000000000000001") if kind == "price" else (5, "7.0000000000000001")
                    f.flat[index] = value
                elif kind in ("high", "open"):
                    f.qt_override[True] = {33 if kind == "high" else 5: "12"}
                else:
                    reply = f.reply

                    def duplicate(name, url, *args, fn=reply, case=kind, **kwargs):
                        body, hdr = fn(name, url, *args, **kwargs)
                        if "/kline/kline?" in url:
                            if case == "duplicate":
                                body = body.replace(b'"day":', b'"day": [["bad"]], "day":')
                            else:
                                body = body.replace(b'"code": 0', b'"code": false')
                        return body, hdr

                    f.reply = duplicate
                f.checkpoint()
                f.assert_gap()

    def test_corroborating_feed_cannot_add_a_class_or_bill_shares_in_dollars(self):
        f = self.fixture()
        source = f.job.path.parent / "market_caps/source.json"
        payload = json.loads(screen_data.read_json(source)["payload"])
        directory = {f.key: {"name": f.issue.name}}
        for change in (dict(name="Apple Inc. Class B Common Stock"), dict(volume="$7"), dict(volume="7.01")):
            row = dict(payload["data"]["rows"][0], **change)
            data = json.dumps(dict(payload, data=dict(payload["data"], rows=[row]))).encode()
            self.assertEqual(market_cap._listed_closes(data, f.day, directory, exact=True), {})
