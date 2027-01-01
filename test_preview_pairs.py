"""Two independent positive trades may support a list comparison, never a chart."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_preview
import close_review
import cloud_once as once
import daily_store as store
from market_sessions import DELAY, session_close
import preview_nasdaq
import preview_pairs
from screen_data import save_json
import security_master as ids
from test_market_cap import feed, quote
from test_preview_rebuild import packet
import test_preview_trail as trail
from test_screen_data import save_events


FIRST, PRIOR, DAY = trail.BASE, trail.MIDDLE, trail.END
KEY, PEER = "s:ZPAIR", "s:ZOTHER"
NAME = "Sample Holdings - Class A Ordinary Shares"


class IndependentPairs(unittest.TestCase):
    def setUp(self):
        self.f = f = trail.PreviewTrailTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.object(once.requests.Session, "request", side_effect=AssertionError("network")))
        self.enterContext(patch.dict(trail.BOOK, {
            KEY: dict(name=NAME, category="equity_candidate", exchange_code="Q"),
            PEER: dict(name="Example Holdings", category="equity_candidate", exchange_code="Q"),
        }))
        older = "2026-12-28"
        f.stage(older, (KEY, PEER), 8)
        directory = f.stage(FIRST, (trail.A, trail.I), 9)
        self.sid = directory[KEY].sid
        carry = {KEY: dict(securityId=self.sid, previous=older)}
        first = close_review.read(f.db, FIRST)
        close_review.save(f.db, FIRST, dict(first, cta=dict(day=FIRST, previous=carry)))
        version = store.bar_versions(f.path)[0]
        f.stage(PRIOR, (trail.A, PEER, KEY, trail.I), 11)
        f.stage(DAY, (trail.A, PEER, KEY, trail.I), 12)
        f.reload()
        self.saved = {day: close_review.read(f.db, day) for day in (PRIOR, DAY)}
        deadlines = [[d, int((session_close(d) + DELAY).timestamp())] for d in (PRIOR, DAY)]
        self.before = dict(asof=FIRST, layout=2, source="a"*40, identity="frozen",
                           version=version, update=dict(deadlines=deadlines))
        self.status = dict(day=DAY, step=3, stages=[], pendingReviews={})
        self.pending = once.screener.ActionsPending(DAY, FIRST, {})
        self.now = session_close(DAY) + timedelta(hours=10)
        self.enterContext(patch.object(once.market_cap, "_now", return_value=self.now))
        f.screen.mkdir(exist_ok=True)
        save_events(f.screen, end=FIRST)
        self.book = once.Actions(f.screen)

    def build(self, **options):
        options.setdefault("book", self.book)
        return close_preview.build(self.f.snap, self.status, self.pending, self.before, self.now, **options)

    def check(self, allowed=True):
        body = packet(self.build()[1])
        self.assertIn(PEER, body["isolatedMoves"])
        self.assertIn(trail.A, body["sourceMoves"])
        for group in ("rows", "sourceMoves", "priceMoves", "moves", "preciseMoves"):
            self.assertNotIn(KEY, body.get(group, {}))
        self.assertNotIn(KEY, body["trail"][0]["rows"])
        self.assertEqual(KEY in body["isolatedMoves"], allowed)
        return body

    def review(self, day=PRIOR, **fields):
        close_review.save(self.f.db, day, dict(self.saved[day], **fields))

    def market(self, day, price, volume, *, high=None):
        folder = self.f.path.parent / "incoming"
        folder.mkdir(exist_ok=True)
        with duckdb.connect() as db:
            db.execute("""COPY (SELECT ? AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                ? AS open, ? AS high, ? AS low, ? AS close, ? AS volume) TO ? (FORMAT PARQUET)""",
                       [KEY[2:], day, max(price-1, price/2), high or price+1, max(price-2, price/4),
                        price, volume, str(folder / (day+".parquet"))])

    def batch(self, day, price, volume=500, *, pending=False, **fields):
        row = dict(quote(KEY[2:], NAME, "$"+str(price), str(volume)), **fields)
        raw = feed(row, asof=day)
        path = self.f.path.parent / "market_caps" / ("pending-volume.json" if pending else "source.json")
        save_json(path, dict(day=day, captured=day+"T22:10:00+00:00", verified=not pending,
                             identityRevision=str(self.f.snap.issue_stamp), volumeRevision=0, transport="direct",
                             payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest()))

    def dispute(self, day, price, volume, **updates):
        proof = dict(securityId=self.sid, captured=self.saved[day]["checked"]-1,
                     quote=close_review.evidence_digest([price, volume]))
        fields = dict(conflicts={KEY: "volume"}, conflictIds={KEY: self.sid}, conflictFields={KEY: ["v"]},
                      sourceFields={KEY: {"market": ["v"], "nasdaq": ["v"]}},
                      nasdaqDisputes={KEY: [price, volume]}, screenReceipts={KEY: proof})
        self.review(day, **dict(fields, **updates))

    def supplement(self, price, volume, *, previous=None, amended=False):
        folder = self.f.path.parent / "incoming"
        (folder / "expansions").mkdir(parents=True, exist_ok=True)
        path = folder / (PRIOR + ".parquet")
        addition = folder / "addition.parquet"
        with duckdb.connect() as db:
            if not path.exists():
                db.execute("""COPY (SELECT 'EXB' AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                    8.0::DOUBLE AS open, 9.0::DOUBLE AS high, 7.0::DOUBLE AS low,
                    8.0::DOUBLE AS close, 700::BIGINT AS volume) TO ? (FORMAT PARQUET)""", [PRIOR, str(path)])
            db.execute("""COPY (SELECT * REPLACE (?::BIGINT AS volume) FROM read_parquet(?)
                UNION ALL SELECT ?, ?::DATE, 'Stock', ?, ?, ?, ?, ?) TO ? (FORMAT PARQUET)""",
                       [701 if amended else 700, str(path), KEY[2:], PRIOR, price, price, price, price, volume,
                        str(addition)])
        digest = hashlib.sha256(addition.read_bytes()).hexdigest()
        (folder / "expansions" / f"{PRIOR}.{digest}.parquet").write_bytes(addition.read_bytes())
        record = dict(at=self.saved[PRIOR]["checked"] + 1, attempt=1, expanded=digest,
                      base=hashlib.sha256(path.read_bytes()).hexdigest(), observations=1)
        if previous:
            record.update(at=previous["at"]+3600, attempt=2, previous=previous)
        self.store_supplement(record)
        return record

    def store_supplement(self, record):
        with self.f.db as db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)",
                       ("market_expansion:" + PRIOR, json.dumps(record)))

    def test_dated_volume_only_supplement_preserves_both_actual_closes_and_the_previous_packet(self):
        for price, exact, sale, shares in ((.083, .0828, .081, 800), (.256, .2558, .260, 801),
                                           (3.83, 3.8291, 3.85, 801)):
            with self.subTest(exact=exact):
                self.prices(price, sale)
                self.dispute(PRIOR, exact, shares, sourceFields={KEY: {"nasdaq": ["v"]}})
                self.supplement(exact, 800)
                previous = self.build(pair_supplements=False)
                old = packet(previous[1])
                self.assertEqual(set(old["isolatedMoves"]), {PEER})
                current = self.build()
                data = packet(current[1])
                self.assertEqual(data["isolatedMoves"].pop(KEY),
                                 [self.sid, PRIOR, price, "tencent_close", DAY, sale, "tencent_close"])
                self.assertEqual(old, data)
                self.assertTrue(once._only_display_additions(*current[:2], previous[0], previous))
                self.assertEqual(current, self.build())
                self.assertEqual(previous, self.build(pair_supplements=False))

    def test_only_authentic_append_only_supplements_seen_by_the_current_review_are_eligible(self):
        self.dispute(PRIOR, 11.003, 801)
        self.check(False)
        saved = self.supplement(11.003, 800)
        self.check()
        for bad in (dict(at=self.saved[DAY]["checked"]+1), dict(base="0"*64), dict(expanded="0"*64),
                    dict(at=0), dict(at=True), dict(attempt=3)):
            with self.subTest(bad=bad):
                self.store_supplement(dict(saved, **bad))
                self.check(False)
        self.supplement(11.003, 800, amended=True)
        self.check(False)
        self.supplement(11.002, 800, previous=saved)
        self.check(False)
        self.supplement(11.003, 800, previous=saved)
        self.check()

    def test_supplement_cannot_clear_price_identity_tape_receipt_or_trade_objections(self):
        self.dispute(PRIOR, 11.003, 801)
        for exact, volume in ((11.002, 800), (11.003, 0), (11.003, 799), (11.003, 802)):
            with self.subTest(exact=exact, volume=volume):
                self.supplement(exact, volume)
                self.check(False)
        self.supplement(11.003, 800)
        for changes in (dict(conflictFields={KEY: ["c", "v"]}), dict(zeroPending={KEY: dict(securityId=self.sid)}),
                        dict(sourceFields={KEY: {"nasdaq": ["c"]}}),
                        dict(screenReceipts={KEY: dict(securityId=self.sid, captured=self.saved[PRIOR]["checked"],
                                                       quote="wrong")}),
                        dict(cta=dict(day=PRIOR, regular={KEY: dict(securityId=self.sid, close=10., volume=500)}))):
            with self.subTest(changes=changes):
                self.dispute(PRIOR, 11.003, 801, **changes)
                self.check(False)
        self.dispute(PRIOR, 11.003, 801)
        with patch.dict(self.f.snap.issues, {KEY: replace(self.f.snap.issues[KEY], sid="other")}):
            self.check(False)
        self.check()
        self.prices(11., 11.)
        self.check(False)
        self.prices(12., 13.)
        self.check(False)

    def test_supplement_for_ambiguous_symbols_cannot_join_another_class(self):
        snap = self.f.snap
        record = self.saved[DAY]["checked"]
        self.enterContext(patch(__name__+".KEY", "s:ZPAIR.A"))
        self.dispute(PRIOR, 11.003, 801)
        self.supplement(11.003, 800)
        self.enterContext(patch.dict(snap.issues, {KEY: replace(snap.issues["s:ZPAIR"], ticker=KEY)}))
        prior = dict(snap.issues)
        keys = {KEY, PEER}

        def supplement(refs):
            preview_pairs._supplement_prior(self.f.db, snap, PRIOR, prior, keys, refs, record)
            return refs

        self.assertEqual(supplement({})[KEY].close, 11.003)
        for directory in (snap.issues, prior):
            with patch.dict(directory, {"s:ZPAIR$A": directory[PEER]}):
                self.assertEqual(supplement({}), {})
        original = {KEY: object()}
        self.assertEqual(supplement(original.copy()), original)

    def test_offline_addition_requires_unchanged_original_pairs_and_can_replay_its_own_digest(self):
        self.dispute(PRIOR, 11.003, 801)
        self.supplement(11.003, 800)
        previous, data, _ = self.build(pair_supplements=False)
        current, latest, _ = self.build()
        self.assertNotEqual(data, latest)
        self.enterContext(patch.object(once, "DATA", self.f.root))
        self.enterContext(patch.object(once.screener, "strategies"))
        self.enterContext(patch.object(once.blocks, "site_block", return_value=b"site"))
        sender = Mock()
        sender.publish.return_value = "transition"
        sender.block.side_effect = lambda slot, body, stamp: once.blocks.digest(body)

        def publish(old):
            info = dict(self.before, count=4, closing=old)
            sender.state.return_value = dict(revision="previous", info=info, inventory=[],
                                             active=dict(api="a", site="old", closing=old["digest"]))
            return once.publish_preview(sender, self.f.snap, self.status, None, "d"*40, self.now)

        self.assertEqual(publish(previous)["closing"], current)
        self.assertEqual(publish(current)["closing"], current)
        for field, offset, value in (("isolatedMoves", 2, 10.9), ("isolatedCloses", 2, 12.1)):
            changed = packet(data)
            changed[field][PEER][offset] = value
            body = once.blocks.frame({"bars": once.blocks.pack(once.encode(changed))})
            with self.assertRaisesRegex(ValueError, "无法复现"):
                publish(dict(previous, digest=once.blocks.digest(body)))
        self.assertEqual(sender.publish.call_count, 2)

    def test_older_cta_gap_is_outside_the_pair_and_every_historical_byte_is_unchanged(self):
        frozen = deepcopy((self.before, self.f.snap.items, self.f.snap.trades))
        summary, current, _ = self.build()
        body = self.check()
        self.assertEqual(body, packet(current))
        self.assertEqual(body["isolatedCloses"][KEY], [self.sid, DAY, 12., "tencent_close"])
        self.assertEqual(body.pop("isolatedMoves")[KEY],
                         [self.sid, PRIOR, 11., "tencent_close", DAY, 12., "tencent_close"])
        old = once.blocks.frame({"bars": once.blocks.pack(once.encode(body))})
        for options in (dict(strict_anchor_volume=True), dict(original_pricing=True)):
            previous, payload, _ = self.build(**options)
            self.assertEqual(old, payload)
            self.assertEqual(previous, dict(summary, digest=once.blocks.digest(old)))
        for options in (dict(book=None), dict(moves=False)):
            self.assertNotIn("isolatedMoves", packet(self.build(**options)[1]))
        self.assertEqual((self.before, self.f.snap.items, self.f.snap.trades), frozen)
        self.assertEqual(self.f.snap.items[KEY]["priorCloseDays"], [FIRST])

    def test_price_only_review_survives_range_and_share_count_differences_after_cache_rotation(self):
        self.market(PRIOR, 11., 500, high=12.4)
        self.review(conflicts={KEY: "range"}, conflictIds={KEY: self.sid},
                    conflictFields={KEY: ["h"]}, sourceFields={KEY: {"market": ["h"]}})
        self.check()
        self.market(PRIOR, 11., 800)
        self.dispute(PRIOR, 11., 800)
        self.batch(PRIOR, 11., 800, netchange="-2", pctchange="-15.385%")
        self.check()
        self.batch(DAY, 12., netchange="1", pctchange="9.091%")
        self.assertFalse(preview_nasdaq.read_batch(self.f.snap, PRIOR, FIRST).verified)
        self.check()
        self.market(DAY, 12., 750)
        self.dispute(DAY, 12., 750)
        self.check()
        self.dispute(PRIOR, 11., 800, screenReceipts={KEY: {"securityId": self.sid, "quote": "other"}})
        self.check(False)

    def test_disputed_prior_price_or_absent_market_volume_proof_cannot_be_filled_from_today(self):
        self.dispute(PRIOR, 11., 800)
        self.check(False)
        for price, volume in ((11., 0), (11.05, 800), (11., 800)):
            self.market(PRIOR, price, volume)
            self.check((price, volume) == (11., 800))
        for price, volume in ((11., 0), (12., 800)):
            self.dispute(PRIOR, price, volume)
            self.check(False)
        self.dispute(PRIOR, 11., 800, conflictFields={KEY: ["c", "v"]})
        self.check(False)

    def test_later_objection_only_removes_its_own_pair(self):
        path = close_review.late_path(self.f.screen, PRIOR)
        for fields, expected in ((dict(v=[500, 900]), True), (dict(v=[500, 0]), False),
                                 (dict(c=[11., 11.01]), False), (dict(securityId="retired", c=[11., 12.]), True)):
            item = dict(securityId=self.sid, captured=self.saved[PRIOR]["checked"]+1)
            entries = {KEY: dict(item, **fields)}
            save_json(path, dict(day=PRIOR, entries=entries, digest=close_review.evidence_digest([PRIOR, entries])))
            body = self.check(expected)
            self.assertIn(KEY, body["isolatedCloses"])

    def test_no_prior_or_current_zero_carry_halt_or_wrong_identity_can_authorize_a_pair(self):
        for day, price in ((PRIOR, 11.), (DAY, 12.)):
            for changes in (dict(empty=[KEY]), dict(zeroPending={KEY: dict(securityId=self.sid)}),
                            dict(cta=dict(day=day, previous={KEY: dict(securityId=self.sid, previous=FIRST)})),
                            dict(cta=dict(day=day, regular={KEY: dict(securityId=self.sid, close=price+.1, volume=1)}))):
                with self.subTest(day=day, changes=changes):
                    self.review(day, **changes)
                    self.check(False)
            self.review(day)
            for field in ("missingTradeDays", "priorCloseDays"):
                with patch.dict(self.f.snap.items[KEY], {field: [day]}):
                    self.check(False)
            proof = dict(name=NAME, sid=self.sid, symbol=KEY[2:], day=day, start=PRIOR,
                         at="09:00:00", code="T12", published=int(session_close(day).timestamp()), sha256="a"*64)
            with self.f.db:
                self.f.db.execute("INSERT INTO metadata VALUES(?,?)", ("halts:"+day, json.dumps(dict(proofs={KEY: proof}))))
            self.check(False)
            with self.f.db:
                self.f.db.execute("DELETE FROM metadata WHERE name=?", ("halts:"+day,))
            with self.f.db:
                self.f.db.execute("UPDATE bars SET volume=0 WHERE ticker=? AND day=?", (KEY, day))
            self.check(False)
            with self.f.db:
                self.f.db.execute("UPDATE bars SET volume=500 WHERE ticker=? AND day=?", (KEY, day))
        for name in ("missingSymbols", "haltedSymbols", "emptySymbols", "identityHolds"):
            with patch.dict(self.status, {name: [KEY]}):
                self.check(False)
        with patch.dict(self.f.snap.issues, {KEY: replace(self.f.snap.issues[KEY], sid="other")}):
            self.check(False)

    def test_late_append_requires_a_matching_independent_candle(self):
        seq = self.f.db.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (PRIOR, PEER)).fetchone()[0]
        self.review(seq=seq)
        self.check(False)
        self.market(PRIOR, 11., 501)
        self.check(False)
        self.market(PRIOR, 11., 500)
        self.check()

    def test_only_the_current_interval_can_change_share_units(self):
        symbol = KEY[2:]
        self.book.splits[symbol] = {PRIOR: 20.}
        self.check()
        self.book.splits[symbol] = {DAY: 20.}
        self.check(False)
        self.book.adjusted.add((symbol, DAY))
        self.check(False)
        self.book.splits.clear()
        self.book.rejected_splits[symbol] = {DAY: "disputed"}
        self.check(False)
        self.book.rejected_splits.clear()
        self.book.segments[symbol] = [(FIRST, PRIOR, 2., .5)]
        self.check(False)
        self.book.segments.clear()
        self.book.cash[symbol] = {DAY: .10}
        self.check()

    def test_a_newer_provider_can_dispute_the_change_without_disputing_the_last_sale(self):
        self.batch(DAY, 12., netchange="1", pctchange="9.091%")
        self.check()
        self.batch(DAY, 12., pending=True, netchange="-.5", pctchange="-4%")
        self.assertIn(KEY, self.check(False)["isolatedCloses"])
        self.batch(DAY, 12., pending=True, netchange="1", pctchange="9.091%")
        self.check()
        self.batch(DAY, 12., netchange="0", pctchange="0%")
        self.assertIn(KEY, self.check(False)["isolatedCloses"])

    def prices(self, previous, latest, *, source="tencent_close"):
        with self.f.db:
            for day, value in ((PRIOR, previous), (DAY, latest)):
                self.f.db.execute("""UPDATE bars SET open=?,high=?,low=?,close=?,source=?
                                     WHERE ticker=? AND day=?""", (value, value, value, value, source, KEY, day))
        self.f.reload()

    def test_supported_rounding_can_explain_a_provider_change_but_never_replaces_the_two_prints(self):
        for prior, exact, latest, sale in ((.453, .4525, .474, .474), (.392, .3922, .380, .3801),
                                           (7.13, 7.125, 7.14, 7.14)):
            with self.subTest(prior=prior, latest=latest):
                self.prices(prior, latest)
                self.market(PRIOR, exact, 750)
                self.dispute(PRIOR, exact, 750)
                self.market(DAY, sale, 500)
                change = Decimal(str(sale)) - Decimal(str(exact))
                pct = change * 100 / Decimal(str(exact))
                self.batch(DAY, sale, netchange=str(change), pctchange=f"{pct:.3f}%")
                body = self.check()
                self.assertEqual(body["isolatedMoves"][KEY],
                                 [self.sid, PRIOR, prior, "tencent_close", DAY, latest, "tencent_close"])
                self.assertEqual(body["isolatedCloses"][KEY][2], latest)
                self.batch(DAY, sale, netchange=str(-change), pctchange=f"{-pct:.3f}%")
                self.check(False)
        self.prices(7.13, 7.14, source="marketparquet")
        self.batch(DAY, 7.14, netchange=".015", pctchange="0.211%")
        self.check(False)

    def test_equal_rounded_closes_must_not_conceal_a_nonflat_move(self):
        self.prices(.492, .492)
        self.market(PRIOR, .4917, 750)
        self.dispute(PRIOR, .4917, 750)
        self.market(DAY, .4921, 500)
        self.assertIn(KEY, self.check(False)["isolatedCloses"])
        self.market(DAY, .4917, 500)
        self.check()
        self.batch(DAY, .4917, netchange="0.0001", pctchange="0.020%")
        self.check(False)
        self.market(PRIOR, .4914, 750)
        self.dispute(PRIOR, .4914, 750)
        self.check(False)
