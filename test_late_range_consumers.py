"""Reconcile a late trading range and share count through the overnight review."""
import csv
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_review
import cloud_blocks
import daily_store as store
from daily_update import DailyUpdater, SessionPlan
import market_cap
from market_sessions import session_close
from market_snapshot import Snapshot
from price_basis import QuoteBasis
from read_daily import bars
import screen_data
import screen_inputs
import screener
from test_support import start_case
import test_missing_trade_dates as gaps
from test_screen_data import feed_line, save_events
import test_screener as screens
from test_updates import NEXT
import test_volume_review as fixtures
import volume_review


class LateRangeConsumers(unittest.TestCase):
    def overnight(self, owner, db, ref, feed):
        close = session_close(ref.day)
        now = close + timedelta(hours=9)
        plan = SessionPlan(owner, db, ref.day, close, now, None, checkpoint=True)
        plan.references = [ref]
        review = {"step": 2}
        owner.review_day(db, ref.day, 3, review, int(now.timestamp()), True, plan, feed, live=True)
        self.assertEqual(review["volumeConfirmed"], 1)
        self.assertNotIn(ref.ticker, review["conflicts"])
        self.assertNotIn(ref.ticker, owner.gaps(db, ref.day))
        self.assertEqual(feed.get.call_count, 1)
        return plan, review

    def test_project_price_and_volume_together_without_rewriting_the_source(self):
        f = start_case(self, fixtures.VolumeReviewTests())
        ref = replace(f.ref, low=8.95, volume=10050)
        f.feed.get.return_value = (fixtures.observation(10050, **{"1": "Apple Inc.", "34": "8.95"}), {})
        plan, review = self.overnight(f.owner, f.db, ref, f.feed)
        updated = f.snap.refreshed()
        self.assertEqual(updated.version, f.snap.version)
        self.assertEqual((f.snap.volume_revision, updated.volume_revision), (0, 1))
        with self.assertRaises(ValueError):
            screen_inputs.check_cutoff(f.snap)
        screen_inputs.check_cutoff(updated)
        self.assertEqual(cloud_blocks.history_keys(updated), cloud_blocks.history_keys(f.snap))
        original = (10, 12, 9, 11, 10000)
        corrected = (10, 12, 8.95, 11, 10050)
        stored = f.db.execute("SELECT open,high,low,close,volume FROM bars WHERE ticker=? AND day=?",
                              (f.key, NEXT)).fetchone()
        self.assertEqual(tuple(stored), original)
        self.assertEqual(close_review.local_day(f.owner, f.db, NEXT)[f.key][:5], corrected)
        for snap, expected in ((updated, corrected), (f.snap, original)):
            # Read both snapshots for the first time after the proof exists.
            with self.subTest(revision=snap.volume_revision):
                payload = json.loads(snap.bars(f.key)[0])
                self.assertEqual(payload["volumeRevision"], snap.volume_revision)
                self.assertEqual(tuple(payload["rows"][-1][1:6]), expected)
                rows = {key: old + new for key, old, new in cloud_blocks.histories(snap)}
                self.assertEqual(tuple(rows[f.key][-1][1:6]), expected)
                x = screen_inputs.market_rows(snap, {"AAPL": snap.items[f.key]}, f.price)
                self.assertEqual(tuple(x[k][-1] for k in "ohlcv"), expected)
                self.assertEqual(market_cap.daily_observations(snap, NEXT)[f.key][:2], expected[3:])
                quotes = volume_review.confirmed_quotes(snap, NEXT, {"AAPL": f.quote})
                self.assertEqual(quotes["AAPL"]["volume"], expected[-1])
        self.assertEqual(f.quote["volume"], 10000)
        other = {f.key: replace(f.book[f.key], sid="previous-issuer")}
        self.assertEqual(store.read_rows(f.key, path=f.path, book=other)[-1][1:6], original)

        home = f.root / "screening"
        home.mkdir(exist_ok=True)
        save_events(home, end=NEXT)
        for mode in ("source", "forward", "backward"):
            columns, data = bars("AAPL", dbfile=f.path, data_dir=f.root, basis=mode)
            last = dict(zip(columns, data[-1], strict=True))
            self.assertEqual(tuple(last[k] for k in ("open", "high", "low", "close", "volume")), corrected)

        # The final check must not fetch again or create a second revision.
        stamp = int((session_close(NEXT) + timedelta(hours=16)).timestamp())
        f.owner.review_day(f.db, NEXT, 4, review, stamp, False, plan, f.feed, live=True)
        self.assertEqual((f.feed.get.call_count, store.volume_version(f.db)), (1, 1))
        path = home / "sources/events.json"
        screen_data.save_json(path, dict(screen_data.read_json(path), finalCheck=NEXT))
        screen_data.save_json(home / "closing_quotes" / (NEXT + ".json"), {"AAPL": f.quote})
        screen_data.save_json(home / "strategy.json", dict(history=2, requireAll=True))
        (home / "strategy.tdx").write_text("高位:=H; 低位:=L; 股数:=VOL; 低位<8.96 AND 股数>10025;", encoding="utf-8")
        caps = SimpleNamespace(snapshot=updated, items={f.key: updated.items[f.key]})
        screens.OfflineTests.save_caps(caps, NEXT, volumes={f.key: 10050})
        # The compact fixture only contains the two sessions needed for this range repair.
        with patch.object(screener.screen_pool, "seasoned", return_value=True):
            report = screener.execute(updated, root=home, source=f.price, online=False, progress=str)
        self.assertFalse(report["preliminary"])
        self.assertEqual(report["rows"][0]["values"], [12., 8.95, 10050., 1.])
        self.assertEqual(report["rows"][0]["status"], "pass")
        self.assertGreater(report["audit"]["checked"], 0)
        for name in ("screen.csv", "selected.csv"):
            with (home / name).open(encoding="utf-8-sig", newline="") as stream:
                row = next(r for r in csv.DictReader(stream) if r["代码"] == "AAPL")
                self.assertEqual([float(row[k]) for k in ("高位", "低位", "股数", "成交股数")],
                                 [12., 8.95, 10050., 10050.])

    def test_a_higher_high_can_arrive_with_or_without_a_lower_low(self):
        for low in (9., 8.95):
            with self.subTest(low=low):
                f = start_case(self, fixtures.VolumeReviewTests())
                ref = replace(f.ref, high=12.05, low=low, volume=10050)
                f.feed.get.return_value = (fixtures.observation(10050, **{"1": "Apple Inc.", "33": "12.05",
                                                                        "34": str(low)}), {})
                self.overnight(f.owner, f.db, ref, f.feed)
                updated = f.snap.refreshed()
                x = screen_inputs.market_rows(updated, {"AAPL": updated.items[f.key]}, f.price)
                self.assertEqual(tuple(x[k][-1] for k in "ohlcv"), (10, 12.05, low, 11, 10050))
                self.assertEqual(json.loads(f.snap.bars(f.key)[0])["rows"][-1][1:6], [10, 12, 9, 11, 10000])

    def test_late_december_30_range_does_not_fill_december_29(self):
        f = start_case(self, gaps.MissingTradeDates())
        key, day = gaps.KEY, gaps.WED
        f.archive()
        f.archive(day, price=18.25, volume=1207)
        f.append(day, 12.10, "s:AAPL")
        # Adapt the synthetic first print before taking either snapshot.
        with f.db:
            f.db.execute("UPDATE bars SET open=18.63,high=18.63,source='tencent_close' WHERE ticker=? AND day=?",
                         (key, day))
        old = Snapshot(f.path, data_dir=f.root)
        feed = Mock(cache=f.root, blocked=set())
        body = feed_line(**{"0": 'v_usTCBS="200', "1": f.listings[key]["name"], "2": "TCBS.OQ",
                            "3": "18.25", "5": "18.63", "6": "1262", "30": day + " 16:05:05",
                            "33": "18.63", "34": "18.15", "36": "1262"})
        feed.get.return_value = (body, {})
        ref = store.DailyBar(key, day, 18.63, 18.63, 18.15, 18.25, 1262, "marketparquet")
        self.overnight(DailyUpdater(old, lambda: None), f.db, ref, feed)
        updated = old.refreshed()
        save_events(f.home, end=day)
        basis = QuoteBasis(f.home)
        for snap, low, volume in ((old, 18.25, 1207), (updated, 18.15, 1262)):
            self.assertEqual(snap.missing_trade_dates, {key: [gaps.TUE]})
            self.assertEqual(basis.quotes(snap)["quotes"][key][:4], [day, 18.25, None, None])
            rows = json.loads(snap.bars(key)[0])["rows"]
            self.assertEqual([r[0] for r in rows], [gaps.MON, day])
            self.assertEqual(rows[-1][3:6], [low, 18.25, volume])
        screen_data.save_json(f.home / "strategy.json", dict(history=2, requireAll=True))
        (f.home / "strategy.tdx").write_text(
            "今低:=L; 今量:=VOL; 前收:=REF(C,1); 前量:=REF(VOL,1); 旧价:=REF(C,2); 前收>0;", encoding="utf-8")
        with patch.object(market_cap, "screen_data_source", return_value=({key: 5_000_000_000}, day, "Nasdaq")), \
                patch.object(screener.screen_pool, "seasoned", return_value=True):
            report = screener.execute(updated, root=f.home, source=updated.files["s"][0], online=False, progress=str)
        row = next(r for r in report["rows"] if r["symbol"] == "TCBS")
        self.assertEqual((row["status"], row["bars"]), ("review", 2))
        self.assertEqual(row["values"], [18.15, 1262., None, None, 18.21, None])
        self.assertIn(gaps.TUE, " ".join(row["issues"]))
        self.assertNotIn("TCBS", report["history"]["missingDaily"])
