"""Keep the first bound print intact while a separate receipt resolves its quantity."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import point_in_time
import screen_data
import screen_inputs
import test_close_review as stages
from test_close_sequence import quote
from test_updates import NEXT
import verify_screen
import volume_review


class FirstPrint(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "closing_quotes" / (NEXT + ".json")
        self.names = {"AAPL": dict(id="s:AAPL", securityId="apple", name="Apple Inc.",
                                   category="equity_candidate", exchange_code="Q")}

    def receive(self, *batches, recheck=None):
        feed = None
        if recheck:
            feed = Mock()
            feed.get.return_value = recheck, {}
        result = screen_data.sync_closing_quotes(self.root, NEXT, self.names, feed, str, batches,
                                                 recheck={"AAPL"} if feed else ())
        self.assertEqual(result, screen_data.read_json(self.path))
        return result["AAPL"]

    def test_same_second_batch_and_targeted_retry_do_not_rewrite_the_original(self):
        first = self.receive(quote(partial=True, volume=10))
        with patch.object(screen_data, "save_json") as save:
            for raw in (quote(volume=15), quote(volume=10, price=11.01), quote(partial=True, volume=0),
                        quote(at="16:00:01", volume=20)):
                self.assertEqual(self.receive(raw), first)
                self.assertEqual(self.receive(recheck=raw), first)
            save.assert_not_called()

    def test_true_later_print_and_correction_of_zero_remain_usable(self):
        self.assertEqual(self.receive(quote(partial=True, volume=0))["volume"], 0)
        self.assertEqual(self.receive(quote(volume=10))["volume"], 10)
        self.assertEqual(self.receive(recheck=quote(at="16:00:03", volume=15))["volume"], 15)

    def test_retired_or_invalid_print_does_not_block_a_bound_trade(self):
        first = self.receive(quote(volume=10))
        for changes in (dict(securityId="retired"), dict(volume=True), dict(source="unverified")):
            screen_data.save_json(self.path, {"AAPL": dict(first, **changes)})
            record = self.receive(quote(volume=15))
            self.assertEqual((record["securityId"], record["volume"]), ("apple", 15))


class ProjectedScreen(unittest.TestCase):
    def test_no_market_file_or_version_does_not_require_a_projection(self):
        original = {"AAPL": {"volume": 10}}
        with TemporaryDirectory() as temp:
            for snap in (SimpleNamespace(), SimpleNamespace(dbfile=Path(temp) / "absent", version=1)):
                self.assertIs(volume_review.confirmed_quotes(snap, NEXT, original), original)

    def test_signature_ignores_empty_receipts_and_binds_the_dated_proof(self):
        f = stages.StagedScreen()
        self.addCleanup(f.doCleanups)
        f.setUp()
        with patch("late_print.signature", return_value=[]) as signature:
            initial = screen_inputs._evidence_signature(f.snap, f.root, f.day)
            self.assertEqual(initial, point_in_time.checksum([[], [], ({}, []), []]))
            signature.assert_called_once()
            self.assertEqual(signature.call_args.args[1:], (f.snap, f.day))
            prior = screen_inputs.fingerprint(f.snap, f.root, f.case.src)
            signature.return_value = [[1, "s:ZZXC", "first"]]
            current = screen_inputs.fingerprint(f.snap, f.root, f.case.src)
            self.assertNotEqual(prior, current)
            signature.return_value = [[1, "s:ZZXC", "changed"]]
            self.assertNotEqual(current, screen_inputs.fingerprint(f.snap, f.root, f.case.src))

    def test_current_and_prior_quotes_reach_both_engines_without_a_volume_revision(self):
        f = stages.StagedScreen()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.stage(4, market="ready")
        manifest = f.root / "sources/events.json"
        screen_data.save_json(manifest, dict(screen_data.read_json(manifest), finalCheck=f.day))
        screen_data.save_json(f.root / "strategy.json", dict(history=2, requireAll=True))
        f.case.strategy.write_text("昨日:=REF(VOL,1); 今日:=VOL; 昨日=4000 AND 今日=4000;", encoding="utf-8")
        prior = f.case.days[-2]
        self.assertFalse(getattr(f.snap, "volume_revision", 0))
        paths = {}
        for day, price in ((prior, 183.4), (f.day, 183.7)):
            paths[day] = f.root / "closing_quotes" / (day + ".json")
            data = screen_data.read_json(paths[day], {})
            data["ZZXC"] = dict(asof=day, price=price, volume=10, time=day + " 16:00:02",
                                source="tencent_us", securityId=f.snap.items["s:ZZXC"]["securityId"])
            screen_data.save_json(paths[day], data)

        def project(db, snapshot, day, quotes):
            self.assertIs(snapshot, f.snap)
            self.assertEqual(quotes["ZZXC"]["volume"], 10)
            return dict(quotes, ZZXC=dict(quotes["ZZXC"], volume=4000))

        with patch("late_print.project", side_effect=project) as project_call:
            report = f.case.run_case()
            self.assertFalse(report["preliminary"])
            row = next(r for r in report["rows"] if r["symbol"] == "ZZXC")
            self.assertEqual((row["status"], row["values"]), ("pass", [4000., 4000., 1.]))
            project_call.reset_mock()
            verify_screen.verify(f.snap, root=f.root, source=f.case.src)
            self.assertEqual({c.args[2] for c in project_call.call_args_list}, {prior, f.day})
        for path in paths.values():
            self.assertEqual(screen_data.read_json(path)["ZZXC"]["volume"], 10)
