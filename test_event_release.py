"""Only a readable, fully checked pair may replace the previous event ledger."""
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import screen_data as data
from corporate_actions import Actions
from daily_sources import Unavailable
from test_screen_data import save_events

SPLIT, CASH = data.EVENT_FILES
OLD, DAY = "2026-12-29", "2026-12-30"
STAMP = DAY + "T21:00:00Z"


def pair(splits=(), cash=()):
    with TemporaryDirectory() as name:
        folder = save_events(Path(name), splits, cash, end=DAY)
        return {key: (folder / (key + ".parquet")).read_bytes() for key in data.EVENT_FILES}


class EventRelease(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = save_events(self.root, [("OLD", OLD, "2:1")], [("OK", OLD, .5)], end=OLD)
        self.path = self.folder / "events.json"
        old = data.read_json(self.path)
        data.save_json(self.path, dict(old, files=dict.fromkeys(data.EVENT_FILES, OLD + "T21:00:00Z")))
        self.live = {key: (self.folder / (key + ".parquet")).read_bytes() for key in data.EVENT_FILES}
        self.original = self.path.read_bytes()

    def sync(self, blobs, *, final=True):
        self.requests = []
        hashes = {"US/" + k + ".parquet": hashlib.sha256(v).hexdigest() for k, v in blobs.items()}
        manifest = json.dumps({"hashes": hashes, "files": dict.fromkeys(hashes, STAMP)}).encode()

        def receive(label, url, **kwargs):
            name = Path(url).stem
            self.requests.append(name)
            return (manifest if name == "spec" else blobs[name]), {}

        return data.sync_events(self.root, DAY, SimpleNamespace(get=receive), final=final)

    def assert_preserved(self):
        self.assertEqual(self.path.read_bytes(), self.original)
        for key, blob in self.live.items():
            self.assertEqual((self.folder / (key + ".parquet")).read_bytes(), blob)
        self.assertEqual(Actions(self.root).through, OLD)

    def test_matching_digests_cannot_promote_unreadable_or_unlocatable_data(self):
        good = pair([("NEW", DAY, "3:1")], [("OK", DAY, .4)])
        for bad in (b"PAR1brokenPAR1", good[SPLIT], pair(cash=[(None, DAY, .1)])[CASH],
                    pair(cash=[("OK", "2026-12-32", .1)])[CASH]):
            with self.subTest(length=len(bad)):
                with self.assertRaises(Unavailable):
                    self.sync({SPLIT: good[SPLIT], CASH: bad})
                self.assert_preserved()
        self.assertEqual(self.sync(good)["finalCheck"], DAY)
        self.assertEqual(self.requests, ["spec", CASH])  # Reuse the accepted first transfer.
        self.assertEqual(Actions(self.root).cash["OK"][DAY], .4)

    def test_validation_uses_the_candidate_and_the_unchanged_live_file(self):
        blobs = {**self.live, CASH: pair(cash=[("OK", DAY, .4)])[CASH]}
        with (patch.object(data, "validate_pair", side_effect=OSError("cannot open")) as check,
              self.assertRaises(Unavailable)):
            self.sync(blobs)
        paths, hashes = check.call_args.args
        self.assertEqual(paths[SPLIT].parent, self.folder)
        self.assertEqual(paths[CASH].parent, self.folder / "incoming")
        self.assertEqual(hashes, {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()})
        self.assert_preserved()
        self.sync(blobs)
        self.assertEqual(self.requests, ["spec"])

    def test_zero_row_us_history_cannot_replace_either_archive_or_advance_its_date(self):
        empty = pair()
        for keys in ((SPLIT,), (CASH,), (SPLIT, CASH)):
            with self.subTest(keys=keys):
                with self.assertRaises(Unavailable):
                    self.sync({**self.live, **{k: empty[k] for k in keys}})
                self.assert_preserved()
        # Neither file has an event today. A later check with intact history
        # may still advance through the session without any extra download.
        self.assertEqual(self.sync(self.live)["finalCheck"], DAY)
        self.assertEqual(self.requests, ["spec"])
        self.assertEqual(Actions(self.root).splits["OLD"][OLD], .5)
        self.assertEqual(Actions(self.root).cash["OK"][OLD], .5)

    def test_empty_independent_ledger_cannot_validate_an_empty_market_snapshot(self):
        save_events(self.root, end=DAY)
        info = data.read_json(self.path)
        self.assertEqual(Actions(self.root).through, DAY)
        feed = SimpleNamespace(get=lambda *_: self.fail("重复请求"))
        self.assertEqual(data.sync_events(self.root, DAY, feed), info)
        data.save_json(self.path, dict(info, finalCheck=DAY, files=dict.fromkeys(data.EVENT_FILES, STAMP)))
        with self.assertRaisesRegex(ValueError, "历史文件为空"):
            Actions(self.root)
        self.assertEqual(self.sync(self.live)["through"], DAY)
        self.assertEqual(self.requests, ["spec", SPLIT, CASH])
        self.assertEqual(Actions(self.root).cash["OK"][OLD], .5)

    def test_failed_commit_rolls_back_but_post_commit_cleanup_is_optional(self):
        blobs = pair([("NEW", DAY, "2:1")], [("OK", DAY, .4)])
        with patch.object(data, "save_json", side_effect=PermissionError("busy")), self.assertRaises(Unavailable):
            self.sync(blobs)
        self.assert_preserved()
        unlink = Path.unlink

        def busy(path, **kwargs):
            if path.parent == self.folder / "incoming" and path.suffix == ".parquet":
                raise PermissionError("busy")
            return unlink(path, **kwargs)

        with patch.object(Path, "unlink", busy):
            self.assertEqual(self.sync(blobs)["through"], DAY)
        self.assertEqual(self.requests, ["spec"])
        self.assertEqual(Actions(self.root).cash["OK"][DAY], .4)

    def test_broken_legacy_final_cache_rechecks_even_if_manifest_is_identical(self):
        blobs = {SPLIT: b"PAR1brokenPAR1", CASH: self.live[CASH]}
        (self.folder / (SPLIT + ".parquet")).write_bytes(blobs[SPLIT])
        hashes = {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()}
        legacy = {"through": DAY, "finalCheck": DAY, "files": dict.fromkeys(blobs, STAMP), "hashes": hashes}
        data.save_json(self.path, legacy)
        for final in (True, False):
            with self.assertRaises(Unavailable):
                self.sync(blobs, final=final)
            self.assertEqual(self.requests, ["spec"])
            self.assertEqual(data.read_json(self.path), legacy)
        self.assertEqual(self.sync(self.live)["finalCheck"], DAY)
        self.assertEqual(self.requests, ["spec", SPLIT])
        self.assertEqual(Actions(self.root).through, DAY)
        self.sync(self.live)
        self.assertEqual(self.requests, [])

    def test_isolated_rows_recheck_only_the_manifest_until_a_same_day_fix(self):
        blobs = pair([("ZZ", DAY, "2:1"), ("ZZ", DAY, "3:1"), ("AA", OLD, "1:0")],
                     [("OK", OLD, .5), ("YY", DAY, .3), ("YY", DAY, .3)])
        info = self.sync(blobs)
        self.assertEqual(info["rejectedEvents"], [["AA", OLD, "split", "invalid"],
                                                 ["YY", DAY, "cash", "duplicate"],
                                                 ["ZZ", DAY, "split", "duplicate"]])
        self.assertEqual(data.sync_events(self.root, DAY, None), info)
        book = Actions(self.root)
        self.assertEqual(book.cash["OK"][OLD], .5)
        self.assertNotIn(DAY, book.cash["YY"])
        self.assertNotIn(DAY, book.splits["ZZ"])
        with patch.object(data, "save_json", side_effect=AssertionError("unnecessary write")):
            for final in (True, False):
                self.assertEqual(self.sync(blobs, final=final), info)
                self.assertEqual(self.requests, ["spec"])
        # A legacy manifest lacking the rejection list cannot take the short cut.
        data.save_json(self.path, {k: v for k, v in info.items() if k != "rejectedEvents"})
        self.assertEqual(self.sync(blobs), info)
        self.assertEqual(self.requests, ["spec"])
        self.assertEqual(data.read_json(self.path), info)
        fixed = pair([("ZZ", DAY, "2:1")], [("OK", OLD, .5), ("YY", DAY, .3)])
        cleared = self.sync(fixed)
        self.assertNotIn("rejectedEvents", cleared)
        self.assertEqual(Actions(self.root).splits["ZZ"][DAY], .5)
        self.assertEqual(Actions(self.root).cash["YY"][DAY], .3)
        data.save_json(self.path, dict(cleared, rejectedEvents=info["rejectedEvents"]))
        self.assertEqual(self.sync(fixed), cleared)
        self.assertEqual(self.requests, ["spec"])
        self.sync(fixed)
        self.assertFalse(self.requests)
