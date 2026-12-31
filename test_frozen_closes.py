"""Append a late bar and correct another while a reader holds the earlier cut."""
import json
import unittest
from unittest.mock import Mock, patch

import daily_store as store
from daily_update import DailyUpdater
from market_snapshot import Snapshot
from read_daily import bars
import test_missing_trade_dates as gaps
from test_screen_data import feed_line, save_events
import volume_review


class FrozenCloses(unittest.TestCase):
    def setUp(self):
        f = self.case = gaps.MissingTradeDates()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.archive()
        save_events(f.home, end=gaps.WED)
        with f.db:
            f.db.execute("UPDATE bars SET open=18.63,high=18.63,source='tencent_close' WHERE ticker=? AND day=?",
                         (gaps.KEY, gaps.WED))
        self.before = Snapshot(f.path, data_dir=f.root)
        self.owner = DailyUpdater(self.before, lambda: None)

    def backfill(self):
        row = store.DailyBar(gaps.KEY, gaps.TUE, 18.21, 18.21, 18.21, 18.21, 878, "tencent")
        self.assertEqual(store.append(self.case.db, gaps.TUE, [row], {gaps.KEY}), 1)

    def correct(self):
        f = self.case
        feed = Mock(cache=f.root, blocked=set())
        feed.get.return_value = (feed_line(**{
            "0": 'v_usTCBS="200', "1": f.listings[gaps.KEY]["name"], "2": "TCBS.OQ", "3": "18.25",
            "5": "18.63", "6": "1262", "30": gaps.WED + " 16:05:05", "33": "18.63",
            "34": "18.15", "36": "1262"}), {})
        ref = store.DailyBar(gaps.KEY, gaps.WED, 18.63, 18.63, 18.15, 18.25, 1262, "marketparquet")
        pending = volume_review.PendingRanges({})
        volume_review.reconcile(self.owner, f.db, gaps.WED, [ref], feed, 100, ranges=pending)
        self.assertEqual(pending.confirm(self.owner, f.db, gaps.WED), 1)

    def check_snapshot(self, snap, *, corrected):
        self.assertEqual((snap.version, snap.volume_revision),
                         (self.before.version + int(corrected), int(corrected)))
        self.assertEqual(snap.missing_trade_dates, {} if corrected else {gaps.KEY: [gaps.TUE]})
        result = json.loads(snap.bars(gaps.KEY)[0])
        self.assertEqual((result["version"], result["volumeRevision"]), (snap.version, snap.volume_revision))
        self.assertEqual(result["rows"][-1][3:6], [18.15, 18.25, 1262] if corrected else [18.25, 18.25, 1207])

    def test_snapshot_freezes_both_counters_before_reading_the_second(self):
        read = store.volume_version

        def race(db):
            with patch.object(store, "volume_version", read):
                self.backfill()
                self.correct()
            return read(db)

        with patch.object(store, "volume_version", side_effect=race):
            snap = Snapshot(self.case.path, data_dir=self.case.root)
        self.check_snapshot(snap, corrected=False)
        self.check_snapshot(snap.refreshed(), corrected=True)

    def test_refresh_cannot_pair_an_older_correction_with_a_newer_backfill(self):
        read = store.volume_version

        def race(db):
            revision = read(db)
            with patch.object(store, "volume_version", read):
                self.correct()
                self.backfill()
            return revision

        with patch.object(store, "volume_version", side_effect=race):
            snap = self.before.refreshed()
        self.check_snapshot(snap, corrected=False)
        self.check_snapshot(snap.refreshed(), corrected=True)

    def export_race(self, mode):
        read = store.read_rows

        def race(*args, **kwargs):
            self.backfill()
            self.correct()
            return read(*args, **kwargs)

        def export():
            columns, rows = bars("TCBS", dbfile=self.case.path, data_dir=self.case.root, basis=mode)
            return len(rows), rows[-1][columns.index("low")], rows[-1][columns.index("volume")]

        with patch.object(store, "read_rows", side_effect=race):
            self.assertEqual(export(), (2, 18.25, 1207))
        self.assertEqual(export(), (3, 18.15, 1262))

    def test_source_export(self):
        self.export_race("source")

    def test_forward_export(self):
        self.export_race("forward")

    def test_backward_export(self):
        self.export_race("backward")
