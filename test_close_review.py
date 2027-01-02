"""Offline staged close tests. Prices, clock, failures and restart are controlled here."""
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import duckdb

import close_review
import market_cap
from daily_sources import ET, Feeds, Unavailable
import daily_store as store
from daily_update import DailyUpdater, calendar, checkpoints
import screen_data
from screen_service import ScreenService
import screener
import terminal
from test_support import start_case
import test_screener as fixtures
from test_updates import BASE, NEXT, FakeFeeds, fixture, utc
from test_market_cap import feed as market_feed, quote
from test_screen_data import save_events
from verify_screen import verify


class Stages(unittest.TestCase):
    def test_close_and_next_session_not_calendar_day(self):
        for date, start, expected in [
            (BASE, "2026-12-24T18:30", ("12-24 13:30", "12-24 15:00", "12-24 22:00", "12-28 08:30")),
            (NEXT, "2026-12-28T21:30", ("12-28 16:30", "12-28 18:00", "12-29 01:00", "12-29 08:30")),
            ("2026-03-06", "2026-03-06T21:30", ("03-06 16:30", "03-06 18:00", "03-07 01:00", "03-09 08:30")),
            ("2026-10-30", "2026-10-30T20:30", ("10-30 16:30", "10-30 18:00", "10-31 01:00", "11-02 08:30")),
        ]:
            with self.subTest(date=date):
                now = utc(start)
                for name in ("UTC", "Asia/Makassar", "Asia/Jakarta", "Pacific/Kiritimati", "America/Los_Angeles"):
                    local = now.astimezone(ZoneInfo(name))
                    days, last, due = calendar(date, local)
                    self.assertEqual(last, date)
                    times = checkpoints(date, local, days[date], due)
                    self.assertEqual(tuple(now.fromtimestamp(i, ET).strftime("%m-%d %H:%M") for i in times), expected)
                    self.assertEqual(times[0], now.timestamp())


class DelayedFeed(FakeFeeds):
    def __init__(self, folder):
        super().__init__(threading.Event(), folder / "updates" / "incoming")
        self.market_ready = False
        self.gap = None
        self.no_trade = set()
        self.price = 11

    def stocks(self, day, keys):
        self.calls.append(("market", day, set(keys)))
        if not self.market_ready:
            return []
        self.cache.mkdir(exist_ok=True, parents=True)
        path = self.cache / (day + ".parquet")
        # Match Feeds.stocks' contract: one retained file per successful session.
        if path.exists():
            raise AssertionError("duplicate market file download")
        with duckdb.connect() as db:
            db.execute("""COPY (SELECT unnest(['AAPL','ABR.D']) AS symbol, ?::DATE AS date,
                          'Stock' AS asset_type, 10 AS open, 15 AS high, 9 AS low,
                          unnest([?, 11]) AS close, 12345 AS volume)
                          TO ? (FORMAT PARQUET)""", [day, self.price, str(path)])
        from daily_sources import market_file
        return market_file(path, day, keys)

    def quotes(self, keys, close):
        day = close.date().isoformat()
        self.calls.append(("quotes", day, set(keys)))
        rows = [store.DailyBar(k, day, 10, 15, 9, 11, 12345, "tencent_close")
                for k in keys if k != self.gap and k not in self.no_trade]
        return rows, self.no_trade.intersection(keys)

    def kline(self, key, day, exchange=None):
        self.calls.append(("kline", key, day))
        return []

    def history(self, key, day):
        self.calls.append(("history", key, day))
        return []


class StagedJob(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        fixture(self.folder)
        self.path = self.folder / "updates/daily.sqlite3"
        self.feed = DelayedFeed(self.folder)
        self.start = utc("2026-12-28T21:30")
        self.second = utc("2026-12-28T23:00")
        self.night = utc("2026-12-29T06:00")
        self.final = utc("2026-12-29T13:30")
        self.seen = []
        self.restart()

    def refresh(self):
        self.snap = self.snap.refreshed()

    def notification(self, batches):
        self.seen.append((self.snap.version, close_review.current(self.snap, NEXT)["step"]))

    def restart(self):
        self.snap = terminal.Snapshot(self.path, data_dir=self.folder)
        directory = {k: dict(category=r["category"], exchange_code="N") for k, r in self.snap.original.items()}
        self.job = DailyUpdater(self.snap, self.refresh, feeds=lambda *_: self.feed,
                                directory=directory, after_close=self.notification)

    def test_complete_first_pass_still_checks_and_restarts_without_redownloading(self):
        self.job.run(self.start)
        self.assertEqual(self.snap.version, 5)
        self.assertEqual(self.job.next_tick, self.second.timestamp())
        self.assertEqual(self.seen, [(5, 1)])
        self.feed.calls.clear()
        self.restart()
        self.job.run(self.start + timedelta(minutes=1), force=True)
        self.job.run(self.second)
        self.assertEqual(self.feed.calls, [])
        self.assertEqual(self.job.next_tick, self.night.timestamp())
        self.feed.market_ready = True
        self.job.run(self.night)
        self.assertEqual([x[0] for x in self.feed.calls], ["market"])
        self.assertEqual(self.job.status()["review"]["compared"], 2)
        self.assertFalse(self.job.status()["review"]["conflicts"])
        self.assertEqual(self.job.next_tick, self.final.timestamp())
        self.feed.calls.clear()
        self.restart()
        self.job.run(self.final)
        self.job.run(self.final + timedelta(seconds=1), force=True)
        self.assertFalse(self.feed.calls)
        self.assertEqual(self.seen[-1], (5, 4))
        self.assertEqual(self.job.next_tick, utc("2026-12-29T21:30").timestamp())

    def test_travel_across_a_missed_checkpoint_does_not_repeat_daily_downloads(self):
        self.job.run(self.start.astimezone(ZoneInfo("Asia/Makassar")))
        self.assertEqual(self.job.next_tick, self.second.timestamp())
        self.feed.calls.clear()
        self.restart()
        self.feed.market_ready = True
        self.job.run(self.night.astimezone(ZoneInfo("Asia/Jakarta")))
        self.assertEqual(self.job.status()["review"]["combined"], [2])
        self.assertEqual(self.job.next_tick, self.final.timestamp())
        third = close_review.current(self.snap, NEXT)
        self.assertEqual(third["step"], 3)
        self.restart()
        self.job.run(self.night.astimezone(ZoneInfo("America/Los_Angeles")))
        self.assertEqual(close_review.current(self.snap, NEXT), third)
        self.job.run(self.final.astimezone(ZoneInfo("Pacific/Kiritimati")))
        self.assertEqual(self.seen[-1], (5, 4))
        self.assertEqual([call[0] for call in self.feed.calls], ["market"])
        self.assertEqual(self.job.next_tick, utc("2026-12-29T21:30").timestamp())

    def test_fallback_moves_past_frozen_and_confirmed_empty_symbols(self):
        stamp = int(self.start.timestamp())
        schedule, latest, next_close = calendar(BASE, self.start)
        self.job.pass_start = time.monotonic()
        with store.connect(self.path, write=True) as db, \
                patch.object(self.job, "blocked", side_effect=lambda key, _: key == "s:AAPL"):
            with db:
                db.executemany("INSERT INTO checked VALUES(?,?,'daily','absent',0)",
                               [(NEXT, "s:AAPL"), (NEXT, "s:ABR$D"), ("2026-12-27", "s:ABR$D")])
            self.assertEqual(self.job.next_fallback(db, stamp, schedule), (NEXT, "s:ABR$D"))
            self.job.fill_one(db, self.feed, schedule, self.start)
            self.assertEqual(self.feed.calls, [("history", "s:ABR$D", NEXT)])
            with db:
                db.execute("DELETE FROM checked WHERE source='history'")
                db.execute("INSERT INTO checked VALUES(?,'s:ABR$D','quote','empty',1)", (NEXT,))
            self.assertIsNone(self.job.next_fallback(db, stamp + 60, schedule))
            now = self.start + timedelta(seconds=60)
            self.job.fill_one(db, self.feed, schedule, now)
            self.job.report(db, latest, next_close, now, 0, schedule=schedule)
            self.assertEqual(self.job.next_tick, next_close.timestamp())
            self.assertEqual(len(self.feed.calls), 1)

    def test_only_gaps_and_no_trade_are_distinct(self):
        self.feed.gap = "s:ABR$D"
        self.job.run(self.start)
        self.assertEqual(self.job.status()["missingSymbols"], [self.feed.gap])
        self.feed.calls.clear()
        self.feed.gap = None
        self.job.run(self.second)
        self.assertEqual(self.feed.calls, [("quotes", NEXT, {"s:ABR$D"})])
        self.assertEqual(self.seen[-1], (5, 2))
        self.assertFalse(self.job.status()["missingSymbols"])

    def test_unresolved_stock_retries_after_last_stage_even_after_many_attempts(self):
        self.feed.gap = "s:AAPL"
        self.job.run(self.start)
        with store.connect(self.path, write=True) as db:
            db.execute("UPDATE runs SET attempts=12 WHERE day=?", (NEXT,))
            db.commit()
        self.job.run(self.final)
        self.assertEqual(self.job.next_tick, self.final.timestamp() + 1800)
        self.feed.calls.clear()
        self.feed.gap = None
        self.restart()
        self.job.run(self.final + timedelta(minutes=30))
        self.assertEqual(self.feed.calls, [("quotes", NEXT, {"s:AAPL"})])
        self.assertEqual(self.seen[-1], (5, 4))
        self.assertEqual(self.job.status()["missingSymbols"], [])

    def test_late_file_backfills_without_overwriting_discrepancy(self):
        self.feed.gap = "s:ABR$D"
        self.job.run(self.start)
        before = store.read_rows("s:AAPL", path=self.path)
        self.feed.calls.clear()
        self.feed.price = 13
        self.feed.market_ready = True
        self.job.run(self.night)
        self.assertEqual([c[0] for c in self.feed.calls], ["market"])
        self.assertEqual(store.read_rows("s:AAPL", path=self.path), before)
        self.assertEqual(store.read_rows("s:ABR$D", path=self.path)[0][-1], "marketparquet")
        self.assertEqual(self.job.status()["review"]["conflicts"], ["s:AAPL"])
        self.assertEqual(self.job.status()["added"], 1)
        self.assertEqual(self.seen[-1], (5, 3))
        self.assertEqual(self.job.status()["review"]["compared"], 1)

    def test_file_wait_retry_and_cached_initial_day(self):
        self.job.run(self.start)
        self.feed.calls.clear()
        self.job.run(self.night)
        self.assertEqual(self.job.next_tick, self.night.timestamp() + 3600)
        self.assertEqual(self.job.status()["review"]["market"], "waiting")
        self.feed.calls.clear()
        self.restart()
        self.job.run(self.night + timedelta(minutes=4), force=True)
        self.assertEqual(self.feed.calls, [])
        self.feed.market_ready = True
        self.job.run(self.night + timedelta(hours=1))
        self.assertEqual(self.job.status()["review"]["market"], "ready")
        self.assertEqual([c[0] for c in self.feed.calls], ["market"])

    def test_early_market_file_is_not_fetched_twice(self):
        self.feed.market_ready = True
        self.job.run(self.start)
        self.assertTrue((self.feed.cache / (NEXT + ".parquet")).is_file())
        self.feed.calls.clear()
        self.restart()
        self.job.run(self.final)
        self.assertEqual(self.feed.calls, [])
        self.assertEqual(self.seen[-1], (5, 4))
        self.assertEqual(self.job.status()["review"]["compared"], 0)
        self.assertEqual(self.job.status()["review"]["combined"], [2, 3])

    def test_primary_market_file_checked_against_independent_cached_nasdaq_price(self):
        self.feed.market_ready = True
        self.job.run(self.start)
        self.job.directory["s:AAPL"]["name"] = "Apple Inc."
        raw = market_feed(quote("AAPL", "Apple Inc.", price="$12", volume="12345"), asof=NEXT)
        path = self.path.parent / "market_caps/source.json"
        screen_data.save_json(path, dict(day=NEXT, captured=self.start.isoformat(), verified=True,
                                         payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest()))
        self.feed.calls.clear()
        with patch.object(market_cap, "_download", side_effect=AssertionError("unexpected download")):
            self.job.run(self.night)
        self.assertEqual(self.feed.calls, [])
        self.assertEqual(self.job.status()["review"]["compared"], 1)
        self.assertEqual(self.job.status()["review"]["conflicts"], ["s:AAPL"])

    def test_late_zero_volume_does_not_seal_the_gap_with_a_false_bar(self):
        self.feed.gap = "s:ABR$D"
        self.job.run(self.start)
        placeholder = store.DailyBar(self.feed.gap, NEXT, 10, 10, 10, 10, 0, "thin")
        with patch.object(self.feed, "kline", return_value=[placeholder]):
            self.job.run(self.second)
        self.assertFalse(store.read_rows(self.feed.gap, path=self.path))
        self.assertIn(self.feed.gap, self.job.status()["missingSymbols"])
        self.feed.market_ready = True
        self.job.run(self.night)
        self.assertEqual(store.read_rows(self.feed.gap, path=self.path)[0][5], 12345)

    def test_no_trade_confirmation_invalidates_preview_even_without_a_new_bar(self):
        self.feed.gap = "s:AAPL"
        self.job.run(self.start)
        sig = lambda: screener.fingerprint(self.snap, self.folder, self.snap.files["s"][0])
        old = sig()
        self.feed.no_trade.add(self.feed.gap)
        self.job.run(self.start + timedelta(minutes=65), force=True)
        self.assertEqual(self.job.status()["emptySymbols"], ["s:AAPL"])
        self.assertEqual(self.seen[-2:], [(4, 1), (4, 1)])
        self.assertNotEqual(sig(), old)

class StagedScreen(unittest.TestCase):
    def setUp(self):
        case = start_case(self, fixtures.OfflineTests("test_price_only_strategy_needs_no_side_files"))
        self.case = case
        self.root = case.root
        self.snap = case.snapshot
        self.snap.files = {"s": (case.src, None)}
        self.day = case.day
        # The online supplier always provides market-wide history, including
        # splits outside the four-stock fixture.
        save_events(self.root, [("ZZOUT", case.days[0], "2:1")], [("ZZXA", case.days[10], 2.)], end=self.day)
        self.snap.directory_day = self.day
        self.snap.issues = {k: SimpleNamespace(status="", sid=v["securityId"]) for k, v in self.snap.items.items()}
        self.service = ScreenService(self.root)
        self.addCleanup(self.service.close)

    def stage(self, step, **extra):
        with store.connect(self.snap.dbfile, write=True) as db:
            close_review.save(db, self.day, dict(step=step, **extra))

    def run_service(self):
        self.assertTrue(self.service.request(self.snap))
        self.service.thread.join(15)
        state = self.service.state(self.snap, self.day)
        self.assertFalse(state["running"] or state["error"] or state["stale"], state)
        return self.service.result

    def manifest(self):
        meta = screen_data.read_json(self.root / "sources/events.json")
        return json.dumps(dict(
            files={"US/" + k + ".parquet": self.day + "T21:00:00Z" for k in meta["hashes"]},
            hashes={"US/" + k + ".parquet": v for k, v in meta["hashes"].items()})).encode()

    def test_changed_review_triggers_recalculation_and_final_ranking_without_refetch(self):
        self.stage(1)
        with patch.object(Feeds, "get", return_value=(self.manifest(), {})) as get:
            early = self.run_service()
            self.assertTrue(early["preliminary"])
            self.assertEqual(early["rows"][2]["status"], "pass")
            self.assertFalse((self.root / "selected.csv").exists())
            self.assertFalse((self.root / "point_in_time.sqlite3").exists())
            self.assertTrue((self.root / "preview/selected.csv").exists())
            self.assertFalse(self.service.request(self.snap))
            issue = {"s:ZZXC": "日文件与本地最高价不符"}
            self.stage(3, market="ready", conflicts=issue)
            self.assertTrue(self.service.state(self.snap)["stale"])
            night = self.run_service()
            self.assertEqual(night["rows"][2]["status"], "review")
            self.assertIsNone(night["rows"][2]["rps120"])
            self.assertFalse(get.called)
            self.stage(4, market="ready", conflicts=issue)
            final = self.run_service()
            self.assertFalse(final["preliminary"])
            self.assertTrue((self.root / "point_in_time.sqlite3").exists())
            self.assertEqual(final["rows"][2]["status"], "review")
            self.assertTrue((self.root / "audit/results.json").exists())
            self.assertFalse(self.service.request(self.snap))
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args[0][0], "公司行动清单")
            self.assertEqual(verify(self.snap, root=self.root, source=self.case.src)["checked"], 12)

    def test_preopen_refresh_failure_is_not_final_and_does_not_publish_bad_ranks(self):
        self.stage(4, market="ready")
        with patch.object(Feeds, "get", side_effect=Unavailable("offline")):
            interim = self.run_service()
        self.assertTrue(interim["preliminary"])
        self.assertIn("公司行动清单终核中", interim["waitingFor"])
        self.assertGreater(self.service.state(self.snap)["retryIn"], 0)
        self.assertFalse((self.root / "selected.csv").exists())
        self.service.close()
        self.service = ScreenService(self.root)
        self.addCleanup(self.service.close)
        self.assertFalse(self.service.request(self.snap))
        self.assertGreater(self.service.state(self.snap)["retryIn"], 0)
        self.service.retry_at = 1
        with patch.object(Feeds, "get", return_value=(self.manifest(), {})) as get:
            self.service.retry(self.snap, self.day)
            self.service.thread.join(15)
        self.assertEqual(get.call_count, 1)
        self.assertFalse(self.service.result["preliminary"])
        self.assertTrue((self.root / "selected.csv").exists())

    def test_step_four_without_same_day_directory_stays_preliminary(self):
        self.stage(4, market="ready")
        self.snap.directory_day = ""
        with patch.object(Feeds, "get", return_value=(self.manifest(), {})):
            result = self.run_service()
        self.assertTrue(result["preliminary"])
        self.assertIn("等待当日证券目录", result["waitingFor"])
        self.assertFalse((self.root / "point_in_time.sqlite3").exists())
        self.snap.directory_day = self.day
        self.assertTrue(self.service.state(self.snap)["stale"])

    def test_locked_export_rolls_back_entire_edition_and_retry_commits(self):
        import point_in_time as history
        import screen_publication
        from contextlib import closing
        self.stage(3, market="ready")
        preview = self.case.run_case()
        self.stage(4, market="ready")
        for name in ("screen.csv", "selected.csv", "review.csv"):
            (self.root / name).write_text("previous", encoding="utf8")
        original = Path.replace

        def locked(src, dest):
            if dest == self.root / "selected.csv" and src.name == "selected.csv":
                raise PermissionError("file in use")
            return original(src, dest)

        with patch.object(Feeds, "get", return_value=(self.manifest(), {})), \
                patch.object(Path, "replace", locked), self.assertRaises(PermissionError):
            screener.execute(self.snap, root=self.root, source=self.case.src, progress=str)
        self.assertFalse(screen_publication.journal(self.root).exists())
        self.assertEqual(screen_data.read_json(self.root / "latest.json"), preview)
        self.assertFalse((self.root / "rps.parquet").exists())
        for name in ("screen.csv", "selected.csv", "review.csv"):
            self.assertEqual((self.root / name).read_bytes(), b"previous")
        with closing(history.read(self.root)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM editions").fetchone()[0], 0)
        final = self.case.run_case()
        self.assertTrue(screen_publication.verified(final))
        self.assertTrue(history.archived(self.root, final))
        self.assertTrue(self.service.state(self.snap)["ready"])
        final["rows"][0]["close"] += 1
        self.assertFalse(history.archived(self.root, final))
        final = screen_data.read_json(self.root / "latest.json")
        import sqlite3
        with closing(sqlite3.connect(history.path(self.root))) as db, db:
            db.execute("UPDATE members SET close=close+1 WHERE symbol='ZZXA'")
        self.assertFalse(history.archived(self.root, final))
        self.assertFalse(self.service.state(self.snap)["ready"])

    def test_recover_uncommitted_export_at_restart(self):
        import screen_publication
        marker = screen_publication.journal(self.root)
        stage = marker.parent
        (stage / "previous").mkdir(parents=True)
        (stage / "previous/screen.csv").write_bytes(b"last good")
        (self.root / "screen.csv").write_bytes(b"orphan")
        (self.root / "rps.parquet").write_bytes(b"bad")
        (stage / "latest.json").write_bytes(b"not replaced")
        screen_data.save_json(marker, dict(edition=1, signature="batch", prior=["screen.csv"]))
        screen_publication.recover(self.root)
        screen_publication.recover(self.root)
        self.assertEqual((self.root / "screen.csv").read_bytes(), b"last good")
        self.assertFalse((self.root / "rps.parquet").exists())
        self.assertFalse(marker.exists())

    def test_failed_final_validation_keeps_preview_and_prior_exports_intact(self):
        self.stage(3, market="ready")
        preview = self.case.run_case()
        output = self.root / "selected.csv"
        output.write_bytes(b"prior")
        self.stage(4, market="ready")
        with patch.object(Feeds, "get", return_value=(self.manifest(), {})), \
                patch("verify_screen.verify", side_effect=ValueError("bad ranks")), \
                self.assertRaisesRegex(ValueError, "bad ranks"):
            screener.execute(self.snap, root=self.root, source=self.case.src, progress=str)
        self.assertEqual(screen_data.read_json(self.root / "latest.json"), preview)
        self.assertEqual(output.read_bytes(), b"prior")
        self.assertFalse((self.root / "point_in_time.sqlite3").exists())

    def test_waiting_file_retries_to_final_without_changing_daily_version(self):
        self.stage(4, market="waiting")
        with patch.object(Feeds, "get", return_value=(self.manifest(), {})) as get:
            initial = self.run_service()
            self.assertIn("等待全市场日文件", initial["waitingFor"])
            self.stage(4, market="ready", conflicts={})
            final = self.run_service()
            self.assertEqual(get.call_count, 1)
        self.assertEqual(initial["version"], final["version"])
        self.assertFalse(final["preliminary"])

    def test_duplicate_valid_closing_print_does_not_invalidate_the_snapshot(self):
        original = {"ZZ": dict(asof="2025-06-05", time="2025-06-05 16:05:00",
                               price=10., volume=250000, source="tencent_us")}
        day = "2025-06-05"
        path = self.root / "closing_quotes" / (day + ".json")
        screen_data.save_json(path, original)
        with patch("screen_data.save_json") as save:
            result = screen_data.sync_closing_quotes(self.root, day, ["ZZ"], None, str,
                                                      (fixtures.feed_line(),))
            self.assertEqual(result, original)
            save.assert_not_called()

    def test_verified_first_file_survives_second_file_failure(self):
        folder = self.root / "sources"
        with tempfile.TemporaryDirectory() as tmp:
            incoming = save_events(Path(tmp), [("ZZXB", self.day, "2:1")], [("ZZXC", self.day, .5)])
            blobs = {k: (incoming / (k + ".parquet")).read_bytes() for k in screen_data.EVENT_FILES}
        hashes = {"US/" + k + ".parquet": hashlib.sha256(v).hexdigest() for k, v in blobs.items()}
        spec = dict(files={key: self.day for key in hashes}, hashes=hashes)
        requests = []

        def receive(label, url, **kwargs):
            if url.endswith("spec.json"):
                return json.dumps(spec).encode(), {}
            name = Path(url).stem
            requests.append(name)
            if len(requests) == 2:
                raise Unavailable("interrupted")
            return blobs[name], {}

        original = (folder / "events.json").read_bytes()
        with patch.object(Feeds, "get", side_effect=receive):
            provider = Feeds(threading.Event(), self.root)
            self.addCleanup(provider.close)
            with self.assertRaises(Unavailable):
                screen_data.sync_events(self.root, self.day, provider, final=True)
            self.assertEqual((folder / "events.json").read_bytes(), original)
            screen_data.sync_events(self.root, self.day, provider, final=True)
        self.assertEqual(requests, ["stock_split_events", "stock_dividend_events", "stock_dividend_events"])

    def test_listing_without_a_first_cap_does_not_delay_automatic_publication(self):
        self.snap.issues["s:IPO"] = SimpleNamespace(status="", sid="IPO", category="equity_candidate",
                                                    name="New Corp")
        self.stage(4, market="ready")
        with patch.object(Feeds, "get", return_value=(self.manifest(), {})) as get:
            first = self.run_service()
            self.assertFalse(first["preliminary"])
            self.assertEqual(first["history"]["missingDaily"], [])
            self.assertEqual(first["history"]["pendingListings"], [])
            self.assertNotIn("IPO", {r["symbol"] for r in first["rows"]})
            with store.connect(self.snap.dbfile, write=True) as db:
                with db:
                    db.execute("INSERT INTO checked VALUES(?, 's:IPO','quote','empty',1)", (self.day,))
            self.stage(4, market="ready", empty=["s:IPO"])
            released = self.run_service()
            self.assertFalse(released["preliminary"])
            self.assertEqual(released["history"]["missingDaily"], [])
            self.assertEqual(released["history"]["pendingListings"], [])
            self.assertEqual(first["samples"], released["samples"])
            self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
