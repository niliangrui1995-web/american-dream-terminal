"""Integration checks for multiple scheduled closes with a delayed action ledger."""
from copy import deepcopy
import hashlib
import json
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_preview
import close_review
import cloud_once as once
from market_sessions import DELAY, session_close
from screen_data import read_json, save_json
from test_market_cap import feed, quote
from test_preview_rebuild import packet
import test_preview_trail as trail
from test_screen_data import save_events
from test_updates import utc


class ContinuousPreview(unittest.TestCase):
    def setUp(self):
        self.f = f = trail.PreviewTrailTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.setup_chain()
        self.now = utc(trail.END + "T21:45")
        review = close_review.read(f.db, trail.END)
        review.update(step=1, checked=int(self.now.timestamp()))
        close_review.save(f.db, trail.END, review)
        deadlines = [[d, int((session_close(d) + DELAY).timestamp())] for d in f.days[1:]]
        self.before = dict(f.before, source="a"*40, layout=2, count=5, identity="frozen",
                           update=dict(deadlines=deadlines),
                           closing=dict(day=trail.MIDDLE, step=4, version=f.before["version"]+3,
                                        baseDay=trail.BASE, baseSource="b"*40, ledgerThrough=trail.BASE,
                                        checked=int(utc(trail.END + "T13:40").timestamp()), digest="e"*64))
        self.status = once.closed_status(f.snap, self.now)
        self.status["pendingReviews"] = {trail.END: ["待核"]}
        self.pending = once.screener.ActionsPending(trail.END, trail.BASE, {})
        self.enterContext(patch.object(once.market_cap, "_now", return_value=self.now))
        payload = feed(dict(quote("AAPL", "Apple Inc.", "$14", "500"),
                            netchange="1", pctchange="7.692%"), asof=trail.END)
        save_json(f.path.parent / "market_caps" / "source.json", dict(
            day=trail.END, captured=trail.END+"T21:40:00+00:00", verified=True,
            payload=payload.decode(), sha256=hashlib.sha256(payload).hexdigest()))

    def build(self):
        return close_preview.build(self.f.snap, self.status, self.pending, self.before, self.now)

    def earlier_action(self):
        f = self.f
        f.screen.mkdir(exist_ok=True)
        save_events(f.screen, cash=[("AAPL", trail.MIDDLE, .2), ("AAPL", trail.END, .3)], end=trail.MIDDLE)
        book = once.Actions(f.screen)
        self.pending.through = book.through
        sid = f.book[trail.A].sid
        review = close_review.read(f.db, trail.END)
        close_review.save(f.db, trail.END, dict(review, conflicts={trail.A: "high"},
                          conflictIds={trail.A: sid}, conflictFields={trail.A: ["h"]},
                          sourceFields={trail.A: {"market": ["h"]}}))

        def read(**options):
            return packet(close_preview.build(f.snap, self.status, self.pending, self.before,
                                              self.now, book=book, **options)[1])

        return read, sid

    def test_latest_range_dispute_keeps_only_independently_verified_earlier_action(self):
        read, sid = self.earlier_action()
        with patch.object(trail.ids, "directory", wraps=trail.ids.directory) as lookup:
            previous = read(original_pricing=True)
            reads = lookup.call_count
            lookup.reset_mock()
            data = read()
            self.assertLessEqual(lookup.call_count, reads)
        self.assertNotIn("pendingAdjustments", previous)
        # The range remains disputed. Only the already verified earlier
        # distribution and the separate pair of source prices may be added.
        self.assertEqual(data, dict(previous,
            pendingAdjustments={trail.A: [sid, [[trail.MIDDLE, "cash"]]]},
            isolatedMoves={trail.A: [sid, trail.MIDDLE, 13, "tencent_close", trail.END, 14, "tencent_close"]}))
        self.assertEqual(data["isolatedCloses"][trail.A], [sid, trail.END, 14, "tencent_close"])
        for group in ("rows", "moves", "preciseMoves", "sourceMoves", "priceMoves"):
            self.assertNotIn(trail.A, data.get(group, {}))
        self.assertEqual(set(data["trail"][0]["rows"]), {trail.B, trail.I})
        self.assertEqual(data["rows"], packet(self.build()[1])["rows"])

    def test_verified_split_survives_a_missing_latest_candle_but_cannot_create_one(self):
        f = self.f
        f.screen.mkdir(exist_ok=True)
        save_events(f.screen, splits=[("AAPL", trail.MIDDLE, "1:2")], end=trail.MIDDLE)
        self.pending.through = trail.MIDDLE
        with f.db as db:
            db.execute("UPDATE bars SET open=24,high=25,low=23,close=24 WHERE day=? AND ticker=?",
                       (trail.MIDDLE, trail.A))
            db.execute("DELETE FROM bars WHERE day=? AND ticker=?", (trail.END, trail.A))
        f.reload()
        data = packet(close_preview.build(f.snap, self.status, self.pending, self.before,
                                          self.now, book=once.Actions(f.screen))[1])
        self.assertEqual(data.get("pendingAdjustments"),
                         {trail.A: [f.book[trail.A].sid, [[trail.MIDDLE, "split"]]]})
        self.assertNotIn(trail.A, data["trail"][0]["rows"])
        for group in ("rows", "moves", "preciseMoves", "sourceMoves", "priceMoves", "isolatedCloses", "isolatedMoves"):
            self.assertNotIn(trail.A, data.get(group, {}))

    def test_earlier_action_cannot_cross_a_disputed_or_wrong_listing(self):
        read, sid = self.earlier_action()
        for day in (trail.BASE, trail.MIDDLE):
            review = close_review.read(self.f.db, day)
            close_review.save(self.f.db, day, dict(review, conflicts={trail.A: "unresolved"},
                                                   conflictIds={trail.A: sid}))
            self.assertNotIn(trail.A, read().get("pendingAdjustments", {}))
            close_review.save(self.f.db, day, review)
        with patch.dict(self.f.snap.items[trail.A], securityId="reused"):
            self.assertNotIn(trail.A, read().get("pendingAdjustments", {}))
        with patch.dict(self.f.snap.items[trail.A], priorCloseDays=[trail.MIDDLE]):
            self.assertNotIn(trail.A, read().get("pendingAdjustments", {}))
        quote = dict(self.f.quote, securityId=sid, volume=1200)
        save_json(self.f.archive, {"AAPL": quote})
        self.assertNotIn(trail.A, read().get("pendingAdjustments", {}))

    def test_stage_four_to_stage_one_uses_the_immediate_predecessor_only(self):
        summary, data, _ = self.build()
        self.assertEqual((summary["step"], summary["stocks"], summary["indices"]), (1, 2, 1))
        self.assertEqual(summary["baseSource"], "b"*40)
        self.assertEqual(summary["trail"], [trail.MIDDLE])
        value = packet(data)
        self.assertEqual(value["baseDay"], trail.BASE)
        self.assertEqual(value["trail"][0]["day"], trail.MIDDLE)
        self.assertEqual(value["trail"][0]["rows"][trail.A][2:4], [2, 12])
        self.assertEqual(value["rows"][trail.A][2:4], [3, 13])
        self.assertEqual(value["moves"][trail.A][1:], [13, 13, 14, 1, 7.692, 1])
        self.assertEqual(self.build()[1], data)
        self.pending.through = trail.MIDDLE
        self.assertEqual(self.build()[0]["ledgerThrough"], trail.MIDDLE)
        review = close_review.read(self.f.db, trail.MIDDLE)
        review["conflicts"] = {trail.B: "报价待核"}
        close_review.save(self.f.db, trail.MIDDLE, review)
        filtered = packet(self.build()[1])
        self.assertEqual(set(filtered["rows"]), {trail.A, trail.I})
        self.assertEqual(set(filtered["trail"][0]["rows"]), {trail.A, trail.I})
        self.assertEqual(filtered["moves"], value["moves"])

    def test_exact_move_uses_the_corrected_intermediate_volume_not_the_frozen_base(self):
        f = self.f
        self.before["update"]["volumeRevision"] = 0
        self.now = utc("2027-01-01T06:40")
        self.status["step"] = 3
        review = close_review.read(f.db, trail.END)
        close_review.save(f.db, trail.END, dict(review, market="ready", step=3, checked=int(self.now.timestamp())))
        payload = feed(dict(quote("AAPL", "Apple Inc.", "$13.995", "500"),
                            netchange="1", pctchange="7.695%"), asof=trail.END)
        save_json(f.path.parent / "market_caps" / "source.json", dict(
            day=trail.END, captured=trail.END+"T21:40:00+00:00", verified=True,
            payload=payload.decode(), sha256=hashlib.sha256(payload).hexdigest()))
        folder = f.path.parent / "incoming"
        folder.mkdir()
        with duckdb.connect() as con:
            for day, price, volume in ((trail.MIDDLE, 13, 730), (trail.END, 14, 500)):
                con.execute("""COPY (SELECT 'AAPL' AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                             ? AS open, ? AS high, ? AS low, ? AS close, ? AS volume) TO ? (FORMAT PARQUET)""",
                            [day, price-1, price+1, price-2, price-.005, volume, str(folder / (day + ".parquet"))])
        self.assertNotIn("preciseMoves", packet(self.build()[1]))
        seq = f.db.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (trail.MIDDLE, trail.A)).fetchone()[0]
        with f.db:
            f.db.execute("INSERT INTO volume_proofs VALUES(1,?,?,?,?,13,500,730,730,?,?)",
                         (seq, trail.A, trail.MIDDLE, f.book[trail.A].sid,
                          close_review.read(f.db, trail.MIDDLE)["checked"],
                          json.dumps(dict(time=trail.MIDDLE+" 16:02:00", ohlc=[12, 14, 11, 12.995]))))
        f.snap = f.snap.refreshed()
        result = packet(self.build()[1])
        self.assertEqual(result["trail"][0]["rows"][trail.A][8], 730)
        self.assertEqual(result["preciseMoves"][trail.A][1:], [13, 12.995, 13.995, 1, 7.695, 1])

    def test_missing_or_extra_dates_and_regressions_never_create_a_chain(self):
        dates = self.before["update"]["deadlines"]
        for bad in (dates[:1], dates[1:], dates[::-1], [dates[0], [trail.END, dates[1][1]-1]],
                    [*dates, ["2027-01-04", dates[1][1]]]):
            with self.subTest(bad=bad), patch.dict(self.before, update={"deadlines": bad}), self.assertRaises(ValueError):
                self.build()
        for change in (dict(day="2027-01-04"), dict(checked=int(self.now.timestamp())+1),
                       dict(day=trail.END, step=2), dict(version=self.f.snap.version),
                       dict(ledgerThrough=trail.MIDDLE)):
            with self.subTest(change=change), patch.dict(self.before["closing"], change), self.assertRaises(ValueError):
                self.build()

    def test_frozen_base_archive_conflicts_only_remove_the_affected_chain(self):
        f = self.f
        archive = f.screen / "closing_quotes" / (trail.BASE + ".json")
        original = dict(f.quote, price=12, asof=trail.BASE, time=trail.BASE + " 16:01:02")
        for changes in (dict(price=99), dict(volume=601), dict(volume=0), dict(volume="500"),
                        dict(asof=trail.END), dict(securityId="different")):
            with self.subTest(changes=changes):
                save_json(archive, {"ABR$D": dict(original, **changes)})
                result = packet(self.build()[1])
                for part in [*result["trail"], result]:
                    self.assertEqual(set(part["rows"]), {trail.A, trail.I})
                self.assertEqual(set(result["moves"]), {trail.A})
        for records in ({}, {"ABR$D": original}, {"ABR$D": dict(original, volume=600)}):
            save_json(archive, records)
            self.assertEqual(self.build()[0]["stocks"], 2)

    def test_base_uses_the_published_volume_revision_and_preserves_untouched_peers(self):
        f = self.f
        anchor = f.screen / "closing_quotes" / (trail.BASE + ".json")
        seq = f.db.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (trail.BASE, trail.B)).fetchone()[0]
        original = dict(f.quote, price=12, asof=trail.BASE, time=trail.BASE + " 16:01:02")
        save_json(anchor, {"ABR$D": original})
        proof = json.dumps(dict(time=trail.BASE+" 16:02:00", ohlc=[11, 13, 10, 12]))
        with f.db:
            f.db.execute("INSERT INTO volume_proofs VALUES(1,?,?,?,?,12,500,720,720,?,?)",
                         (seq, trail.B, trail.BASE, f.book[trail.B].sid,
                          close_review.read(f.db, trail.BASE)["checked"], proof))
        f.snap = f.snap.refreshed()
        self.before["volumeRevision"] = 0
        self.assertEqual(set(packet(self.build()[1])["rows"]), {trail.A, trail.I})
        self.before["volumeRevision"] = 1
        self.assertEqual(self.build()[0]["stocks"], 2)
        save_json(anchor, {"ABR$D": dict(original, volume=720, time=trail.BASE+" 16:03:00")})
        self.assertEqual(self.build()[0]["stocks"], 2)
        self.before["update"]["volumeRevision"] = self.before.pop("volumeRevision")
        self.assertEqual(self.build()[0]["stocks"], 2)
        # The same chain may also carry a later, independently corrected
        # intermediate day, while an unrelated issuer's proof is ineligible.
        for rev, day, sid, raw, confirmed, price in (
                (2, trail.MIDDLE, f.book[trail.A].sid, 500, 730, 13),
                (3, trail.BASE, "retired", 300, 500, 12)):
            seq = f.db.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (day, trail.A)).fetchone()[0]
            receipt = json.dumps(dict(time=day+" 16:02:00", ohlc=[price-1, price+1, price-2, price]))
            with f.db:
                f.db.execute("INSERT INTO volume_proofs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (rev, seq, trail.A, day, sid, price, raw, confirmed, confirmed,
                              close_review.read(f.db, day)["checked"], receipt))
        f.snap = f.snap.refreshed()
        replay = packet(self.build()[1])
        self.assertEqual(set(replay["rows"]), {trail.A, trail.B, trail.I})
        self.assertEqual(replay["trail"][0]["rows"][trail.A][8], 730)
        # A later print agrees with the raw quantity but not with the published correction.
        save_json(anchor, {"ABR$D": dict(original, volume=501, time=trail.BASE+" 16:04:00")})
        self.assertEqual(set(packet(self.build()[1])["rows"]), {trail.A, trail.I})

    def test_base_parquet_trade_uses_its_own_date_and_volume(self):
        f = trail.PreviewTrailTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        first = "2026-12-24"
        f.days = [first, "2026-12-28", trail.BASE, trail.MIDDLE, trail.END]
        f.before = dict(asof=first, version=0)
        book = trail.ids.observe(f.path, first, trail.BOOK)
        for i, day in enumerate(f.days[1:], 11):
            f.stage(day, (trail.A, trail.B, trail.I), i)
        f.reload()
        archive = f.screen / "closing_quotes" / (first+".json")
        quote = dict(price=10, asof=first, time=first+" 13:01:02", volume=42,
                     source="tencent_us", securityId=book[trail.A].sid)
        save_json(archive, {"AAPL": quote})
        f.check(trail.A, trail.B, trail.I)
        save_json(archive, {"AAPL": dict(quote, volume=500)})
        f.check(trail.B, trail.I)

    def test_upload_rechecks_original_days_and_retains_previous_publication_if_changed(self):
        f = self.f
        self.enterContext(patch.object(once, "DATA", f.root))
        self.enterContext(patch.object(once.screener, "strategies"))
        self.enterContext(patch.object(once.blocks, "site_block", return_value=b"site"))
        self.enterContext(patch.object(once.requests.Session, "request", side_effect=AssertionError("network")))
        f.screen.mkdir(exist_ok=True)
        save_events(f.screen, end=trail.BASE)
        previous = {"revision": "previous", "info": self.before, "inventory": [],
                    "active": {"api": "a", "site": "old", "closing": "e"*64}}
        sender = Mock()
        sender.state.return_value = previous
        sender.publish.return_value = "transition"
        state = deepcopy(previous)
        progress = f.path.parent / "cloud-progress.json"
        save_json(progress, {"lastSuccess": {"day": trail.BASE}, "closing": self.before["closing"]})

        def stage(slot, body, stamp):
            if slot == "closing":
                save_json(f.archive, {"ABR$D": dict(f.quote, price=97)})
            return once.blocks.digest(body)

        def publish(pending):
            return once.publish_preview(sender, f.snap, self.status, pending, "d"*40, self.now)

        sender.block.side_effect = stage
        with self.assertRaises(ValueError):
            publish(self.pending)
        self.assertEqual(previous, state)
        self.assertEqual(read_json(progress)["closing"], self.before["closing"])
        sender.publish.assert_not_called()
        sender.block.side_effect = lambda slot, body, stamp: once.blocks.digest(body)
        # Older observations may be filtered from the live input when no
        # fresh batch was fetched. They can still veto only their own stock.
        save_json(f.screen / "closing_quotes" / (trail.END + ".json"),
                  {"ABR$D": dict(f.quote, asof=trail.MIDDLE)})
        with self.assertRaisesRegex(ValueError, "存档"):
            publish(once.screener.ActionsPending(trail.END, trail.BASE, {"AAPL": f.quote}))
        sender.publish.assert_not_called()
        result = publish(self.pending)
        self.assertEqual((result["closing"]["stocks"], result["closing"]["indices"]), (1, 1))
        self.assertEqual(read_json(progress)["lastSuccess"], {"day": trail.BASE})
        _, info, active = sender.publish.call_args.args
        self.assertEqual({k for k in active if active[k] != previous["active"][k]}, {"site", "closing"})
        sender.state.return_value = dict(info=info, active=active, revision=result["revision"],
                                         inventory=[dict(slot=k, digest=v) for k, v in active.items()])
        self.assertEqual(publish(None)["blocks"], 0)
        self.assertEqual(json.loads(progress.read_bytes())["lastSuccess"]["day"], trail.BASE)
