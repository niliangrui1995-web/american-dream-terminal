"""Repack only the already published closing session while the ledger is delayed."""
from copy import deepcopy
import gzip
import hashlib
import json
import unittest
from unittest.mock import Mock, patch

import cloud_once as once
import close_preview
import close_review
import daily_store as store
from screen_data import read_json, save_json
from test_market_cap import feed, quote
from test_screen_data import save_events
from test_updates import utc
import test_when_issued_history as wi


def packet(blob):
    return json.loads(gzip.decompress(once.blocks.extract(blob, "bars")))


class PreviewRebuild(unittest.TestCase):
    def setUp(self):
        f = self.f = wi.WhenIssuedHistory()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.enterContext(patch.object(once, "DATA", f.root))
        self.enterContext(patch.dict(once.os.environ, DREAM_SOURCE_SHA="e" * 40))
        self.enterContext(patch.object(once.screener, "strategies"))
        self.enterContext(patch.object(once.blocks, "site_block", return_value=b"new site"))
        self.enterContext(patch.object(once.requests.Session, "request", side_effect=AssertionError("network")))
        self.enterContext(patch.object(once.DailyUpdater, "run", side_effect=AssertionError("update")))
        self.enterContext(patch.object(once, "screen_once", side_effect=AssertionError("screen")))
        self.enterContext(patch.object(once.market_cap, "revalidate_stored", side_effect=AssertionError("caps")))
        save_events(f.home, end=wi.FIRST)
        stock = "s:AAPL"
        for day, price in ((wi.FIRST, 12), (wi.DAY, 14)):
            bar = store.DailyBar(stock, day, price, price + 1, price - 1, price, 2000, "tencent_close")
            self.assertEqual(store.append(f.db, day, [bar], {stock}), 1)
            if day == wi.FIRST:
                version = f.old.refreshed().version
        proofs = {key: dict(securityId=f.first[key].sid, symbol=wi.cta_review.WI[key][2],
                            line=12 * n, nyseSHA256=str(n) * 64)
                  for n, key in enumerate(wi.EXPECTED, 1)}
        anchor = dict(day=wi.FIRST, sha256="a" * 64, whenIssued=proofs, previous={}, retry=False)
        close_review.save(f.db, wi.FIRST, dict(step=4, cta=anchor))
        f.check(3, 2)
        self.now = utc("2026-12-31T10:00")
        f.job.review_day(f.db, wi.DAY, 3, close_review.read(f.db, wi.DAY),
                         int(f.plan(3).now.timestamp()), False, None, f.client)
        self.snap = f.old.refreshed()
        self.enterContext(patch.object(once, "Snapshot", return_value=self.snap))
        self.status = once.closed_status(self.snap, self.now)
        self.quotes = dict(AAPL=dict(asof=wi.DAY, price=14, volume=2000, time=wi.DAY + " 16:00:01",
                                     source="tencent_us", securityId=f.first[stock].sid))
        self.archive = f.home / "closing_quotes" / (wi.DAY + ".json")
        save_json(self.archive, self.quotes)
        self.enterContext(patch.object(once.market_cap, "_now", return_value=self.now))
        raw = feed(dict(quote("AAPL", "Apple Inc.", "$14", "2000"),
                        netchange="2.00", pctchange="16.667%"), asof=wi.DAY)
        self.nasdaq = self.snap.dbfile.parent / "market_caps" / "source.json"
        save_json(self.nasdaq, dict(day=wi.DAY, captured="2026-12-31T03:00:00+00:00", verified=True,
                                    payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest()))
        self.pending = once.screener.ActionsPending(wi.DAY, wi.FIRST, self.quotes)
        self.base = dict(asof=wi.FIRST, layout=2, version=version, identity="frozen", count=3,
                         source="a" * 40, screen=dict(day=wi.FIRST, step=4, preliminary=True),
                         update=dict(deadlines=[[wi.DAY, self.status["stages"][0]["at"]]]))
        self.progress = f.root / "updates" / "cloud-progress.json"
        self.saved = dict(lastSuccess=dict(day=wi.FIRST, version=version), pendingPublish={"day": wi.DAY},
                          pendingReviews={wi.DAY: ["等待拆股和分红清单覆盖当日"]})
        save_json(self.progress, self.saved)
        self.sender = Mock()
        self.sender.block.side_effect = lambda slot, blob, mark: once.blocks.digest(blob)
        self.sender.publish.return_value = "repacked"
        self.seed()

    def seed(self, *, include_temporary=True, edit=None):
        summary, blob, _ = close_preview.build(self.snap, self.status, self.pending, self.base, self.now)
        old = packet(blob)
        old.pop("moves", None)
        old.pop("coverage", None)
        old.pop("sessionNotes", None)  # The legacy layout had no dated explanations.
        if not include_temporary:
            for key in wi.EXPECTED:
                old["rows"].pop(key)
        if edit:
            edit(old["rows"])
        framed = once.blocks.frame({"bars": once.blocks.pack(once.encode(old))})
        summary.update(stocks=len(old["rows"]), digest=once.blocks.digest(framed))
        self.state = dict(revision="preview", info=dict(self.base, source="b" * 40, closing=summary),
                          active=dict(api="api", site="old", closing=summary["digest"], h0="h", d0="d"), inventory=[])
        self.sender.state.return_value = self.state
        return old

    def publish(self):
        return once.publish_once(self.sender, offline=True, deploy_site=True, now=self.now)

    def test_preserves_rows_and_schedule_including_pre_cta_preview(self):
        original = self.archive.read_bytes()
        for has_wi in (True, False):
            with self.subTest(has_wi=has_wi):
                old = self.seed(include_temporary=has_wi)
                before = deepcopy(self.state)
                self.sender.reset_mock()
                result = self.publish()
                self.assertEqual(self.state, before)
                _, info, active = self.sender.publish.call_args.args
                self.assertEqual(info, dict(self.base, source="e" * 40, closing=result["closing"]))
                expected = dict(self.state["info"]["closing"], stocks=3, digest=active["closing"])
                self.assertEqual(info["closing"], expected)
                self.assertEqual(info["closing"]["step"], 3)
                self.assertEqual(info["closing"]["baseSource"], self.base["source"])
                self.assertEqual(active, dict(before["active"], site=active["site"], closing=active["closing"]))
                sent = {slot: blob for slot, blob, _ in (c.args for c in self.sender.block.call_args_list)}
                self.assertEqual(set(sent), {"site", "closing"})
                new = packet(sent["closing"])
                self.assertEqual({k: new["rows"][k] for k in old["rows"]}, old["rows"])
                self.assertEqual(set(new["rows"]), set(wi.EXPECTED) | {"s:AAPL"})
                self.assertLessEqual(new.keys() - old.keys(), {"moves", "coverage", "sourceMoves", "sessionNotes"})
                self.assertFalse(new["rows"].keys() & new.get("sessionNotes", {}).keys())
                self.assertEqual(set(new["sourceMoves"]), set(wi.EXPECTED))
                for k in wi.EXPECTED:
                    row = new["rows"][k]
                    self.assertEqual(new["sourceMoves"][k], [row[0], wi.FIRST, row[3], wi.DAY, row[7]])
                self.assertEqual(new["moves"], {"s:AAPL": [self.f.first["s:AAPL"].sid, 12, 12, 14, 2, 16.667, 1]})
                self.assertEqual(self.archive.read_bytes(), original)
                self.assertEqual(read_json(self.progress), dict(self.saved, closing=dict(expected, revision="repacked")))
                self.sender.state.return_value = dict(info=info, active=active, revision="repacked",
                    inventory=[dict(slot=k, digest=v) for k, v in active.items()])
                self.assertEqual(self.publish()["blocks"], 0)
                self.sender.publish.assert_called_once()

    def test_old_moves_replay_only_adds_exact_comparisons_and_relabels_diagnostics(self):
        # Old negatives did not distinguish routing and rejection from an
        # observed conflict. Recreate that exact old digest, including moves.
        current = dict(self.status, pendingReviews={}, gapReasons={"rejected": ["s:REJECT"]},
                       missingSymbols=["s:REJECT"])
        with store.connect(self.snap.dbfile, write=True) as db:
            db.execute("INSERT INTO checked VALUES(?,?,'daily','close_conflict',0)", (wi.DAY, "s:REJECT"))
            db.commit()
        older = dict(current, gapReasons={"conflict": ["s:REJECT"]})
        summary, old, _ = close_preview.build(self.snap, older, self.pending, self.base, self.now)
        self.state["info"]["closing"] = summary
        self.state["active"]["closing"] = summary["digest"]
        result = once.publish_preview(self.sender, self.snap, current, None, "e" * 40, self.now)
        self.assertNotEqual(summary["digest"], result["closing"]["digest"])
        body = next(call.args[1] for call in self.sender.block.call_args_list if call.args[0] == "closing")
        updated = packet(body)
        self.assertEqual(updated["moves"], packet(old)["moves"])
        self.assertEqual(updated["rows"], packet(old)["rows"])
        self.assertEqual(updated["coverage"]["gapReasons"], current["gapReasons"])
        # A missing or altered prior move cannot masquerade as a diagnostics update.
        changed = packet(old)
        changed["moves"]["s:AAPL"][4] += .01
        digest = once.blocks.digest(once.blocks.frame({"bars": once.blocks.pack(once.encode(changed))}))
        self.state["active"]["closing"] = digest
        self.state["info"]["closing"]["digest"] = digest
        with self.assertRaises(ValueError):
            once.publish_preview(self.sender, self.snap, current, None, "e" * 40, self.now)
        self.sender.publish.assert_called_once()

    def test_no_creation_or_new_stage_or_unexplained_change(self):
        for change in ({"step": 2}, {"checked": 1}, {"version": self.snap.version - 1},
                       {"stages": []}, {"baseDay": "2026-12-28"}, {"stocks": 7}):
            self.seed()
            self.state["info"]["closing"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.publish()
        self.seed()
        self.state["active"]["closing"] = "0" * 64
        with self.assertRaises(ValueError):
            self.publish()
        self.state["info"].pop("closing")
        self.state["active"].pop("closing")
        with self.assertRaises(ValueError):
            self.publish()
        for edit in (lambda r: r["s:AAPL"].__setitem__(8, 1999), lambda r: r.pop("s:AAPL"),
                     lambda r: r.pop(wi.KBR)):
            self.seed(edit=edit)
            with self.assertRaises(ValueError):
                self.publish()
        self.sender.block.assert_not_called()
        self.sender.publish.assert_not_called()

    def test_prior_refresh_could_append_positive_group_after_other_diagnostics(self):
        prior = dict(self.status, gapReasons={"rejected": ["s:ZBAD"], "positive": ["s:AAPL"]},
                     missingSymbols=["s:AAPL", "s:ZBAD"])
        with store.connect(self.snap.dbfile, write=True) as db:
            db.execute("INSERT INTO checked VALUES(?,?,'daily','close_conflict',0)", (wi.DAY, "s:ZBAD"))
            db.commit()
        after, blob, _ = close_preview.build(self.snap, prior, self.pending, self.base, self.now)
        online = dict(prior, gapReasons={"conflict": ["s:ZBAD"], "positive": ["s:AAPL"]})
        previous = close_preview.build(self.snap, online, self.pending, self.base, self.now)[0]
        self.assertTrue(once._same_original_moves(self.snap, self.f.home, after, previous, blob, prior))
        unknown = dict(previous, digest="0" * 64)
        self.assertFalse(once._same_original_moves(self.snap, self.f.home, after, unknown, blob, prior))

    def test_quote_changed_during_upload_aborts_and_does_not_mark_success(self):
        def stage(slot, blob, mark):
            if slot == "closing":
                save_json(self.archive, dict(AAPL=dict(self.quotes["AAPL"], volume=0)))
            return once.blocks.digest(blob)
        self.sender.block.side_effect = stage
        with self.assertRaisesRegex(ValueError, "变化"):
            self.publish()
        self.sender.publish.assert_not_called()
        self.assertEqual(read_json(self.progress)["lastSuccess"], self.saved["lastSuccess"])

    def test_only_independent_price_fields_can_be_added_to_a_published_comparison(self):
        def framed(data):
            return once.blocks.frame({"bars": once.blocks.pack(once.encode(data))})

        summary, old, _ = close_preview.build(self.snap, self.status, self.pending, self.base, self.now,
                                                book=once.Actions(self.f.home))
        prior = packet(old)
        prior.pop("sessionNotes", None)  # Exercise the layout preceding per-session notes.
        self.assertIn("sourceMoves", prior)
        prior["pendingAdjustments"] = {"s:AAPL": [self.f.first["s:AAPL"].sid, [[wi.DAY, "cash"]]]}
        prices = {"s:ONLY": ["issue", wi.DAY, 5.04, "tencent_close"]}
        for chain in (False, True):
            if chain:
                prior["trail"] = [dict(day=wi.FIRST, rows=deepcopy(prior["rows"]))]
                summary["trail"] = [wi.FIRST]
            active = dict(summary, digest=once.blocks.digest(framed(prior)))

            def matches(new, current=active):
                blob = framed(new)
                actual = dict(summary, digest=once.blocks.digest(blob))
                return once._same_original_moves(self.snap, self.f.home, actual, current, blob, self.status)

            moves = {"s:MINI": ["m", .235, .2345, .2465, .012, 5.117, 1, wi.FIRST, "tencent_close"]}
            new = dict(prior, isolatedCloses=prices, priceMoves=moves)
            self.assertTrue(matches(new))
            previous = dict(active, digest=once.blocks.digest(framed(new)))
            explained = dict(new, sessionNotes={"s:WAIT": ["another-issue", "missing"]})
            self.assertTrue(matches(explained, previous))
            for field in ("isolatedCloses", "priceMoves", "rows", "coverage"):
                with self.subTest(chain=chain, field=field):
                    self.assertFalse(matches(dict(explained, **{field: {}}), previous))
            self.assertFalse(matches(explained, dict(previous, checked=active["checked"] - 1)))
            revised = dict(explained, sessionNotes={"s:WAIT": ["another-issue", "halted"]})
            self.assertFalse(matches(revised, dict(previous, digest=once.blocks.digest(framed(explained)))))
            self.assertTrue(matches(dict(prior, isolatedCloses=prices)))
            self.assertTrue(matches(dict(prior, priceMoves=moves)))
            for field in ("pendingAdjustments", "sourceMoves", "moves", "rows", "coverage"):
                with self.subTest(chain=chain, field=field):
                    self.assertFalse(matches(dict(new, **{field: {}})))
            wrong = dict(prior, isolatedCloses={"s:ONLY": ["issue", wi.DAY, 5.05, "tencent_close"]})
            self.assertFalse(matches(new, dict(active, digest=once.blocks.digest(framed(wrong)))))
            self.assertFalse(matches(new, dict(active, checked=active["checked"] - 1)))
            if chain:
                self.assertFalse(matches(dict(new, trail=[])))

    def test_optional_comparison_cannot_modify_the_source_row(self):
        def alter(snapshot, day, base, rows, review, **kwargs):
            rows["s:AAPL"][8] += 1
            return {}
        with patch.object(close_preview.preview_nasdaq, "moves", side_effect=alter):
            with self.assertRaises(ValueError):
                self.publish()
        self.sender.block.assert_not_called()

    def test_isolated_comparison_upgrade_preserves_each_published_close_and_every_old_move(self):
        anchor, day = "2026-11-30", "2026-12-01"

        def stage(packet):
            payload = once.blocks.frame({"bars": once.blocks.pack(once.encode(packet))})
            summary = dict(day=day, trail=[anchor], stocks=len(packet["rows"]), checked=123,
                           digest=once.blocks.digest(payload))
            return summary, payload, {}

        data = dict(day=day, rows={"s:A": ["sid-A", 13.2]},
                    trail=[dict(day=anchor, rows={"s:A": ["sid-A", 12.0]})],
                    sourceMoves={"s:A": ["sid-A", anchor, 12.0, day, 13.2]},
                    listingChanges={"s:A": ["sid-A", day, "A", "NYSE", "A", "Nasdaq"]},
                    isolatedCloses={"s:B": ["sid-B", day, 6.25, "tencent_close"]})
        old = stage(data)
        pair = ["sid-B", anchor, 6.50, "marketparquet", day, 6.25, "tencent_close"]
        amended = dict(data, isolatedMoves={"s:B": pair})
        current = stage(amended)

        def matches(packet, active):
            summary, payload, _ = stage(packet)
            return once._same_original_moves(self.f.old, self.f.home, summary, active, payload, {})

        self.assertTrue(matches(amended, old[0]))
        self.assertFalse(matches(data, current[0]))
        self.assertFalse(matches(amended, dict(old[0], checked=124)))
        for field in ("sourceMoves", "rows", "trail", "isolatedCloses", "listingChanges"):
            with self.subTest(field=field):
                changed = deepcopy(amended)
                if field == "trail":
                    changed[field][0]["rows"]["s:A"][-1] = 12
                else:
                    changed[field][next(iter(changed[field]))][-1] = "changed"
                self.assertFalse(matches(changed, old[0]))
        revised = deepcopy(amended)
        revised["isolatedMoves"]["s:B"][2] = 6.51
        self.assertFalse(matches(revised, current[0]))
        self.assertFalse(once._only_display_additions(*stage(revised)[:2], current[0], current))

        strict = deepcopy(data)
        strict["isolatedCloses"]["s:C"] = ["sid-C", day, 4.0, "tencent"]
        original = stage(strict)
        restored = deepcopy(amended)
        restored["trail"][0]["rows"]["s:C"] = ["sid-C", anchor, 3, 2.0, 3, 3, 3, 3, 20, "tencent"]
        restored["rows"]["s:C"] = ["sid-C", anchor, 4, 3, 4.0, 4.0, 4.0, 4.0, 25, "tencent"]
        self.assertTrue(once._only_restored_chains(*stage(restored)[:2], original[0], original))
        for index, value in ((0, "different"), (1, "2026-11-27"), (4, anchor), (5, 6.26), (6, "tencent")):
            with self.subTest(index=index):
                wrong = deepcopy(restored)
                wrong["isolatedMoves"]["s:B"][index] = value
                self.assertFalse(once._only_restored_chains(*stage(wrong)[:2], original[0], original))

    def test_additions_reproduce_every_existing_field_and_both_digests(self):
        def stage(packet):
            data = once.blocks.frame({"bars": once.blocks.pack(once.encode(packet))})
            return dict(day=wi.DAY, stocks=3, checked=123, digest=once.blocks.digest(data)), data, {}

        data = dict(rows={"s:A": [11, 12]}, coverage={"missingSymbols": ["s:D"]},
                    sessionNotes={"s:D": ["sid-D", "missing"]},
                    priceMoves={"s:A": [1]}, isolatedCloses={"s:B": [5.04]},
                    pendingAdjustments={"s:B": ["id", [[wi.DAY, "cash"]]]})
        old = stage(data)
        amended = deepcopy(data)
        for key in ("priceMoves", "isolatedCloses", "pendingAdjustments", "sessionNotes"):
            amended[key]["s:NEW"+key] = [123]
        current = stage(amended)
        self.assertTrue(once._only_display_additions(*current[:2], old[0], old))
        self.assertFalse(once._only_display_additions(*old[:2], current[0], current))
        for field in data:
            wrong = deepcopy(amended)
            wrong[field][next(iter(data[field]))] = ["replaced"]
            with self.subTest(field=field):
                self.assertFalse(once._only_display_additions(*stage(wrong)[:2], old[0], old))
        for change in (dict(checked=124), dict(stocks=5), dict(digest=old[0]["digest"])):
            self.assertFalse(once._only_display_additions(dict(current[0], **change), current[1], old[0], old))
        self.assertFalse(once._only_display_additions(*current[:2], old[0], (old[0], current[1], {})))
        self.assertFalse(once._only_display_additions(*current[:2], old[0], stage(dict(data, rows={}))))
        extra = stage(dict(amended, sourceMoves={"s:OTHER": [1]}))
        self.assertFalse(once._only_display_additions(*extra[:2], old[0], old))

    def test_independent_evidence_lost_during_upload_aborts(self):
        def stage(slot, blob, mark):
            if slot == "closing":
                save_json(self.nasdaq, {})
            return once.blocks.digest(blob)
        self.sender.block.side_effect = stage
        with self.assertRaisesRegex(ValueError, "变化"):
            self.publish()
        self.sender.publish.assert_not_called()

    def test_current_pair_still_uses_normal_offline_workflow(self):
        save_events(self.f.home, end=wi.DAY)
        with patch.object(once, "update_once", side_effect=RuntimeError("regular")) as update:
            with self.assertRaisesRegex(RuntimeError, "regular"):
                self.publish()
            update.assert_called_once_with(self.snap, self.now, offline=True, cap_source=None)
        self.sender.state.assert_not_called()

    def test_crossing_deadline_does_not_substitute_a_future_checkpoint(self):
        self.now = utc("2026-12-31T13:31")
        old = self.state["info"]["closing"]
        rebuilt = self.publish()["closing"]
        for field in ("step", "checked", "stages"):
            self.assertEqual(rebuilt[field], old[field])
        self.now = utc("2026-12-31T21:30")
        with self.assertRaises(ValueError):
            self.publish()
        self.sender.publish.assert_called_once()

    def test_online_final_checkpoint_can_advance_after_repacking(self):
        self.publish()
        _, info, active = self.sender.publish.call_args.args
        self.sender.state.return_value = dict(info=info, active=active, revision="repacked",
            inventory=[dict(slot=k, digest=v) for k, v in active.items()])
        now = utc("2026-12-31T13:31")
        review = close_review.read(self.f.db, wi.DAY)
        self.f.job.review_day(self.f.db, wi.DAY, 4, review, int(now.timestamp()), False, None, self.f.client)
        status = once.closed_status(self.snap, now)
        status["pendingReviews"] = self.saved["pendingReviews"]
        self.sender.publish.return_value = "final-preview"
        with patch.object(once, "update_once", return_value=(self.snap, status, self.pending)) as update:
            result = once.publish_once(self.sender, deploy_site=True, now=now)
            update.assert_called_once_with(self.snap, now, offline=False, cap_source=self.sender.nasdaq_close)
        self.assertEqual((result["closing"]["step"], result["revision"]), (4, "final-preview"))
        self.assertEqual(result["closing"]["checked"], int(now.timestamp()))
        self.assertEqual(read_json(self.progress)["lastSuccess"], self.saved["lastSuccess"])
