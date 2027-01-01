"""A frozen preview may describe a proven change without changing any quote."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import sqlite3
import unittest
from unittest.mock import Mock, patch

import close_preview
import close_review
import cloud_once as once
import daily_store as store
from market_sessions import DELAY, session_close
import preview_nasdaq
import security_master as ids
from test_listing_continuity import BASE, MON, TUE, WED, SLBT, SHARES, RECLASSIFIED, record
from test_preview_rebuild import packet
from test_screen_data import save_events
import test_preview_trail as trail
import test_preview_transfer as legacy
import test_slgl_continuity as solgel


LGCY, SLGL, THU = legacy.KEY, solgel.KEY, solgel.THU
DAYS = (BASE, MON, TUE, WED, THU)


def framed(body):
    return once.blocks.frame({"bars": once.blocks.pack(once.encode(body))})


class PreviewListingChanges(unittest.TestCase):
    def prepare(self, base=TUE, end=THU, *, late_name=False, gaps=False):
        self.f = f = trail.PreviewTrailTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.object(once.requests.Session, "request", side_effect=AssertionError("network")))
        self.days = [day for day in DAYS if base <= day <= end]
        refs = {("SLBT", "Nasdaq"): 2070534, ("SLGL", "Nasdaq"): solgel.CIK}
        # The directory can adopt a new label one edition before it takes effect.
        for day in DAYS[:DAYS.index(end) + 1]:
            listings = {
                SLBT: record(SLBT, SHARES if day < TUE else RECLASSIFIED, "Q"),
                SLGL: record(SLGL, solgel.OLD if day < (THU if late_name else WED) else solgel.NEW, "Q"),
                LGCY: record(LGCY, legacy.OLD if day < THU else legacy.NEW, "A" if day < THU else "Q"),
            }
            with patch.dict(trail.BOOK, listings):
                directory = ids.observe(f.path, day, trail.BOOK, refs)
                if day == BASE:
                    self.sids = {k: directory[k].sid for k in listings}
                    continue
                keys = [trail.A, trail.I, SLGL, LGCY]
                if gaps and day in (WED, THU):
                    keys.remove(LGCY if day == WED else SLGL)
                f.add(day, (SLBT,), {MON: 9., TUE: 10., WED: 200., THU: 202.}[day])
                f.stage(day, keys, {MON: 9., TUE: 10., WED: 11., THU: 12.}[day])
            if day == base:
                version = store.bar_versions(f.path)[0]
        f.reload()
        self.expected = {
            LGCY: [self.sids[LGCY], THU, legacy.OLD, "NYSE American", legacy.NEW, "Nasdaq"],
            SLGL: [self.sids[SLGL], THU, solgel.OLD, "Nasdaq", solgel.NEW, "Nasdaq"],
            SLBT: [self.sids[SLBT], WED, SHARES, "Nasdaq", RECLASSIFIED, "Nasdaq"],
        }
        deadlines = [[d, int((session_close(d) + DELAY).timestamp())] for d in self.days[1:]]
        self.before = dict(asof=base, layout=2, source="a" * 40, identity="frozen", count=len(f.snap.items),
                           version=version, update=dict(deadlines=deadlines))
        self.status = dict(day=end, step=3, stages=[], pendingReviews={})
        if gaps:
            self.status.update(missingSymbols=[SLGL], gapReasons={"pending": [SLGL]})
        self.now = session_close(end) + timedelta(hours=10)
        f.screen.mkdir(exist_ok=True)
        save_events(f.screen, end=self.days[-2])
        self.book = once.Actions(f.screen)
        self.pending = once.screener.ActionsPending(end, self.book.through, {})

    def build(self, **options):
        return close_preview.build(self.f.snap, self.status, self.pending, self.before, self.now,
                                   book=self.book, **options)

    def test_effective_days_and_original_markets_are_bound_to_the_original_ids(self):
        self.prepare()
        snap = self.f.snap
        frozen = deepcopy((self.before, snap.items, snap.issues, snap.trades))
        _, blob, _ = self.build()
        body = packet(blob)
        self.assertEqual(body.pop("listingChanges"), self.expected)
        self.assertEqual(body["trail"][0]["rows"][SLBT][3:8], [10., 199., 201., 198., 200.])
        self.assertEqual(body["rows"][SLBT][3:8], [200., 201., 203., 200., 202.])
        self.assertEqual(body["pendingAdjustments"], {SLBT: [self.sids[SLBT], [[WED, "split"]]]})
        for key in (LGCY, SLGL):
            self.assertEqual(body["sourceMoves"][key], [self.sids[key], WED, 11., THU, 12.])
        self.assertEqual(framed(body), self.build(original_pricing=True)[1])
        self.assertEqual((self.before, snap.items, snap.issues, snap.trades), frozen)

    def test_do_not_announce_early_or_repeat_a_change_in_the_frozen_catalog(self):
        for base, end, late, keys in ((MON, TUE, False, ()), (TUE, WED, False, (SLBT,)),
                                      (WED, THU, False, (LGCY, SLGL)), (WED, THU, True, (LGCY, SLGL))):
            with self.subTest(base=base, end=end, late=late):
                self.prepare(base, end, late_name=late)
                body = packet(self.build()[1])
                self.assertEqual(body.get("listingChanges", {}), {k: self.expected[k] for k in keys})
                if end == WED:
                    self.assertNotIn(SLBT, body.get("sourceMoves", {}))
                    self.assertEqual(self.f.snap.items[SLGL]["name"], solgel.OLD)
                elif end == TUE:
                    self.assertNotIn("listingChanges", body)
                    self.assertEqual(self.f.snap.items[SLBT]["name"], SHARES)

    def test_isolated_close_and_missing_session_are_independent_of_the_annotation(self):
        self.prepare(gaps=True)
        body = packet(self.build()[1])
        self.assertEqual(body["listingChanges"], self.expected)
        self.assertEqual(body["isolatedCloses"], {LGCY: [self.sids[LGCY], THU, 12., "tencent_close"]})
        self.assertEqual(body["sessionNotes"], {SLGL: [self.sids[SLGL], "missing"]})
        for field in ("rows", "sourceMoves", "moves", "priceMoves", "preciseMoves", "pendingAdjustments"):
            self.assertFalse({LGCY, SLGL}.intersection(body.get(field, {})))
        self.assertFalse({LGCY, SLGL}.intersection(body["trail"][0]["rows"]))

    def test_invalid_bar_numbers_are_not_coerced_or_inserted_with_healthy_peers(self):
        self.prepare()
        day = "2027-01-04"
        good = store.DailyBar(trail.A, day, 1, 1., 1, 1., 100, "tencent_close")
        for field in ("open", "high", "low", "close", "volume"):
            for value in (None, True, False, "1", b"1", [], {}, float("inf"), float("nan"), 2**63, 10**500):
                with self.subTest(field=field, value=value):
                    self.assertFalse(replace(good, **{field: value}).valid())
        self.assertTrue(replace(good, volume=0).valid())
        index = replace(good, ticker=trail.I, source="cboe", volume=None)
        self.assertTrue(index.valid())
        self.assertFalse(replace(index, volume=0).valid())
        bars = [replace(good, ticker=SLGL, volume="missing"), good, replace(good, ticker=LGCY, high=True),
                replace(good, ticker=SLBT, volume=2**63), index]
        missing = {bar.ticker for bar in bars}
        self.assertEqual(store.append(self.f.db, day, bars, missing), 2)
        self.assertEqual(missing, {SLGL, LGCY, SLBT})
        saved = dict(self.f.db.execute("SELECT ticker,volume FROM bars WHERE day=?", (day,)))
        self.assertEqual(saved, {trail.A: 100, trail.I: None})

    def test_legacy_bad_current_bar_is_isolated_on_single_and_multiple_days(self):
        for end in (WED, THU):
            self.prepare(TUE, end)
            clean = packet(self.build()[1])
            for high, volume in (("missing", 500), (20., "missing"), (b"bad", 500)):
                with self.subTest(day=end, high=high, volume=volume):
                    with self.f.db as db:
                        db.execute("UPDATE bars SET high=?,volume=? WHERE day=? AND ticker=?",
                                   (high, volume, end, SLGL))
                    self.f.reload()
                    changed = packet(self.build()[1])
                    for field in ("rows", "sourceMoves", "moves", "priceMoves", "preciseMoves", "isolatedCloses"):
                        self.assertEqual(changed.get(field, {}),
                                         {k: v for k, v in clean.get(field, {}).items() if k != SLGL})
                    self.assertEqual(changed["pendingAdjustments"], clean["pendingAdjustments"])
                    for step in changed.get("trail", ()):
                        self.assertEqual(set(step["rows"]), set(changed["rows"]))
                    raw = db.execute("SELECT high,volume FROM bars WHERE day=? AND ticker=?", (end, SLGL)).fetchone()
                    self.assertEqual(tuple(raw), (high, volume))

    def test_invalid_previous_trade_keeps_only_the_independent_current_close(self):
        self.prepare(WED, THU)
        quote = dict(name=solgel.NEW, lastsale="$12", netchange="1", pctchange="9.091%", volume="500")
        batch = preview_nasdaq.Batch({SLGL: quote}, int(self.now.timestamp()), {}, None)
        self.enterContext(patch.object(preview_nasdaq, "read_batch", return_value=batch))
        self.assertIn(SLGL, packet(self.build()[1])["moves"])
        for high, close, volume in ((12., 11., "missing"), ("missing", "missing", 500)):
            with self.subTest(close=close, volume=volume):
                with self.f.db as db:
                    db.execute("UPDATE bars SET high=?,close=?,volume=? WHERE day=? AND ticker=?",
                               (high, close, volume, WED, SLGL))
                self.f.reload()
                self.assertEqual([r[0] for r in self.f.snap.trades[SLGL]], [TUE, THU])
                body = packet(self.build()[1])
                for name in ("rows", "moves", "sourceMoves", "priceMoves", "preciseMoves"):
                    self.assertNotIn(SLGL, body.get(name, {}))
                self.assertEqual(body["isolatedCloses"][SLGL], [self.sids[SLGL], THU, 12., "tencent_close"])
                self.assertIn(trail.A, body["sourceMoves"])

    def test_invalid_bar_isolation_does_not_waive_database_or_version_guards(self):
        self.prepare()
        with patch.object(store, "snapshot_bars", side_effect=sqlite3.OperationalError("read error")):
            with self.assertRaises(sqlite3.OperationalError):
                self.build()
        close_review.save(self.f.db, THU, dict(close_review.read(self.f.db, THU), seq=0))
        with self.assertRaisesRegex(ValueError, "当日日线已变化"):
            self.build()

    def test_removing_a_decision_only_withdraws_its_own_annotation(self):
        self.prepare()
        f = self.f
        expected = self.expected.copy()
        for key in (LGCY, SLGL, SLBT):
            with self.subTest(key=key):
                with closing(sqlite3.connect(ids.path_for(f.path))) as db, db:
                    self.assertEqual(db.execute("DELETE FROM decisions WHERE ticker=?", (key,)).rowcount, 1)
                expected.pop(key)
                f.reload()
                close_review.save(f.db, THU, dict(close_review.read(f.db, THU), identity=f.snap.issue_stamp))
                body = packet(self.build()[1])
                self.assertEqual(body.get("listingChanges", {}), expected)
                self.assertIn(trail.A, body["sourceMoves"])
                self.assertIn(trail.I, body["rows"])

    def test_no_label_for_conflicting_history_or_a_changed_snapshot(self):
        self.prepare()
        snap = self.f.snap
        prior = ids.directory(snap.dbfile, WED, exact=True)[1]
        peers = {k: v for k, v in self.expected.items() if k != SLGL}
        for fields in (dict(sid="other"), dict(status=ids.DIFFERENT), dict(category="preferred"),
                       dict(cik=solgel.CIK + 1), dict(exchange_code="N"), dict(name=solgel.NEW),
                       dict(start=THU), dict(ticker=SLBT)):
            edited = {**prior, SLGL: replace(prior[SLGL], **fields)}
            with self.subTest(fields=fields):
                self.assertEqual(close_preview._listing_changes(snap, self.days, edited), peers)
        with patch.dict(snap.items[SLGL], name=solgel.OLD):
            self.assertEqual(close_preview._listing_changes(snap, self.days, prior), peers)
        with patch.object(snap, "issue_stamp", 0):
            self.assertEqual(close_preview._listing_changes(snap, self.days, prior), {})

    def test_one_damaged_catalog_record_cannot_erase_other_changes(self):
        self.prepare()
        snap = self.f.snap
        peers = {k: v for k, v in self.expected.items() if k != SLGL}
        clean = packet(self.build()[1])
        for field in ("id", "symbol", "name", "category", "exchange"):
            with self.subTest(field=field), patch.dict(snap.items[SLGL]):
                del snap.items[SLGL][field]
                changed = packet(self.build()[1])
                self.assertEqual(changed.get("listingChanges", {}), peers)
                for key in (trail.A, SLBT, LGCY):
                    self.assertEqual(changed["rows"][key], clean["rows"][key])
                    self.assertEqual(changed["sourceMoves"][key], clean["sourceMoves"][key])

    def test_prior_layouts_preserve_all_existing_groups_and_checked_metadata(self):
        self.prepare()
        current = self.build()
        original = self.build(original_pricing=True)
        self.assertTrue(once._only_display_additions(*current[:2], original[0], original))
        wrong = dict(current[0], checked=current[0]["checked"] + 1)
        self.assertFalse(once._only_display_additions(wrong, current[1], original[0], original))
        self.assertEqual(once._previous_packet(current[1], True), self.build(moves=False)[1])
        # A previously published annotation may not be silently replaced
        # when adding new annotations for other stocks.
        previous = packet(original[1])
        previous["listingChanges"] = {SLBT: self.expected[SLBT].copy()}

        def matches():
            payload = framed(previous)
            active = dict(original[0], digest=once.blocks.digest(payload))
            return once._only_display_additions(*current[:2], active, (active, payload, original[2]))

        self.assertTrue(matches())
        previous["listingChanges"][SLBT][1] = TUE
        self.assertFalse(matches())
        previous["listingChanges"][SLBT][1] = WED
        previous["rows"][SLBT][7] = int(previous["rows"][SLBT][7])
        self.assertFalse(matches())

    def test_offline_replay_enriches_the_previous_packet_without_replacing_a_single_quote(self):
        self.prepare(gaps=True)
        self.enterContext(patch.object(once, "DATA", self.f.root))
        self.enterContext(patch.object(once.screener, "strategies"))
        self.enterContext(patch.object(once.blocks, "site_block", return_value=b"fixture site"))
        summary, blob, _ = self.build()
        old = packet(blob)
        self.assertEqual(old.pop("listingChanges"), self.expected)
        sender = Mock()
        sender.block.side_effect = lambda slot, data, stamp: once.blocks.digest(data)
        sender.publish.return_value = "updated"

        def replay(body):
            active = dict(summary, digest=once.blocks.digest(framed(body)))
            state = dict(revision="before", inventory=[], info=dict(self.before, source="b" * 40, closing=active),
                         active=dict(site="old", api="api", d0="daily", h0="history", closing=active["digest"]))
            sender.state.return_value = state
            frozen = deepcopy(state)
            result = once.publish_preview(sender, self.f.snap, self.status, None, "e" * 40, self.now)
            self.assertEqual(state, frozen)
            return result

        self.assertEqual(replay(old)["closing"], summary)
        staged = {call.args[0]: call.args[1] for call in sender.block.call_args_list}
        self.assertEqual(staged, {"site": b"fixture site", "closing": blob})
        active = sender.publish.call_args.args[2]
        self.assertEqual((active["api"], active["d0"], active["h0"]), ("api", "daily", "history"))
        # One generation earlier the same price packet had no session notes.
        without_notes = deepcopy(old)
        del without_notes["sessionNotes"]
        self.assertEqual(replay(without_notes)["closing"], summary)
        sender.reset_mock()
        for group in ("rows", "trail", "sourceMoves", "isolatedCloses", "sessionNotes", "listingChanges"):
            bad = deepcopy(old)
            if group == "rows":
                bad[group][trail.A][8] += 1
            elif group == "trail":
                bad[group][0]["rows"][trail.A][7] += .01
            elif group == "sourceMoves":
                bad[group][trail.A][2] += .01
            elif group == "isolatedCloses":
                bad[group][LGCY][2] += .01
            elif group == "sessionNotes":
                bad[group][SLGL][1] = "halted"
            else:
                bad[group] = deepcopy(self.expected)
                bad[group][LGCY][1] = WED
            with self.subTest(group=group), self.assertRaisesRegex(ValueError, "无法复现"):
                replay(bad)
        sender.block.assert_not_called()
        sender.publish.assert_not_called()
