"""Damaged optional prints must stay isolated through replay, screening and audit."""
import unittest
from unittest.mock import Mock, patch

import cloud_once as once
import daily_sources
import quote_identity
import screen_data
import session_evidence
import test_close_review as staged
import test_preview_pairs as pairs
from test_preview_pairs import DAY, KEY, PEER
from test_screen_data import feed_line
import verify_screen


class ClosingRecords(unittest.TestCase):
    def setUp(self):
        self.case = case = pairs.IndependentPairs()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.root, self.snap = case.f.screen, case.f.snap
        self.path = self.root / "closing_quotes" / (DAY + ".json")
        self.names = screen_data.stocks(self.snap, self.root)
        self.record = dict(asof=DAY, price=12., volume=500, time=DAY+" 16:01:02", source="tencent_us")

    def line(self, key, **changes):
        symbol, name = key[2:], self.snap.items[key]["name"]
        fields = {"0": 'v_us'+symbol+'="200', "1": name, "2": symbol+".OQ", "3": 12,
                  "6": 500, "30": self.record["time"], "36": 500, "46": name}
        return feed_line(**dict(fields, **changes))

    def sync(self, *batches, feed=None, **options):
        return screen_data.sync_closing_quotes(self.root, DAY, self.names, feed, str, batches,
                                               snapshot=self.snap, **options)

    def test_unusable_rows_are_retained_but_never_migrated_or_counted_as_trades(self):
        good = dict(self.record, securityId=self.snap.issues[PEER].sid)
        for bad in (None, [], ["price"], 0, 17, 1.5, False, "", "unknown", {}, {"asof": DAY},
                    dict(self.record, price="12"), dict(self.record, volume=False),
                    dict(self.record, time=[]), dict(self.record, price=10**120),
                    dict(self.record, source={"unknown": True})):
            with self.subTest(bad=bad):
                screen_data.save_json(self.path, {KEY[2:]: bad})
                original = self.path.read_bytes()
                self.assertEqual(quote_identity.migrate(self.snap, self.root, DAY), 0)
                self.assertEqual(self.sync(), {})
                self.assertEqual(self.path.read_bytes(), original)
                held = {}
                self.assertEqual(self.sync(self.line(PEER), withheld=held), {PEER[2:]: good})
                self.assertEqual(held, {KEY[2:]: bad})
                self.assertEqual(screen_data.read_json(self.path), {**held, PEER[2:]: good})
                self.assertEqual(session_evidence.dated_prints(self.root, DAY, self.snap.issues, [KEY, PEER]),
                                 {PEER: good})

    def test_a_nonfinite_print_cannot_break_a_strict_json_update_of_a_peer(self):
        import json
        self.path.parent.mkdir(exist_ok=True, parents=True)
        key = KEY[2:]
        for token in ("NaN", "-Infinity", "Infinity", "1e999"):
            with self.subTest(token=token):
                bad = json.dumps({key: dict(self.record, price="TOKEN", note="\ud800")})
                original = bad.replace('"TOKEN"', token).encode()
                self.path.write_bytes(original)
                self.assertEqual(self.sync(), {})
                self.assertEqual(self.path.read_bytes(), original)
                self.assertEqual(set(self.sync(self.line(PEER))), {PEER[2:]})
                repaired = json.loads(self.path.read_bytes(), parse_constant=self.fail)
                self.assertEqual(repaired[key]["price"], token)
                self.assertEqual(repaired[key]["note"], "\ud800")
                self.assertEqual(set(self.sync(self.line(KEY))), {key, PEER[2:]})
                self.assertEqual(screen_data.read_json(self.path)[key]["price"], 12.)

    def test_bad_neighbors_do_not_block_legacy_binding_or_an_authenticated_retry(self):
        self.case.batch(DAY, 12.)
        screen_data.save_json(self.path, {KEY[2:]: self.record, PEER[2:]: None})
        self.assertEqual(quote_identity.migrate(self.snap, self.root, DAY), 1)
        bound = dict(self.record, securityId=self.case.sid)
        self.assertEqual(screen_data.read_json(self.path), {KEY[2:]: bound, PEER[2:]: None})
        feed = Mock()
        feed.get.return_value = self.line(PEER, **{"2": PEER[2:]+".N"}), {}
        self.assertEqual(self.sync(feed=feed, recheck={PEER[2:]}), {KEY[2:]: bound})
        self.assertIsNone(screen_data.read_json(self.path)[PEER[2:]])
        feed.get.return_value = self.line(PEER), {}
        held = {}
        refreshed = self.sync(feed=feed, recheck={PEER[2:]}, withheld=held)
        self.assertEqual(held, {})
        expected = dict(self.record, securityId=self.snap.issues[PEER].sid)
        self.assertEqual(refreshed, {KEY[2:]: bound, PEER[2:]: expected})
        self.assertEqual(screen_data.read_json(self.path), refreshed)
        self.assertEqual(feed.get.call_count, 2)

    def test_structural_damage_and_io_failure_do_not_become_an_empty_archive(self):
        self.assertEqual(self.sync(), {})
        screen_data.save_json(self.path, {})
        self.assertEqual(self.sync(), {})
        feed = Mock()
        for raw in (b"null", b'["old"]', b'17', b'"old"', b"false", b"", b"{"):
            self.path.write_bytes(raw)
            with self.subTest(raw=raw):
                for check in (lambda: quote_identity.migrate(self.snap, self.root, DAY),
                              lambda: self.sync(self.line(KEY), feed=feed, recheck={KEY[2:]}),
                              lambda: once._preview_quotes(self.root, self.snap, DAY)):
                    with self.assertRaises(ValueError):
                        check()
                    self.assertEqual(self.path.read_bytes(), raw)
        feed.get.assert_not_called()
        with patch.object(type(self.path), "read_bytes", side_effect=PermissionError("read only")):
            with self.assertRaises(PermissionError):
                self.sync(self.line(KEY))
        self.assertEqual(self.path.read_bytes(), b"{")

    def test_online_pending_preview_keeps_the_same_individual_veto_as_replay(self):
        case = self.case
        case.batch(DAY, 12., netchange="1", pctchange="9.091%")
        self.enterContext(patch.object(once.screener, "_event_update", return_value=case.book.info))
        self.enterContext(patch.object(daily_sources.Feeds, "get", side_effect=daily_sources.Unavailable("offline")))
        self.enterContext(patch.object(once.market_cap, "_download", side_effect=AssertionError("network")))
        self.enterContext(patch.object(once, "DATA", case.f.root))
        self.enterContext(patch.object(once.screener, "strategies"))
        self.enterContext(patch.object(once.blocks, "site_block", return_value=b"site"))
        sender = Mock()
        sender.state.return_value = dict(info=dict(case.before, count=len(self.snap.items)), revision="old",
                                         active=dict(api="api", site="site"), inventory=[])
        sender.block.side_effect = lambda slot, data, stamp: once.blocks.digest(data)
        sender.publish.return_value = "new"
        for bad in (None, [1], {}, dict(self.record, price="unknown"),
                    dict(self.record, securityId=[1], price=2.), dict(self.record, securityId=True, price=2.),
                    dict(self.record, securityId=" "), dict(self.record, securityId=None)):
            with self.subTest(bad=bad):
                screen_data.save_json(self.path, {KEY[2:]: bad})
                with self.assertRaises(once.screener.ActionsPending) as caught:
                    once.screener.execute(self.snap, root=self.root, source=self.snap.files["s"][0],
                                          progress=str, batches=[self.line(PEER)])
                pending = caught.exception
                self.assertEqual(pending.quotes, once._preview_quotes(self.root, self.snap, DAY))
                sender.reset_mock()
                once.publish_preview(sender, self.snap, case.status, pending, "e"*40, case.now)
                blob = next(data for (slot, data, _), _kw in sender.block.call_args_list if slot == "closing")
                body = pairs.packet(blob)
                self.assertEqual(set(body["isolatedMoves"]), {PEER})
                self.assertEqual(set(body["isolatedCloses"]), {PEER})
                self.assertIn(pairs.trail.A, body["sourceMoves"])
                self.assertEqual(screen_data.read_json(self.path)[KEY[2:]], bad)
                sender.publish.assert_called_once()


class ScreenChecks(unittest.TestCase):
    def test_prior_and_current_archives_are_isolated_in_screen_and_verifier(self):
        f = staged.StagedScreen()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.stage(4, market="ready")
        manifest = f.root / "sources/events.json"
        screen_data.save_json(manifest, dict(screen_data.read_json(manifest), finalCheck=f.day))
        day, prior = f.day, f.case.days[-2]
        current = f.root / "closing_quotes" / (day + ".json")
        previous = current.with_name(prior + ".json")
        quotes = f.case.quotes
        screen_data.save_json(previous, {"ZZXA": [1], "ZZXB": None,
                                         "ZZXC": dict(quotes["ZZXC"], asof=prior, price=[1, 2])})
        screen_data.save_json(current, {"ZZXA": "unknown", "ZZXB": None,
                                        "ZZXC": dict(quotes["ZZXC"], time=[], source="tencent_us"),
                                        "ZZXD": dict(quotes["ZZXD"], price=1)})
        original = [p.read_bytes() for p in (previous, current)]
        result = f.case.run_case()
        self.assertFalse(result["preliminary"])
        rows = {r["symbol"]: r for r in result["rows"]}
        self.assertIn("两源收盘价不符", rows["ZZXD"]["issues"])
        self.assertNotIn("两源收盘价不符", rows["ZZXC"]["issues"])
        self.assertEqual(verify_screen.verify(f.snap, root=f.root, source=f.case.src)["symbols"], 4)
        self.assertEqual([p.read_bytes() for p in (previous, current)], original)
