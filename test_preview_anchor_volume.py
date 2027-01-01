"""A frozen volume hold cannot erase a later pair of fully checked trades."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_preview
import close_review
import cloud_once as once
import daily_store as store
from market_sessions import DELAY, session_close
from screen_data import save_json
import security_master as ids
from test_preview_rebuild import packet
import test_preview_trail as trail
from test_screen_data import save_events


K = "s:ZMOCKX"
FIRST, PRIOR, DAY = trail.BASE, trail.MIDDLE, trail.END
TRADES = ((FIRST, 3.25, 250000), (PRIOR, 3.10, 92500), (DAY, 3.42, 37100))
RANGES = ((3.01, 3.25, 2.90), (3.45, 3.5987, 3.005), (3.28, 3.42, 3.15))


def frame(body):
    return once.blocks.frame({"bars": once.blocks.pack(once.encode(body))})


class FrozenVolumeTests(unittest.TestCase):
    def setUp(self):
        self.f = f = trail.PreviewTrailTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.object(once.requests.Session, "request", side_effect=AssertionError("network")))
        stock = dict(name="Fixture Holdings - Class A", category="equity_candidate", exchange_code="Q")
        with patch.dict(trail.BOOK, {K: stock}):
            for i, (day, price, volume) in enumerate(TRADES):
                ids.observe(f.path, day, trail.BOOK)
                source = "marketparquet" if day == PRIOR else "tencent_close"
                bar = store.DailyBar(K, day, *RANGES[i], price, volume, source)
                self.assertEqual(store.append(f.db, day, [bar], {K}), 1)
                f.stage(day, (trail.A, trail.I), 10. + i)
                if day == FIRST:
                    version = store.bar_versions(f.path)[0]
        f.reload()
        self.sid = f.snap.issues[K].sid
        f.screen.mkdir(exist_ok=True)
        save_events(f.screen, end=FIRST)
        deadlines = [[d, int((session_close(d) + DELAY).timestamp())] for d in (PRIOR, DAY)]
        self.before = dict(asof=FIRST, layout=2, source="a"*40, identity="frozen", count=len(f.snap.items),
                           version=version, update=dict(deadlines=deadlines))
        self.pending = once.screener.ActionsPending(DAY, FIRST, {})
        self.status = dict(day=DAY, step=3, stages=[], pendingReviews={})
        self.now = session_close(DAY) + timedelta(hours=10)
        self.review = dict(close_review.read(f.db, FIRST), conflicts={K: "Nasdaq 与本地成交量不符"},
                           conflictIds={K: self.sid}, conflictFields={K: ["v"]}, sourceFields={K: {"nasdaq": ["v"]}},
                           nasdaqDisputes={K: [3.25, 260000]})
        close_review.save(f.db, FIRST, self.review)

    def build(self, **changes):
        return close_preview.build(self.f.snap, self.status, self.pending, self.before, self.now,
                                   book=once.Actions(self.f.screen), **changes)

    def check(self, accepted):
        body = packet(self.build()[1])
        self.assertIn(trail.A, body["sourceMoves"])
        self.assertIn(trail.I, body["rows"])
        for rows in (body["rows"], body["trail"][0]["rows"], body["sourceMoves"]):
            self.assertEqual(K in rows, accepted)
        return body

    def test_only_the_frozen_price_is_used_and_the_checked_pair_is_adjacent(self):
        old = packet(self.build(strict_anchor_volume=True)[1])
        self.assertEqual(old["isolatedCloses"][K], [self.sid, DAY, 3.42, "tencent_close"])
        self.assertNotIn(K, old["sourceMoves"])
        current = self.check(True)
        self.assertEqual(current["trail"][0]["rows"][K][3:], [3.25, *RANGES[1], 3.10, 92500, "marketparquet"])
        self.assertEqual(current["rows"][K][3:], [3.10, *RANGES[2], 3.42, 37100, "tencent_close"])
        self.assertEqual(current["sourceMoves"][K], [self.sid, PRIOR, 3.10, DAY, 3.42])
        self.assertNotIn(K, current.get("isolatedCloses", {}))
        self.assertNotIn(K, current.get("pendingAdjustments", {}))
        self.assertNotIn(K, current.get("moves", {}))
        self.assertEqual(close_review.read(self.f.db, FIRST), self.review)
        rows = self.f.db.execute("SELECT day,close,volume FROM bars WHERE ticker=? ORDER BY day", (K,))
        self.assertEqual(tuple(map(tuple, rows)), TRADES)
        for qty in (250000, 260000):
            self.assertNotIn(str(qty), once.encode(current).decode())

    def test_only_a_dated_same_issue_same_price_positive_observation_can_lift_the_hold(self):
        changes = [
            dict(conflictIds={}), dict(conflictFields={K: ["c", "v"]}), dict(nasdaqDisputes={}),
            dict(sourceFields={K: {"nasdaq": ["v"], "market": ["v"]}}), dict(sourceFields={K: {"market": ["v"]}}),
            dict(zeroPending={K: {"securityId": self.sid}}), dict(empty=[K]),
            dict(cta=dict(day=FIRST, previous={K: {"securityId": self.sid, "previous": "2026-12-28"}})),
        ]
        changes.extend(dict(nasdaqDisputes={K: record}) for record in (
            [3.26, 260000], [3.251, 260000], [3.10, 260000], [3.25, 0], [3.25, "260000"],
            [3.25, True], [3.25], [], [3.25, 2**53], None))
        for fields in changes:
            with self.subTest(fields=fields):
                close_review.save(self.f.db, FIRST, dict(self.review, **fields))
                self.check(False)

    def test_receipts_and_later_price_evidence_remain_bound_to_their_observation(self):
        proof = dict(captured=self.review["checked"], securityId=self.sid,
                     quote=close_review.evidence_digest([3.25, 260000]))
        for receipt in (proof, None, dict(proof, captured=0), dict(proof, securityId="other"),
                        dict(proof, quote=close_review.evidence_digest([3.26, 260000]))):
            with self.subTest(receipt=receipt):
                close_review.save(self.f.db, FIRST, dict(self.review, screenReceipts={K: receipt}))
                self.check(receipt == proof)
        close_review.save(self.f.db, FIRST, self.review)
        path = self.f.screen / "closing_quotes" / (FIRST + ".json")
        quote = dict(asof=FIRST, price=3.25, volume=250000, securityId=self.sid, time=FIRST+" 16:03:02",
                     source="tencent_us")
        for changes in (dict(price=3.251), dict(volume=0), dict(securityId="other"), {}):
            save_json(path, {K[2:]: dict(quote, **changes)})
            self.check(not changes)
        records = {K: dict(securityId=self.sid, captured=self.review["checked"] + 1, c=[3.25, 3.26])}
        save_json(close_review.late_path(self.f.screen, FIRST), dict(
            day=FIRST, entries=records, digest=close_review.evidence_digest([FIRST, records])))
        self.check(False)

    def market(self, *, symbol=K[2:], day=FIRST, opening=3.01, high=3.25, low=2.90, close=3.25, volume=260000):
        path = self.f.path.parent / "incoming" / (FIRST + ".parquet")
        path.parent.mkdir(exist_ok=True)
        with duckdb.connect() as db:
            db.execute("""COPY (SELECT ? AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                ? AS open, ? AS high, ? AS low, ? AS close, ? AS volume) TO ? (FORMAT PARQUET)""",
                       [symbol, day, opening, high, low, close, volume, str(path)])

    def both_sources(self, price=3.25, volume=260000, local_volume=250000):
        proof = dict(captured=self.review["checked"], securityId=self.sid,
                     quote=close_review.evidence_digest([price, volume]))
        review = dict(self.review, screenReceipts={K: proof}, nasdaqDisputes={K: [price, volume]},
                      sourceFields={K: {"nasdaq": ["v"], "market": ["v"]}})
        close_review.save(self.f.db, FIRST, review)
        archived = dict(asof=FIRST, price=price, volume=local_volume,
                        securityId=self.sid, time=FIRST+" 16:03:02", source="tencent_us")
        save_json(self.f.screen / "closing_quotes" / (FIRST + ".json"), {K[2:]: archived})

    def test_market_and_nasdaq_each_need_a_positive_same_close_for_the_frozen_day(self):
        self.both_sources()
        self.check(False)
        for fields in (dict(day=PRIOR), dict(symbol="OTHER"), dict(close=3.249), dict(volume=0),
                       dict(volume=260000.5), dict(high=3.6), {}):
            with self.subTest(fields=fields):
                self.market(**fields)
                self.check(not fields)

    def test_an_independently_corrected_intermediate_volume_keeps_its_own_proof(self):
        f = self.f
        # Reuse the fixture listing with a second observed volume dispute.
        with f.db:
            for date, close, initial in ((FIRST, 8.90, 2000000), (PRIOR, 8.75, 1000000), (DAY, 8.60, 1250000)):
                f.db.execute("""UPDATE bars SET open=?,high=?,low=?,close=?,volume=?,source='tencent_close'
                                WHERE ticker=? AND day=?""", (close, close, close, close, initial, K, date))
            seq = f.db.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (PRIOR, K)).fetchone()[0]
            proof = dict(time=PRIOR+" 16:02:02", ohlc=[8.75]*4)
            f.db.execute("INSERT INTO volume_proofs VALUES(1,?,?,?,?,8.75,1000000,1008800,1008800,?,?)",
                         (seq, K, PRIOR, self.sid, close_review.read(f.db, PRIOR)["checked"], json.dumps(proof)))
        archive = f.screen / "closing_quotes" / (PRIOR + ".json")
        quote = dict(asof=PRIOR, price=8.75, volume=1000000, securityId=self.sid, time=PRIOR+" 16:01:02",
                     source="tencent_us")
        save_json(archive, {K[2:]: quote})
        f.reload()
        self.both_sources(8.90, 1900000, 2000000)
        self.market(opening=8.90, high=8.90, low=8.90, close=8.90, volume=1900000)
        body = self.check(True)
        self.assertEqual(body["trail"][0]["rows"][K][7:9], [8.75, 1008800])
        self.assertEqual(body["sourceMoves"][K], [self.sid, PRIOR, 8.75, DAY, 8.60])
        self.assertEqual(json.loads(archive.read_bytes()), {K[2:]: quote})
        save_json(archive, {K[2:]: dict(quote, price=8.99)})
        self.check(False)

    def test_a_bound_full_session_halt_at_any_step_is_still_a_veto(self):
        for day in (FIRST, PRIOR, DAY):
            proof = dict(name=self.f.snap.issues[K].name, sid=self.sid, symbol=K[2:], day=day, start=FIRST,
                         at="09:00:00", code="T12", published=int(session_close(day).timestamp()), sha256="a"*64)
            with self.f.db:
                self.f.db.execute("INSERT INTO metadata VALUES(?,?)",
                                  ("halts:"+day, json.dumps(dict(proofs={K: proof}))))
            with self.subTest(day=day):
                self.check(False)
            with self.f.db:
                self.f.db.execute("DELETE FROM metadata WHERE name=?", ("halts:"+day,))
        self.check(True)

    def test_conflicting_tape_and_explicit_no_trade_status_cannot_restore_a_pair(self):
        for field in ("haltedSymbols", "emptySymbols"):
            with self.subTest(field=field), patch.dict(self.status, {field: [K]}):
                self.check(False)
        for day, price, volume in TRADES:
            saved = close_review.read(self.f.db, day)
            for close, shares in ((price, 0), (price + .001, volume), (price, volume)):
                sale = dict(securityId=self.sid, close=str(close), volume=str(shares))
                with self.subTest(day=day, close=close, shares=shares):
                    cta = dict(day=day, regular={K: sale})
                    close_review.save(self.f.db, day, dict(saved, cta=cta))
                    self.check(close == price and shares == volume)
            close_review.save(self.f.db, day, saved)

    def test_no_zero_trade_newer_dispute_or_broken_identity_can_join_the_chain(self):
        f = self.f
        for day, price, volume in TRADES:
            with self.subTest(day=day):
                with f.db:
                    f.db.execute("UPDATE bars SET volume=0 WHERE ticker=? AND day=?", (K, day))
                self.check(False)
                with f.db:
                    f.db.execute("UPDATE bars SET volume=? WHERE ticker=? AND day=?", (volume, K, day))
                with patch.dict(f.snap.items[K], missingTradeDays=[day]):
                    self.check(False)
                if day != FIRST:
                    saved = close_review.read(f.db, day)
                    dispute = dict(saved, conflicts={K: "volume"}, conflictIds={K: self.sid},
                                   conflictFields={K: ["v"]}, sourceFields={K: {"nasdaq": ["v"]}},
                                   nasdaqDisputes={K: [price, 1]})
                    close_review.save(f.db, day, dispute)
                    self.check(False)
                    close_review.save(f.db, day, saved)
        with patch.dict(f.snap.issues, {K: replace(f.snap.issues[K], sid="another issue")}):
            self.check(False)
        save_events(f.screen, end=FIRST, splits=[(K[2:], DAY, "1:2")])
        body = packet(self.build()[1])
        self.assertIn(K, body["rows"])
        self.assertNotIn(K, body["sourceMoves"])
        self.assertIn(trail.A, body["sourceMoves"])

    def test_matching_older_packet_can_be_repacked_without_advancing_review_or_changing_other_prices(self):
        self.market()
        self.both_sources()
        self.enterContext(patch.object(once, "DATA", self.f.root))
        self.enterContext(patch.object(once.screener, "strategies"))
        self.enterContext(patch.object(once.blocks, "site_block", return_value=b"fixture site"))
        sender = Mock()
        sender.block.side_effect = lambda slot, content, stamp: once.blocks.digest(content)
        sender.publish.return_value = "updated"
        previous, old, _ = self.build(strict_anchor_volume=True)
        summary, current, _ = self.build()
        self.assertEqual(summary, dict(previous, digest=once.blocks.digest(current), stocks=previous["stocks"] + 1))

        def replay(body, **updates):
            active = dict(previous, digest=once.blocks.digest(frame(body)), **updates)
            state = dict(revision="before", inventory=[], info=dict(self.before, source="b"*40, closing=active),
                         active=dict(site="old", api="api", d0="daily", h0="history", closing=active["digest"]))
            sender.state.return_value = state
            frozen = deepcopy(state)
            result = once.publish_preview(sender, self.f.snap, self.status, None, "e"*40, self.now)
            self.assertEqual(state, frozen)
            return result

        self.assertEqual(replay(packet(old))["closing"], summary)
        sent = {call.args[0]: call.args[1] for call in sender.block.call_args_list}
        self.assertEqual(sent, {"site": b"fixture site", "closing": current})
        active = sender.publish.call_args.args[2]
        self.assertEqual((active["api"], active["d0"], active["h0"]), ("api", "daily", "history"))
        sender.reset_mock()
        for update in (dict(checked=previous["checked"]-1), dict(step=2), dict(stocks=previous["stocks"]+2)):
            with self.subTest(update=update), self.assertRaises(ValueError):
                replay(packet(old), **update)
        for group, key, index, value in (("isolatedCloses", K, 0, "other"), ("isolatedCloses", K, 2, 3.41),
                                         ("rows", trail.A, 8, 2000), ("sourceMoves", trail.A, 2, 10.01),
                                         ("trail", trail.A, 7, 11.05)):
            body = packet(old)
            rows = body[group][0]["rows"] if group == "trail" else body[group]
            rows[key][index] = value
            with self.subTest(group=group, index=index), self.assertRaises(ValueError):
                replay(body)
        sender.block.assert_not_called()
        sender.publish.assert_not_called()

    def test_replay_also_rejects_changes_on_the_new_side_of_the_comparison(self):
        strict = self.build(strict_anchor_volume=True)
        summary, current, _ = self.build()

        def accepted(changed):
            payload = frame(changed)
            enriched = dict(summary, digest=once.blocks.digest(payload))
            return once._only_restored_chains(enriched, payload, strict[0], strict)

        self.assertTrue(accepted(packet(current)))
        for field in ("rows", "trail", "sourceMoves", "isolatedCloses", "prior", "identity", "latest", "source"):
            body = packet(current)
            row, middle = body["rows"][K], body["trail"][0]["rows"]
            if field == "rows":
                body["rows"][trail.A][7] = int(body["rows"][trail.A][7])
            elif field == "trail":
                middle[trail.A][8] += 1
            elif field == "sourceMoves":
                body["sourceMoves"][trail.A][2] += .01
            elif field == "isolatedCloses":
                body[field] = packet(strict[1])[field]
            elif field == "prior":
                middle[K][7] -= .01
            elif field == "identity":
                middle[K][0] = "other"
            elif field == "latest":
                row[7] += .01
            else:
                row[9] = "marketparquet"
            with self.subTest(field=field):
                self.assertFalse(accepted(body))
