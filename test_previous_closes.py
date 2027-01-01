"""Verify a two-source close as a previous price only after rechecking its original session."""
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import unittest
from unittest.mock import patch

import close_review
import cloud_once as once
import market_cap
import preview_nasdaq
from screen_data import read_json, save_json
from test_market_cap import feed, quote
from test_preview_pairs import DAY, FIRST, KEY, NAME, PEER, PRIOR
import test_preview_pairs as pairs
from test_preview_rebuild import packet


class PreviousCloseTests(unittest.TestCase):
    def setUp(self):
        self.c = c = pairs.IndependentPairs()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.f = f = c.f
        self.folder = f.path.parent / "market_caps"
        self.source = self.folder / "source.json"
        self.proposed = self.folder / "pending-volume.json"
        self.rolled = self.folder / "prior-closing.json"
        self.archive = f.screen / "closing_quotes" / (PRIOR + ".json")
        self.sid = c.sid
        self.when = PRIOR+"T22:10:00+00:00"
        self.stamp = datetime.fromisoformat(self.when).timestamp()
        with f.db as db:
            db.execute("DELETE FROM bars WHERE day=? AND ticker=?", (PRIOR, KEY))
            seq = db.execute("SELECT max(seq) FROM bars WHERE day=? AND ticker LIKE 's:%'", (PRIOR,)).fetchone()[0]
        self.prior = dict(c.saved[PRIOR], seq=seq, step=4, identity=12345)
        c.saved[PRIOR] = self.prior
        c.review()
        self.trade()
        self.write()
        f.reload()
        self.assertIn(PRIOR, f.snap.items[KEY]["missingTradeDays"])
        self.assertNotEqual(str(f.snap.issue_stamp), str(self.prior["identity"]))

    def check(self, allow=True):
        current = self.c.build()
        before = self.c.build(pair_supplements=False)
        data, old = packet(current[1]), packet(before[1])
        self.assertNotIn(KEY, old["isolatedMoves"])
        self.assertIn(PEER, data["isolatedMoves"])
        if allow:
            self.assertEqual(data["isolatedMoves"].pop(KEY), [self.sid, PRIOR, 11., "paired_close",
                                                             DAY, 12., "tencent_close"])
            self.assertTrue(once._only_display_additions(*current[:2], before[0], before))
        self.assertEqual(old, data)
        self.assertIn(KEY, data["isolatedCloses"])
        self.assertNotIn(KEY, data["rows"])
        self.assertNotIn(KEY, data["trail"][0]["rows"])
        return current

    def checked(self, field, value):
        with self.f.db as db:
            db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,?,?,0)", (PRIOR, KEY, field, value))

    def trade(self, volume=133, **changes):
        record = dict(asof=PRIOR, price=11., volume=volume, securityId=self.sid,
                      time=PRIOR+" 16:00:01", source="tencent_us")
        save_json(self.archive, {KEY[2:]: dict(record, **changes)})

    def receipt(self, volume=134, price=11., stamp=None, sid=None):
        value = [sid or self.sid, stamp or self.stamp, [price, volume]]
        self.checked("history_close", json.dumps(value))
        return value

    def write(self, *, volume=134, price=11., name=NAME, pending=False, duplicate=False, **changes):
        row = quote(KEY[2:], name, "$"+str(price), str(volume))
        payload = feed(*([row] * (2 if duplicate else 1)), asof=PRIOR)
        batch = dict(day=PRIOR, captured=self.when, verified=not pending, transport="direct",
                     identityRevision=str(self.prior["identity"]), volumeRevision=0,
                     payload=payload.decode(), sha256=hashlib.sha256(payload).hexdigest())
        save_json(self.proposed if pending else self.source, dict(batch, **changes))
        if not pending:
            self.receipt(volume)

    def advance(self, *, proposal=False):
        raw = feed(quote(PEER[2:], "Example Holdings", "$12", "500"), asof=DAY)
        batch = dict(day=DAY, captured=DAY+"T22:10:00+00:00", verified=not proposal,
                     identityRevision=str(self.f.snap.issue_stamp), volumeRevision=0,
                     transport="direct", payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest())
        if proposal:
            market_cap._write_close_source(self.proposed, batch)
        else:
            market_cap._save_source(self.f.snap, batch, {})

    def test_later_authenticated_veto_follows_the_original_only_as_an_objection(self):
        from types import SimpleNamespace
        dated = SimpleNamespace(dbfile=self.f.path, volume_revision=0, issue_stamp=self.prior["identity"])
        self.write(pending=True, price=10., captured=PRIOR+"T22:12:00+00:00")
        self.check(False)
        preview_nasdaq.read_batch(dated, PRIOR, FIRST, remember=True)
        self.proposed.unlink()
        self.check(False)
        self.advance()
        self.assertIn("pending-volume", read_json(self.rolled)["objections"])
        path = self.folder / "preview-evidence" / "pending-volume.json"
        path.unlink()
        preview_nasdaq.read_batch(self.f.snap, DAY, PRIOR, remember=True)
        self.check(False)
        # A different live response cannot make an older response eligible.
        self.assertEqual(self.f.db.execute("SELECT count(*) FROM bars WHERE day=? AND ticker=?",
                                          (PRIOR, KEY)).fetchone()[0], 0)

    def test_a_same_time_price_objection_survives_current_and_pending_rollover(self):
        from types import SimpleNamespace
        dated = SimpleNamespace(dbfile=self.f.path, volume_revision=0, issue_stamp=self.prior["identity"])
        for value in (11., 10., 11.):
            self.write(price=value)
            preview_nasdaq.read_batch(dated, PRIOR, FIRST, remember=True)
        self.check(False)
        self.advance(proposal=True)
        self.advance()
        self.assertIn("source", read_json(self.rolled)["objections"])
        preview_nasdaq.read_batch(self.f.snap, DAY, PRIOR, remember=True)
        self.check(False)

    def test_a_lost_new_day_proposal_cannot_revoke_the_old_rejection(self):
        self.write(pending=True, price=11.01)
        self.check(False)
        self.advance(proposal=True)
        original = self.rolled.read_bytes()
        self.proposed.unlink()
        self.check(False)
        self.advance()
        self.assertEqual(self.rolled.read_bytes(), original)
        self.check(False)

    def test_compromised_rollover_cannot_authorize_a_stored_comparison(self):
        self.advance(proposal=True)
        pending = read_json(self.proposed)
        self.check()
        for field, bad in (("transport", "other"), ("sha256", "0"*64), ("priorClosing", "0"*64),
                           ("identityRevision", "unrelated"), ("captured", self.when)):
            with self.subTest(field=field, pending=True):
                save_json(self.proposed, dict(pending, **{field: bad}))
                self.check(False)
        save_json(self.proposed, pending)
        self.advance()
        current = read_json(self.source)
        self.assertEqual(current["priorClosing"], pending["priorClosing"])
        self.check()
        for field, bad in (("transport", "other"), ("identityRevision", "wrong"), ("volumeRevision", 1),
                           ("priorClosing", "0"*64), ("captured", self.when)):
            with self.subTest(field=field, pending=False):
                save_json(self.source, dict(current, **{field: bad}))
                self.check(False)
        save_json(self.source, current)
        self.advance()
        self.check()

    def test_an_unlinked_archive_cannot_resurrect_an_older_pair_on_retry(self):
        self.advance(proposal=True)
        old = self.rolled.read_bytes()
        self.write(pending=True, price=12.)
        self.advance()
        self.assertEqual(self.rolled.read_bytes(), old)
        self.assertNotIn("priorClosing", read_json(self.source))
        self.check(False)
        self.advance()
        self.check(False)

    def test_earlier_pending_does_not_shadow_a_newer_approval(self):
        self.write(pending=True, price=12., identityRevision="previous", captured=PRIOR+"T22:00:00+00:00")
        self.check()
        self.write(pending=True, price=12., identityRevision="previous")
        self.check(False)
        self.write(pending=True, price=12., identityRevision="previous", captured=PRIOR+"T22:00:00+00:00",
                   sha256="0"*64)
        self.check(False)

    def test_original_date_and_version_bind_both_prints_without_certifying_a_bar(self):
        self.assertFalse(preview_nasdaq.read_batch(self.f.snap, PRIOR, FIRST).verified)
        before = deepcopy((self.f.snap.items, self.f.snap.trades))
        self.check()
        self.trade(89)
        self.write(volume=95)
        self.write(volume=95, pending=True)
        self.checked("quote", "mismatch")
        self.checked("daily", "close_conflict")
        self.check()
        self.assertFalse(self.rolled.exists())
        self.assertEqual(before, (self.f.snap.items, self.f.snap.trades))
        self.assertIsNone(self.f.db.execute("SELECT 1 FROM bars WHERE day=? AND ticker=?", (PRIOR, KEY)).fetchone())

    def test_approved_rollover_keeps_original_and_rechecks_latest_close(self):
        self.write(pending=True)
        before = self.check()
        self.advance(proposal=True)
        original = self.rolled.read_bytes()
        self.assertEqual(before, self.check())
        self.advance()
        self.assertEqual(self.rolled.read_bytes(), original)
        self.assertEqual(before, self.check())
        self.trade(price=10.)
        self.check(False)
        self.trade()
        self.receipt(stamp=self.stamp-1)
        self.check(False)
        self.receipt()
        for minute, net, pct, allowed in [(11, "-1", "-7.692%", False), (12, "1", "9.091%", True)]:
            row = quote(KEY[2:], NAME, "$12", "500")
            raw = feed(dict(row, netchange=net, pctchange=pct), asof=DAY)
            fresh = dict(day=DAY, captured=f"{DAY}T22:{minute}:00+00:00", verified=True,
                         identityRevision=str(self.f.snap.issue_stamp), volumeRevision=0, transport="direct",
                         payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest())
            market_cap._save_source(self.f.snap, fresh, {})
            self.assertEqual(read_json(self.source)["priorClosing"], read_json(self.rolled)["digest"])
            self.check(allowed)

    def test_replacing_either_file_cannot_remove_a_later_pending_objection(self):
        self.write(pending=True, price=11.01)
        self.check(False)
        self.advance(proposal=True)
        self.check(False)
        self.advance()
        self.check(False)
        self.assertEqual(read_json(self.rolled)["pending"]["day"], PRIOR)

    def test_corrupted_archive_cannot_poison_future_days_or_enable_this_rollover(self):
        self.rolled.write_bytes(b"{")
        self.advance()
        self.assertNotIn("priorClosing", read_json(self.source))
        self.check(False)
        stamp = market_cap._preserve_previous_closes(self.folder, "2027-01-04")
        self.assertTrue(stamp)
        self.assertEqual(market_cap._prior_original(self.folder)["digest"], stamp)
        self.assertEqual(read_json(self.rolled)["day"], DAY)

    def test_an_invalid_or_missing_original_cannot_select_a_cached_price(self):
        self.advance()
        record = read_json(self.rolled)
        self.check()
        source = self.source.read_bytes()
        self.source.unlink()
        self.check(False)
        self.source.write_bytes(b"{}")
        self.check(False)
        self.source.write_bytes(source)
        save_json(self.rolled, dict(record, digest="0"*64))
        self.check(False)
        saved = dict(record["source"], sha256="0"*64)
        invalid = dict(day=PRIOR, next=DAY, source=saved, pending={})
        digest = close_review.evidence_digest(invalid)
        save_json(self.rolled, dict(invalid, digest=digest))
        save_json(self.source, dict(read_json(self.source), priorClosing=digest))
        self.check(False)
        self.rolled.unlink()
        self.check(False)

    def test_a_broken_historical_cache_cannot_block_the_next_verified_batch(self):
        with patch.object(market_cap.screen_data, "save_json",
                          side_effect=lambda file, data: self.reject_archive(file, data)):
            self.advance()
        self.assertEqual(read_json(self.source)["day"], DAY)
        self.check(False)

    def reject_archive(self, file, data):
        if file == self.rolled:
            raise OSError("disk")
        save_json(file, data)

    def test_prior_only_changes_require_a_faithful_replay_of_every_existing_comparison(self):
        previous = self.c.build(pair_supplements=False)[0]
        current, blob, _ = self.check()

        def accepted(payload, summary=current):
            return once._same_original_moves(self.f.snap, self.f.screen, summary, previous, payload, self.c.status)

        self.assertTrue(accepted(blob))
        self.assertFalse(accepted(blob, dict(current, checked=0)))
        for group in ("isolatedMoves", "isolatedCloses"):
            body = packet(blob)
            body[group][PEER][2] = 5.
            raw = once.blocks.frame({"bars": once.blocks.pack(once.encode(body))})
            self.assertFalse(accepted(raw, dict(current, digest=once.blocks.digest(raw))))

    def test_no_current_revision_or_retained_copy_can_substitute_for_the_dated_original(self):
        for changes in (dict(identityRevision=str(self.f.snap.issue_stamp)), dict(verified=False), dict(day=DAY),
                        dict(volumeRevision=1), dict(sha256="f"*64), dict(transport="other"),
                        dict(name="Sample Holdings - Class B Ordinary Shares"), dict(duplicate=True)):
            with self.subTest(changes=changes):
                self.write(**changes)
                self.check(False)
        self.write()
        saved = read_json(self.source)
        del saved["identityRevision"]
        save_json(self.source, saved)
        self.check(False)
        self.write()
        self.check()
        backup = self.folder / "preview-evidence" / "source.json"
        saved = read_json(self.source)
        save_json(backup, dict(saved, previewDigest=close_review.evidence_digest(saved)))
        self.source.unlink()
        self.check(False)

    def test_reject_inconsistent_observations_even_when_the_latest_close_is_valid(self):
        for fields in (dict(price=10.99), dict(volume=0), dict(asof=DAY), dict(securityId="changed"),
                       dict(time=PRIOR+" 11:00:00")):
            with self.subTest(fields=fields):
                self.trade(**fields)
                self.check(False)
        self.trade()
        for fields in (dict(price=10.), dict(volume=130), dict(sid="wrong"), dict(stamp=self.stamp-1)):
            with self.subTest(fields=fields):
                self.receipt(**fields)
                self.check(False)
        self.receipt()
        self.check()
        for updates in (dict(cta=dict(day=PRIOR, previous={KEY: dict(securityId=self.sid, previous=FIRST)})),
                        dict(empty=[KEY]), dict(zeroPending={KEY: dict(securityId=self.sid)}),
                        dict(conflicts={KEY: "price"}, conflictFields={KEY: ["c"]}, conflictIds={KEY: self.sid}),
                        dict(cta=dict(day=PRIOR, regular={KEY: dict(securityId=self.sid, close=12., volume=9)}))):
            with self.subTest(updates=updates):
                self.c.review(PRIOR, **updates)
                self.check(False)
        self.c.review()
        self.check()

    def test_rejections_pending_evidence_and_intervening_share_units_still_veto(self):
        self.checked("daily", "mismatch")
        self.check(False)
        self.checked("daily", "absent")
        self.checked("quote", "empty")
        self.check(False)
        self.checked("quote", "mismatch")
        self.checked("quote_rejection", json.dumps([self.sid, ["price_or_size"]]))
        self.check(False)
        self.checked("quote_difference", json.dumps([self.sid, ["archive_volume"]]))
        self.check(False)
        self.checked("history_exact", json.dumps(self.receipt()))
        self.check()
        self.c.book.splits[KEY[2:]] = {DAY: 2.}
        self.check(False)
        self.c.book.splits.clear()
        self.write(pending=True, price=11., volume=150)
        self.check(False)
        self.write(pending=True)
        self.check()
        self.checked("daily_difference", json.dumps([self.sid, ["close"]]))
        self.check(False)
