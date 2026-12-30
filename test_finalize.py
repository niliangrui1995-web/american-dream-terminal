"""Isolated close-stage recovery. All prices, clocks and responses are synthetic."""
from datetime import datetime, timedelta
import unittest
from unittest.mock import patch

import close_review
import cloud_once as cloud
import daily_store as store
import market_cap
import screener
import security_master
from daily_sources import ET, Feeds, Unavailable
import test_close_review as stages
import test_market_cap as caps
import test_tencent_caps as backup
from test_updates import NEXT, utc


class FinalizationTests(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def before_final(self):
        case = self.fixture(caps.MarketCapTests)
        case.request.side_effect = TimeoutError("offline")
        with self.assertLogs("market_cap", level="WARNING"):
            for step, stamp in enumerate(("2026-12-24T13:30", "2026-12-24T15:00",
                                          "2026-12-28T08:29"), 1):
                case.now.return_value = datetime.fromisoformat(stamp).replace(tzinfo=ET)
                with store.connect(case.snap.dbfile, write=True) as db:
                    close_review.save(db, caps.DAY, dict(step=step))
                self.assertIsNone(market_cap.refresh(case.snap))
        self.assertEqual(case.request.call_count, 3)
        case.now.return_value += timedelta(minutes=1)
        with store.connect(case.snap.dbfile, write=True) as db:
            close_review.save(db, caps.DAY, dict(step=4))
        return case

    def test_standalone_screen_retries_the_primary_only_in_the_online_window(self):
        f = self.fixture(backup.BackupTests)
        f.fail()
        self.assertEqual(market_cap.ensure_backup(f.snap, [backup.packet()]), 1)
        f.case.request.side_effect = None

        def read_source(online):
            with patch.object(screener, "stocks", return_value={}), patch.object(screener, "Feeds"), \
                    patch.object(screener, "sync_events", side_effect=RuntimeError("end of cap probe")), \
                    self.assertRaisesRegex(RuntimeError, "end of cap probe"):
                screener.execute(f.snap, root=f.case.root / "screening", online=online, progress=lambda _: None)
            return market_cap.screen_data_source(f.snap, caps.DAY)[2]

        self.assertEqual(read_source(True), "Tencent")  # Backoff is still in force.
        f.case.now.return_value = f.case.now.return_value.replace(hour=15)
        self.assertEqual(read_source(False), "Tencent")
        self.assertEqual(f.case.request.call_count, 1)
        self.assertEqual(read_source(True), "Nasdaq")
        self.assertEqual(read_source(True), "Nasdaq")
        self.assertEqual(f.case.request.call_count, 2)
        f.get.assert_not_called()

    def test_final_attempt_survives_late_third_failure_and_reuses_success(self):
        case = self.before_final()
        case.request.side_effect = None
        self.assertEqual(market_cap.refresh(case.snap), 1)
        self.assertEqual(market_cap.refresh(case.snap), 1)
        self.assertEqual(case.caps(), {"s:ABC": 45679})
        self.assertEqual(case.request.call_count, 4)

    def test_failed_final_attempt_stays_bounded_and_rejects_wrong_date(self):
        case = self.before_final()
        case.request.side_effect = None
        case.request.return_value = caps.feed(caps.quote(), asof=NEXT)
        with self.assertLogs("market_cap", level="WARNING"):
            self.assertIsNone(market_cap.refresh(case.snap))
        case.now.return_value += timedelta(minutes=31)
        self.assertIsNone(market_cap.refresh(case.snap))
        self.assertEqual(case.request.call_count, 4)
        self.assertEqual(case.caps(), {})

    def test_unused_final_attempt_cannot_fetch_intraday_or_after_next_close(self):
        case = self.before_final()
        for hour, minute in ((9, 30), (16, 29), (16, 30)):
            case.now.return_value = datetime(2026, 12, 28, hour, minute, tzinfo=ET)
            self.assertIsNone(market_cap.refresh(case.snap))
        self.assertEqual(case.request.call_count, 3)

    def test_no_verified_caps_keeps_preview_until_cache_is_ready(self):
        screen = self.fixture(stages.StagedScreen)
        screen.stage(4, market="ready")
        market_cap.cache_path(screen.snap, screen.day).unlink()
        export = screen.root / "selected.csv"
        export.write_bytes(b"previous")
        with patch.object(Feeds, "get", return_value=(screen.manifest(), {})), \
                patch.object(market_cap, "refresh", return_value=None):
            result = screen.run_service()
            self.assertTrue(result["preliminary"])
            self.assertEqual(result["waitingFor"], ["等待当日市值核验"])
            self.assertEqual(result["rows"][2]["status"], "review")
            self.assertEqual(export.read_bytes(), b"previous")
            self.assertFalse((screen.root / "point_in_time.sqlite3").exists())
            screen.case.save_caps(screen.day)
            final = screen.run_service()
        self.assertEqual(result["version"], final["version"])
        self.assertFalse(final["preliminary"])
        self.assertEqual(final["rows"][2]["status"], "pass")
        self.assertNotEqual(export.read_bytes(), b"previous")
        self.assertTrue((screen.root / "point_in_time.sqlite3").exists())

    def test_missed_final_is_reported_without_backdating_a_later_close(self):
        case = self.fixture(stages.StagedJob)
        case.feed.market_ready = True
        case.job.run(case.night)
        old = close_review.current(case.snap, NEXT)
        self.assertEqual(old["step"], 3)
        case.restart()
        with self.assertLogs("daily", level="WARNING") as logs:
            case.job.run(utc("2026-12-29T21:30"))
        self.assertIn(NEXT + " 未完成开盘前终核", " ".join(logs.output))
        self.assertEqual(close_review.current(case.snap, NEXT), old)
        self.assertEqual(close_review.current(case.snap, "2026-12-29")["step"], 1)

    def test_one_shot_reloads_failed_manifest_then_finishes_without_redownloading_bars(self):
        screen = self.fixture(stages.StagedScreen)
        screen.stage(4, market="ready")
        with patch.object(Feeds, "get", side_effect=Unavailable("offline")):
            preview = screen.run_service()
        self.assertTrue(preview["pendingActions"])
        now = datetime.fromtimestamp(preview["generated"], ET)
        progress = {}
        with patch.object(cloud, "ScreenService", side_effect=lambda _: stages.ScreenService(screen.root)), \
                patch.object(Feeds, "get", return_value=(screen.manifest(), {})) as get:
            cloud.screen_once(screen.snap, screen.day, now + timedelta(minutes=10), progress)
            self.assertIn(screen.day, progress["pendingReviews"])
            get.assert_not_called()
            final = cloud.screen_once(screen.snap, screen.day, now + timedelta(minutes=30), progress)
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args.args[0], "公司行动清单")
            self.assertFalse(final.result["preliminary"])
            self.assertTrue(final.result["history"]["edition"])
            self.assertTrue(cloud.archived(screen.root, final.result))
            self.assertFalse(cloud.archived(screen.root, dict(final.result, signature="other")))
            self.assertFalse(cloud.archived(screen.root, dict(final.result, total=100)))
            self.assertEqual(progress["pendingReviews"], {})
            self.assertEqual(final.result["version"], preview["version"])

    def test_missed_final_uses_original_directory_and_only_the_dated_file(self):
        case = self.fixture(stages.StagedJob)
        case.job.run(case.start)
        directory = {key: dict(name=r["name"], category=r["category"], exchange_code="N")
                     for key, r in case.snap.original.items() if key.startswith("s:")}
        security_master.observe(case.path, NEXT, directory)
        case.restart()
        case.feed.calls.clear()
        case.feed.market_ready = True
        case.job.finish_previous(NEXT, utc("2026-12-29T21:30"))
        review = close_review.current(case.snap, NEXT)
        self.assertEqual((review["step"], review["market"], review["combined"]), (4, "ready", [2, 3]))
        self.assertEqual([entry[:2] for entry in case.feed.calls], [("market", NEXT)])
        self.assertEqual(case.snap.refreshed().version, case.snap.version)
        self.assertEqual(security_master.directory(case.path)[0], NEXT)

    def test_missed_final_without_original_identity_stays_pending(self):
        case = self.fixture(stages.StagedJob)
        case.job.run(case.start)
        progress = {}
        with patch.object(cloud, "ScreenService") as service, patch.object(cloud, "DailyUpdater") as job:
            service.return_value.result = None
            cloud.recover_previous(case.snap, utc("2026-12-30T21:30"), progress)
        job.assert_not_called()
        self.assertEqual(set(progress["pendingReviews"]), {NEXT, "2026-12-29"})
        self.assertEqual(close_review.current(case.snap, NEXT)["step"], 1)

    def test_rebind_prior_cap_batch_after_late_bar_never_requests_live_quotes(self):
        case = self.fixture(caps.MarketCapTests)
        self.assertEqual(market_cap.refresh(case.snap), 1)
        case.now.return_value = datetime(2026, 12, 28, 17, tzinfo=ET)
        case.snap.version += 1
        market_cap.revalidate_stored(case.snap, caps.DAY)
        self.assertEqual(market_cap.screen_caps(case.snap, caps.DAY), {"s:ABC": 45679})
        case.request.assert_called_once()
        case.snap.directory_day = NEXT
        with self.assertRaises(ValueError):
            market_cap.revalidate_stored(case.snap, caps.DAY)


if __name__ == "__main__":
    unittest.main()
