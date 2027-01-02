"""Confirmed trading without a source bar must not compress the formula timeline."""
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_review
import daily_store as store
import point_in_time
from screen_data import save_json
import screener
import session_evidence
from test_support import start_case
import test_cta_screen as fixtures
from test_screen_data import save_events
import verify_screen


class MissingTradeScreen(unittest.TestCase):
    def setUp(self):
        self.fixture = f = start_case(self, fixtures.PriorCloseScreen())
        self.screen = s = f.screen
        self.snap, self.key, self.sid = s.snap, f.key, f.sid
        self.item = self.snap.items[self.key]
        # Leave one post-baseline date without a source bar. Replace the
        # fixture's CTA receipt with an ordinary, identity-bound positive print.
        self.gap = f.extend(1, skip_first=True)[0]
        s.evidence(self.gap)
        f.days = [*f.days, self.gap]
        self.archive = s.root / "closing_quotes" / (self.gap + ".json")
        self.print = dict(asof=self.gap, source="tencent_us", price=183.8, volume=77,
                          time=self.gap + " 16:00:01", securityId=self.sid)
        save_json(self.archive, {"ZZXC": self.print})
        self.assertIn(self.key, session_evidence.dated_prints(s.root, self.gap, self.snap.issues, {self.key}))

    def publish_dates(self, days):
        # Mirror the snapshot boundary. The screen must independently detect
        # an evidence change even if neither the bar count nor the SID changed.
        mapping = {self.key: list(days)} if days else {}
        self.snap.missing_trade_dates = mapping
        self.snap._missing_trade_dates = Mock(return_value={k: list(v) for k, v in mapping.items()})
        self.snap.prior_revision = close_review.evidence_digest(mapping) if mapping else ""
        if days:
            self.item["missingTradeDays"] = list(days)
        else:
            self.item.pop("missingTradeDays", None)

    def advance(self, count=1, *, adjacent_cta=False):
        later = self.fixture.extend(count, skip_first=adjacent_cta)
        self.snap.asof = later[-1]
        self.publish_dates([self.gap])
        return later

    def test_prior_price_and_volume_are_unknown_and_replayed_independently(self):
        self.advance()
        self.screen.formula("现价:=C; 前价:=REF(C,1); 前量:=REF(VOL,1); 旧价:=REF(C,2); 前价>0;")
        report = self.screen.case.run_case()
        row = report["rows"][2]
        self.assertFalse(report["preliminary"])
        self.assertEqual((report["history"]["priorCloseOnly"], report["history"]["missingDaily"]), ([], []))
        self.assertEqual((row["bars"], row["tradedBars"], row["status"]), (281, 281, "review"))
        self.assertEqual(row["values"], [183.7, None, None, 183.7, None])
        self.assertIn(self.gap, " ".join(row["issues"]))
        self.assertNotIn("CTA", str(row))
        self.assertIsNotNone(row["rps50"])  # Both endpoints are real.
        row["values"][1] = 183.7
        with self.assertRaisesRegex(ValueError, "ZZXC .*独立复算"):
            verify_screen.verify(self.snap, root=self.screen.root, source=self.screen.case.src, report=report)

    def test_long_windows_and_historical_rank_anchor_beyond_recent_gap_gate(self):
        self.advance(300)
        self.screen.formula("跨度:=IF(VOL>0,300,1); 昨价:=REF(C,跨度); 旧价:=REF(C,301); "
                            "天数:=COUNT(C>0,301); 峰值:=HHV(H,301); 强度:=EXTDATA_USER(3,0); "
                            "有效:=COUNT(强度>=0,251); 昨价>0;", strict=False)
        report = self.screen.case.run_case()
        row = report["rows"][2]
        self.assertEqual(row["values"][:5], [300., None, 183.7, None, None])
        self.assertEqual(row["values"][-2:], [None, None])
        self.assertEqual(row["status"], "review")
        self.assertEqual(report["rows"][0]["status"], "pass")
        self.screen.formula("强度:=EXTDATA_USER(3,0); COUNT(强度>=0,250)>0 AND COUNT(C>0,300)=300 "
                            "AND REF(C,301)>0;", strict=False)
        self.assertEqual(self.screen.case.run_case()["rows"][2]["status"], "pass")

    def test_cash_step_cannot_consume_a_stale_reference(self):
        day = self.advance()[0]
        save_events(self.screen.root, cash=[("ZZXC", day, .5)], end=day)
        self.screen.ready(day)
        self.screen.formula("现价:=C; 前价:=REF(C,1); 前价>0;")
        row = self.screen.case.run_case()["rows"][2]
        self.assertEqual(row["continuityFrom"], day)
        self.assertEqual(row["values"], [183.7, None, None])
        self.assertEqual(row["status"], "review")
        self.assertNotIn("CTA", str(row))
        self.assertTrue(all(row[f"rps{n}"] is None for n in (50, 120, 250)))

    def test_late_evidence_blocks_only_archived_ranks_crossing_the_ex_date(self):
        # Archive one rank on the ex-date and another exactly 50 sessions
        # later. Only the first return used the invalid dividend reference.
        self.archive.unlink()
        s = self.screen
        s.formula("C>0;", strict=False)
        for offset in (1, 50):
            day = self.advance(offset)[-1]
            if offset == 1:
                ex_date = day
            self.fixture.days.append(day)
            self.publish_dates([])
            save_events(s.root, cash=[("ZZXC", ex_date, .5)], end=day)
            s.ready(day)
            stamp = point_in_time.end_of(day) - 100
            timer = SimpleNamespace(time=lambda stamp=stamp: stamp, gmtime=time.gmtime, strftime=time.strftime)
            with patch.object(screener, "time", timer):
                past = s.case.run_case()
            self.assertIsNotNone(past["rows"][2]["rps50"])
        save_json(self.archive, {"ZZXC": self.print})
        day = self.advance(250)[-1]
        save_events(s.root, cash=[("ZZXC", ex_date, .5)], end=day)
        s.ready(day)
        s.formula("强度:=EXTDATA_USER(3,0); 跨除息:=REF(强度,300); 同侧:=REF(强度,250); 跨除息>=0;", strict=False)
        report = s.case.run_case()
        self.assertEqual(report["history"]["priorDays"], 2)
        row = report["rows"][2]
        self.assertEqual(row["values"][1:], [None, past["rows"][2]["rps50"] * 10, None])
        self.assertEqual(row["status"], "review")
        row["values"][1] = 667.
        with self.assertRaisesRegex(ValueError, "ZZXC .*独立复算"):
            verify_screen.verify(self.snap, root=s.root, source=s.case.src, report=report)

    def test_consecutive_different_receipts_each_hold_one_position(self):
        cta, _ = self.advance(2, adjacent_cta=True)
        self.screen.formula("昨:=REF(C,1); 之前:=REF(VOL,2); 旧:=REF(C,3); 之前>0;")
        row = self.screen.case.run_case()["rows"][2]
        self.assertEqual(row["values"], [None, None, 183.7, None])
        self.assertIn(self.gap, " ".join(row["issues"]))
        self.assertIn(cta, " ".join(row["issues"]))
        self.assertEqual(row["bars"], 281)

    def test_positive_missing_today_and_yesterday_have_separate_positions(self):
        f = self.fixture
        day = f.extend(1)[0]
        f.days = [*f.days, day]
        f.without_source_bar()
        self.snap.asof = day
        self.item.update(last=self.screen.case.days[-1], close=183.7)
        self.screen.evidence(day)
        self.publish_dates([self.gap])
        self.screen.case.save_caps(day)
        f.assume_cap_eligibility()
        path = self.screen.root / "closing_quotes" / (day + ".json")
        record = dict(self.print, asof=day, time=day+" 16:00:01")
        save_json(path, {"ZZXC": record})
        self.screen.formula("现价:=C; 昨价:=REF(C,1); 昨量:=REF(VOL,1); 旧价:=REF(C,2); 昨价>0;")
        report = self.screen.case.run_case()
        row = report["rows"][2]
        self.assertEqual(report["history"]["missingDaily"], ["ZZXC"])
        self.assertEqual(report["history"]["priorCloseOnly"], [])
        self.assertEqual(row["values"], [None, None, None, 183.7, None])
        self.assertEqual(row["status"], "review")
        self.assertEqual(row["last"], self.screen.case.days[-1])
        self.assertIn(day, " ".join(row["issues"]))
        verify_screen.verify(self.snap, root=self.screen.root, source=self.screen.case.src, report=report)
        row["values"][1] = 183.7
        with self.assertRaisesRegex(ValueError, "独立复算"):
            verify_screen.verify(self.snap, root=self.screen.root, source=self.screen.case.src, report=report)
        # Do not reserve an extra trading session from an unrelated issuer.
        save_json(path, {"ZZXC": dict(record, securityId="previous")})
        row = self.screen.case.run_case()["rows"][2]
        self.assertEqual(row["values"][1:3], [183.7, 4000.])

    def test_only_the_missing_rank_endpoint_is_excluded(self):
        self.advance(50)
        self.screen.formula("C>0;")
        row = self.screen.case.run_case()["rows"][2]
        self.assertIsNone(row["rps50"])
        self.assertIsNotNone(row["rps120"])
        self.assertIsNotNone(row["rps250"])

    def test_stale_snapshot_and_correction_do_not_retain_a_phantom_gap(self):
        self.advance()
        before = self.screen.signature()
        self.snap._missing_trade_dates.return_value = {}
        with self.assertRaisesRegex(ValueError, "重新载入"):
            self.screen.signature()
        self.snap._missing_trade_dates.return_value = self.snap.missing_trade_dates
        self.item.pop("missingTradeDays")
        with self.assertRaisesRegex(ValueError, "重新载入"):
            self.screen.signature()
        self.publish_dates([])
        self.assertNotEqual(before, self.screen.signature())
        save_json(self.archive, {"ZZXC": dict(self.print, securityId="old-issue")})
        self.screen.formula("前价:=REF(C,1); 旧价:=REF(C,2); 前价>0;")
        self.assertEqual(self.screen.case.run_case()["rows"][2]["values"], [183.7, 183.4, 1.])
        save_json(self.archive, {"ZZXC": self.print})
        with store.connect(self.snap.dbfile, write=True) as db:
            bar = store.DailyBar(self.key, self.gap, 183., 184., 182., 183.8, 77, "test")
            self.assertEqual(store.append(db, self.gap, [bar], {self.key}), 1)
            self.snap.version = db.execute("SELECT max(seq) FROM bars").fetchone()[0]
        self.item["count"] += 1
        self.screen.case.save_caps(self.snap.asof)
        row = self.screen.case.run_case()["rows"][2]
        self.assertEqual(row["values"], [183.8, 183.7, 1.])
        self.assertEqual(row["status"], "pass")
        self.publish_dates([self.gap])
        with self.assertRaisesRegex(ValueError, "ZZXC .*已有日线"):
            self.screen.case.run_case()
