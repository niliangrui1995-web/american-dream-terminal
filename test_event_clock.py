"""Corporate-action files are published at instants, not at UTC date boundaries."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace

import numpy as np

from corporate_actions import Actions
from daily_sources import Unavailable
from screen_data import EVENT_FILES, read_json, save_json, sync_events
from test_screen_data import save_events


BASE, TUE, WED = "2026-12-24", "2026-12-29", "2026-12-30"
NIGHT = "2026-12-30T04:52:43Z"
CLOSE = "2026-12-30T21:00:00Z"


class EventClock(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.folder = save_events(self.root, [("ZZ", "2025-06-02", "2:1")],
                                  [("YY", "2025-06-03", .25)], end=BASE)
        self.path = self.folder / "events.json"
        self.base = read_json(self.path)

    def sync(self, day, split, cash=None, *, target=None):
        paths = ["US/" + key + ".parquet" for key in EVENT_FILES]
        spec = dict(files=dict(zip(paths, (split, cash or split))),
                    hashes=dict(zip(paths, (self.base["hashes"][k] for k in EVENT_FILES))))
        calls = []

        def receive(label, url, **kwargs):
            calls.append(Path(url).name)
            if url.endswith("spec.json"):
                return json.dumps(spec).encode(), {}
            if target is None:
                self.fail("Unchanged Parquet files should not be downloaded again")
            return (self.folder / Path(url).name).read_bytes(), {}

        root = target or self.root
        info = sync_events(root, day, SimpleNamespace(get=receive), final=True)
        self.assertEqual(calls.count("spec.json"), 1)
        book = Actions(root)
        self.assertEqual((book.through, book.info), (info["through"], info))
        self.assertEqual(book.splits["ZZ"]["2025-06-02"], .5)
        self.assertEqual(book.cash["YY"]["2025-06-03"], .25)
        return info

    def test_last_closed_session_including_early_close_holidays_and_dst(self):
        cases = [
            ("2026-01-01T19:00:00Z", "2025-12-31"),
            ("2026-07-06T19:59:59Z", "2026-07-02"),
            ("2026-07-06T20:00:00Z", "2026-07-06"),
            ("2026-12-24T17:59:59Z", "2026-12-23"),
            ("2026-12-24T18:00:00Z", BASE),
            ("2026-12-27T23:30:00Z", BASE),
            (NIGHT, TUE),
            ("2026-12-30T20:59:59Z", TUE),
            (CLOSE, WED),
        ]
        for i, (stamp, through) in enumerate(cases):
            with self.subTest(stamp=stamp):
                day = {"2026-01-01": "2026-01-02", "2026-12-27": "2026-12-28"}.get(stamp[:10], stamp[:10])
                info = self.sync(day, stamp, target=self.root / str(i))
                self.assertEqual(info["through"], through)
                self.assertEqual(info.get("finalCheck"), through if through == day else None)

    def test_slower_file_controls_coverage_but_not_the_other_files_timestamp(self):
        for i, pair in enumerate(((NIGHT, CLOSE), (CLOSE, NIGHT))):
            with self.subTest(pair=pair):
                stamps = ["2026-12-29T23:52:43-05:00" if s == NIGHT else s for s in pair]
                info = self.sync(WED, *stamps, target=self.root / str(i))
                self.assertEqual(info["files"], dict(zip(EVENT_FILES, pair)))
                self.assertEqual(info["through"], TUE)
                self.assertIsNone(info.get("finalCheck"))

    def test_same_hash_can_advance_coverage_and_a_later_pair_is_not_clipped_to_the_request(self):
        self.assertEqual(self.sync(WED, NIGHT)["through"], TUE)
        info = self.sync(WED, CLOSE)
        self.assertEqual((info["through"], info["finalCheck"]), (WED, WED))
        info = self.sync(TUE, CLOSE, target=self.root / "earlier")
        self.assertEqual((info["through"], info["finalCheck"]), (WED, TUE))

    def test_ambiguous_timestamp_or_one_file_regressing_preserves_the_previous_pair(self):
        initial = self.sync(TUE, NIGHT)
        for stamp in ("2026-12-30T04:52:44", "2026-12-30T04:52:42Z", "2026-12-30T20:00:00-00:60"):
            with self.subTest(stamp=stamp):
                save_json(self.path, initial)
                previous = self.path.read_bytes()
                with self.assertRaises((Unavailable, ValueError)):
                    self.sync(WED, CLOSE, stamp)
                self.assertEqual(self.path.read_bytes(), previous)

    def test_legacy_utc_dates_do_not_bypass_a_required_online_recheck(self):
        for final in (TUE, WED):
            with self.subTest(final=final):
                save_json(self.path, dict(self.base, files=dict.fromkeys(EVENT_FILES, WED),
                                          through=WED, finalCheck=final))
                book = Actions(self.root)
                self.assertEqual(book.through, TUE)
                self.assertEqual(book.info.get("finalCheck"), TUE if final == TUE else None)
                self.assertEqual(sync_events(self.root, WED, None), book.info)
                info = self.sync(WED, CLOSE)
                self.assertEqual(info["files"], dict.fromkeys(EVENT_FILES, CLOSE))
                self.assertEqual((info["through"], info["finalCheck"]), (WED, WED))

    def test_explicit_local_baseline_has_no_inferred_file_timestamps(self):
        self.assertEqual(sync_events(self.root, BASE, None), self.base)
        book = Actions(self.root)
        self.assertEqual((book.info, book.through), (self.base, BASE))

    def test_uncertain_legacy_split_blocks_only_affected_cash_until_an_instant_is_verified(self):
        save_events(self.root, [("ZZ", WED, "1:20")], [("ZZ", TUE, 2.), ("YY", TUE, .1)], end=WED)
        meta = read_json(self.path)
        prices = np.array([10., 9.9])

        def plan(ticker):
            return Actions(self.root).factors(ticker, ["2026-12-28", TUE], prices, prices, BASE)

        for stamp in (WED, "2026-12-30T14:31:00Z", "2026-12-30T20:59:59Z"):
            with self.subTest(stamp=stamp):
                save_json(self.path, dict(meta, files=dict.fromkeys(EVENT_FILES, stamp), finalCheck=WED))
                held = plan("ZZ")
                self.assertFalse(held.events)
                self.assertIn([TUE, "无法核实股息与前收的股数口径"], held.issues)
                self.assertEqual(plan("YY").events, [[1, .99, 1., "cash", TUE, .1]])
        save_json(self.path, dict(meta, files=dict.fromkeys(EVENT_FILES, CLOSE)))
        settled = plan("ZZ")
        self.assertFalse(settled.issues)
        self.assertEqual(settled.events, [[1, .99, 1., "cash", TUE, .1]])
