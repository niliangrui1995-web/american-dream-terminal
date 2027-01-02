"""Price-only CTA holds in the formula evaluator and the independent replay."""
import csv
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import daily_store as store
from market_sessions import sessions
import point_in_time
import screen_inputs
import screener
from test_support import start_case
import test_screen_boundaries as fixtures
from test_screen_data import save_events
from verify_actions import write_csv
import verify_screen


class PriorCloseScreen(unittest.TestCase):
    def setUp(self):
        self.screen = start_case(self, fixtures.DatedEvidenceTests())
        self.key = "s:ZZXC"
        self.sid = self.screen.snap.items[self.key]["securityId"]
        self.days = self.screen.case.days

    def save(self, offset=-1, *, sid=None, **other):
        day = self.days[offset]
        proof = dict(securityId=sid or self.sid, symbol="ZZXC", previous=self.days[offset - 1],
                     volume="4000", last="183.7", line=12)
        self.screen.evidence(day, cta=dict(day=day, previous={self.key: proof}), **other)

    def without_source_bar(self):
        # Add three ordinary listings to keep the preview above 85% coverage.
        case, snap = self.screen.case, self.screen.snap
        day = self.days[-1]
        item = snap.items[self.key]
        item.update(last=self.days[-2], close=183.4, count=item["count"] - 1)
        with store.connect(snap.dbfile, write=True) as db:
            with db:
                db.execute("DELETE FROM bars WHERE day=? AND ticker=?", (day, self.key))
            for symbol in ("ZZXE", "ZZXF", "ZZXG"):
                key = "s:" + symbol
                first = case.days[0]
                new = dict(item, id=key, name=symbol, symbol=symbol, first=first, last=day,
                           count=2, close=11., securityId="id-" + symbol)
                snap.items[key] = new
                snap.issues[key] = SimpleNamespace(sid=new["securityId"], status="")
                store.append(db, first, [store.DailyBar(key, first, 11, 12, 10, 11, 4000, "test")], {key})
                store.append(db, day, [store.DailyBar(key, day, 11, 12, 10, 11, 4000, "test")], {key})
            snap.version = db.execute("SELECT max(seq) FROM bars").fetchone()[0]
        case.save_caps(day)
        self.save()

    def assume_cap_eligibility(self):
        """Exercise independent price/volume holds even with a valid cap signal."""
        self.enterContext(patch.object(screener.market_cap, "screen_data_source",
                                      side_effect=lambda snap, day, **kw: (
                                          {k: 5_000_000_000 for k in snap.items}, day, "Nasdaq")))

    def extend(self, n, *, skip_first=False):
        """Extend only this synthetic snapshot, optionally leaving two adjacent holes."""
        case, snap = self.screen.case, self.screen.snap
        after = self.days[-1]
        later = [d for d, _ in sessions(after, 2027) if d > after][:n]
        rows = []
        for key, item in snap.items.items():
            c = item["close"]
            days = later[1:] if skip_first and key == self.key else later
            rows.extend((key, d, c, c+1, c-1, c, 4000, "test") for d in days)
            if days:
                item.update(last=days[-1], count=item["count"] + len(days))
        with store.connect(snap.dbfile, write=True) as db:
            with db:
                db.executemany("INSERT INTO bars(ticker,day,open,high,low,close,volume,source) "
                               "VALUES(?,?,?,?,?,?,?,?)", rows)
            snap.version = db.execute("SELECT max(seq) FROM bars").fetchone()[0]
        day = later[-1]
        save_events(self.screen.root, end=day)
        case.save_caps(day)
        self.screen.ready(day)
        if skip_first:
            proof = dict(securityId=self.sid, symbol="ZZXC", previous=self.days[-2], volume="30", last="183.4", line=5)
            self.screen.evidence(later[0], cta=dict(day=later[0], previous={self.key: proof}))
        return later

    def test_no_current_cap_omits_the_missing_bar_without_holding_its_peers(self):
        self.without_source_bar()
        report = self.screen.case.run_case()
        self.assertFalse(report["preliminary"])
        self.assertNotIn("ZZXC", {r["symbol"] for r in report["rows"]})
        self.assertEqual(report["history"]["missingDaily"], [])
        self.assertEqual(report["total"], 6)

    def test_missing_bar_keeps_the_day_without_borrowing_the_previous_quote(self):
        self.without_source_bar()
        self.assume_cap_eligibility()
        self.screen.formula("现价:=C; 当量:=VOL; 前价:=REF(C,1); 现价>0;")
        report = self.screen.case.run_case()
        self.assertTrue(report["preliminary"])
        self.assertEqual(report["history"]["missingDaily"], ["ZZXC"])
        self.assertEqual(report["history"]["priorCloseOnly"], ["ZZXC"])
        row = report["rows"][2]
        self.assertEqual((row["status"], row["bars"], row["last"]), ("review", 279, self.days[-2]))
        self.assertEqual(row["values"], [None, None, 183.4, None])
        self.assertTrue(all(row[f"rps{n}"] is None for n in (50, 120, 250)))
        root = self.screen.root
        verify_screen.verify(self.screen.snap, root=root, source=self.screen.case.src, report=report)
        self.assertFalse(point_in_time.path(root).exists())
        for name in ("review.csv", "screen.csv"):
            with (root / "preview" / name).open(encoding="utf-8-sig", newline="") as f:
                record = next(r for r in csv.DictReader(f) if r["代码"] == "ZZXC")
            for field in ("收盘价", "成交股数", "现价", "当量", "技术公式输出"):
                self.assertEqual(record[field], "")
        with store.connect(self.screen.snap.dbfile) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM bars WHERE ticker=? AND day=?",
                                         (self.key, self.days[-1])).fetchone())
        row["values"][0] = 183.4
        with self.assertRaisesRegex(ValueError, "独立复算不一致"):
            verify_screen.verify(self.screen.snap, root=root, source=self.screen.case.src, report=report)

    def test_next_session_uses_the_exact_missing_position(self):
        self.without_source_bar()
        self.screen.advance()
        self.screen.formula("新价:=C; 前价:=REF(C,1); 前量:=REF(VOL,1); 旧价:=REF(C,2); 前价>0;")
        report = self.screen.case.run_case()
        self.assertFalse(report["preliminary"])
        row = report["rows"][2]
        self.assertEqual(row["status"], "review")
        self.assertEqual(row["values"][1:], [None, None, 183.4, None])
        self.assertIsNotNone(row["rps50"])
        self.assertEqual(report["history"]["missingDaily"], [])
        self.assertEqual(report["audit"]["checked"], 21)

    def test_two_consecutive_missing_days_are_two_slots_not_two_bars(self):
        self.without_source_bar()
        self.extend(1, skip_first=True)
        self.assume_cap_eligibility()
        self.screen.formula("今:=C; 昨:=REF(C,1); 昨量:=REF(VOL,1); 旧:=REF(C,2); 今>0;")
        report = self.screen.case.run_case()
        self.assertEqual(report["history"]["missingDaily"], ["ZZXC"])
        row = report["rows"][2]
        self.assertEqual(row["values"], [None, None, None, 183.4, None])
        self.assertEqual((row["bars"], row["tradedBars"]), (279, 279))
        self.screen.advance()
        self.screen.formula("昨:=REF(C,1); 之前:=REF(C,2); 旧:=REF(C,3); 之前>0;")
        row = self.screen.case.run_case()["rows"][2]
        self.assertEqual(row["values"], [None, None, 183.4, None])
        self.assertEqual(row["bars"], 280)

    def test_long_history_dynamic_windows_and_anchored_ranks_quarantine_only_dependencies(self):
        self.without_source_bar()
        self.extend(300)
        # Well beyond the separate 279-bar continuity gate. The 251st RPS50
        # observation includes the held start date even though its end is real.
        self.screen.formula("跨度:=IF(VOL>0,301,299); 旧价:=REF(C,跨度-1); 早价:=REF(C,跨度); "
                            "天数:=COUNT(C>0,跨度); 量峰:=HHV(VOL,301); 高点:=HHVBARS(H,301); "
                            "转折:=MDDTROUGHBARS(H,L,301); 强度:=EXTDATA_USER(3,0); "
                            "有效:=COUNT(强度>=0,251); 有效>0;", strict=False)
        report = self.screen.case.run_case()
        row = report["rows"][2]
        self.assertEqual(row["values"][:7], [301., None, 183.4, None, None, None, None])
        self.assertIsNotNone(row["rps50"])
        self.assertEqual(row["values"][-2:], [None, None])
        self.assertEqual(row["status"], "review")
        self.assertIn(self.days[-1], " ".join(row["issues"]))
        self.assertEqual(report["rows"][0]["status"], "pass")
        self.screen.formula("强度:=EXTDATA_USER(3,0); COUNT(强度>=0,250)>0 AND COUNT(C>0,300)=300 "
                            "AND IF(C>0,REF(C,301)>0,REF(C,300)>0);", strict=False)
        clear = self.screen.case.run_case()["rows"][2]
        self.assertEqual(clear["status"], "pass")

    def test_ex_dividend_reference_cannot_jump_over_a_missing_source_row(self):
        self.without_source_bar()
        self.screen.advance()
        day = self.screen.staged.day
        save_events(self.screen.root, cash=[("ZZXC", day, .5)], end=day)
        self.screen.ready(day)
        self.screen.formula("现价:=C; 旧价:=REF(C,1); 旧价>0;")
        row = self.screen.case.run_case()["rows"][2]
        self.assertEqual(row["continuityFrom"], day)
        self.assertEqual(row["status"], "review")
        self.assertIn("复权依赖 CTA", " ".join(row["issues"]))
        self.assertEqual(row["values"][1:], [None, None])
        self.assertTrue(all(row[f"rps{n}"] is None for n in (50, 120, 250)))

    def test_same_version_but_corrected_cta_requires_fresh_snapshot(self):
        self.without_source_bar()
        snap = self.screen.snap
        snap.asof = self.days[-1]
        item = snap.items[self.key]
        issue = snap.issues[self.key]
        issue.ticker, issue.start = self.key, item["first"]
        snap.prior_dates = {self.key: [snap.asof]}
        item["priorCloseDays"] = [snap.asof]
        self.screen.signature()
        self.save(sid="retired")
        with self.assertRaisesRegex(ValueError, "CTA .*重新载入"):
            self.screen.signature()

    def test_first_actual_bar_after_receipt_and_symbol_reuse(self):
        self.without_source_bar()
        self.screen.advance()
        item = self.screen.snap.items[self.key]
        item.update(first=item["last"], issueStart=self.days[-1], count=1)
        self.screen.formula("计数:=COUNT(C>0,2); 计数=1;", strict=False)
        self.assertNotIn("ZZXC", {r["symbol"] for r in self.screen.case.run_case()["rows"]})
        self.enterContext(patch.object(screener.screen_pool, "seasoned", return_value=True))
        self.assertEqual(self.screen.case.run_case()["rows"][2]["values"], [None, None])
        self.save(sid="retired")
        self.assertEqual(self.screen.case.run_case()["rows"][2]["values"], [1., 1.])

    def test_pending_name_check_with_same_sid_does_not_restore_a_carried_price(self):
        self.save()
        self.screen.snap.issues[self.key].status = "身份待核"
        self.screen.snap.items[self.key].update(identityIssue="身份待核", priorCloseDays=[self.days[-1]])
        self.screen.case.save_caps(self.days[-1])
        self.screen.formula("当价:=C; 当价>0;")
        self.assume_cap_eligibility()
        report = self.screen.result()
        self.assertEqual(report["history"]["priorCloseOnly"], ["ZZXC"])
        self.assertEqual(report["rows"][2]["values"], [None, None])

    def test_held_action_does_not_restore_the_last_bar_on_a_missing_day(self):
        self.without_source_bar()
        self.assume_cap_eligibility()
        write_csv(self.screen.root / "sources/review.csv", "symbol day reason severity first_safe_date",
                  [["ZZXC", self.days[-2], "待核", "hold", ""]])
        self.screen.formula("今:=C; 昨:=REF(C,1); 当量:=VOL; 今>0;")
        report = self.screen.case.run_case()
        self.assertEqual(report["rows"][2]["values"], [None]*4)
        verify_screen.verify(self.screen.snap, root=self.screen.root, source=self.screen.case.src, report=report)

    def test_zero_volume_tail_still_clears_all_outputs_after_a_gap(self):
        self.without_source_bar()
        self.screen.advance()
        day = self.screen.staged.day
        with store.connect(self.screen.snap.dbfile, write=True) as db:
            with db:
                db.execute("UPDATE bars SET volume=0,high=close,low=close WHERE ticker=? AND day=?", (self.key, day))
        self.screen.case.save_caps(day, volumes={self.key: 0})
        self.assume_cap_eligibility()
        self.screen.formula("今:=C; 昨:=REF(C,1); 前:=REF(C,2); 今>0;")
        report = self.screen.case.run_case()
        self.assertEqual(report["rows"][2]["values"], [None]*4)
        verify_screen.verify(self.screen.snap, root=self.screen.root, source=self.screen.case.src, report=report)

    def test_drawdown_and_dynamic_turning_point_modes_hold_the_same_missing_session(self):
        self.without_source_bar()
        self.screen.advance()
        self.screen.formula("峰:=MDDPEAKBARS(H,L,4); 谷:=MDDTROUGHBARS(H,L,4); "
                            "峰值:=IF(MDD(H,L,4)>0,REF(H,峰),0); 谷值:=IF(MDD(H,L,4)>0,REF(L,谷),0); "
                            "回撤:=MDD(H,L,4); 有效:=回撤<=0.5; 有效;")
        report = self.screen.case.run_case()
        self.assertEqual(report["rows"][2]["values"], [None]*7)
        changes = report["comparison"]["changes"].get("ZZXC", {})
        self.assertNotIn("columns", changes)
        self.assertEqual(changes.get("status", report["rows"][2]["status"]), "review")

    def test_same_day_only_holds_this_issues_prices_and_ranks(self):
        self.screen.formula("开值:=O; 高值:=H; 低值:=L; 收值:=C; 量值:=VOL; 收值>0;")
        self.save(sid="retired")
        clean = self.screen.result()
        self.assertEqual(clean["history"]["priorCloseOnly"], [])
        self.assertEqual(clean["rows"][2]["status"], "pass")
        self.save()
        report = self.screen.result()
        self.assertEqual(report["history"]["priorCloseOnly"], ["ZZXC"])
        row = report["rows"][2]
        self.assertEqual(row["status"], "review")
        self.assertEqual(row["values"], [None, None, None, None, 4000., None])
        for n in ("50", "120", "250"):
            self.assertIsNone(row["rps" + n])
            self.assertEqual(report["samples"][n], clean["samples"][n] - 1)
        self.assertEqual([r["rps50"] for r in report["rows"]], [0., 50., None, 100.])

    def test_rollover_preserves_the_bar_and_its_confirmed_volume(self):
        self.save()
        self.screen.advance()
        self.screen.formula("旧价:=REF(C,1); 旧量:=REF(VOL,1); 旧价>0;")
        row = self.screen.result()["rows"][2]
        self.assertEqual(row["values"], [None, 4000., None])
        self.assertEqual(row["status"], "review")
        self.assertIsNotNone(row["rps50"])
        self.screen.formula("REF(VOL,1)>0;")
        self.assertEqual(self.screen.result()["rows"][2]["status"], "pass")

    def test_conflict_fields_are_bound_to_their_own_issue(self):
        self.screen.formula("REF(VOL,1)>0;")
        self.save(-2, conflicts={self.key: "成交量不符"}, conflictIds={self.key: "retired"},
                  conflictFields={self.key: ["v"]}, zeroPending={self.key: {"securityId": "retired"}})
        self.assertEqual(self.screen.result()["rows"][2]["status"], "pass")
        # Old records carry a reason but no separate conflictFields.
        self.save(-2, conflicts={self.key: "日文件与本地成交量不符"}, conflictIds={self.key: self.sid},
                  zeroPending={self.key: {"securityId": "retired"}})
        self.assertEqual(self.screen.result()["rows"][2]["status"], "review")
        self.save(-2, sid="retired", conflicts={self.key: "成交量不符"}, conflictIds={self.key: self.sid},
                  zeroPending={self.key: {"securityId": "retired"}})
        masks = list(screen_inputs._dated_reviews(self.screen.snap, self.days[-1], {}))
        self.assertEqual(masks[0][3], screen_inputs.FIELDS["v"])

    def test_only_the_rank_anchored_on_an_earlier_close_is_unavailable(self):
        self.screen.formula("C>0;")
        for n in (50, 120, 250):
            self.save(-n-1)
            report = self.screen.result()
            row = report["rows"][2]
            self.assertEqual(row["status"], "pass")
            for window in (50, 120, 250):
                self.assertEqual(row["rps" + str(window)] is None, window == n)
            self.screen.evidence(self.days[-n-1])

    def test_csv_hides_stale_fields_only_for_unresolved_non_cta_gaps(self):
        self.without_source_bar()
        self.assume_cap_eligibility()
        self.screen.evidence(self.days[-1])  # Ordinary missing day, without a CTA receipt.
        self.screen.formula("旧价:=REF(C,1); 旧价>0;")
        report = self.screen.case.run_case()
        self.assertTrue(report["preliminary"])
        self.assertEqual(report["history"]["priorCloseOnly"], [])
        self.assertEqual(report["history"]["missingDaily"], ["ZZXC"])
        row = report["rows"][2]
        self.assertEqual((row["last"], row["close"], row["volume"]), (self.days[-2], 183.4, 4000.))
        output = self.screen.root / "preview"

        def record(name):
            with (output / name).open(encoding="utf-8-sig", newline="") as f:
                return next(r for r in csv.DictReader(f) if r["代码"] == "ZZXC")

        for name in ("screen.csv", "review.csv"):
            entry = record(name)
            self.assertEqual((entry["收盘价"], entry["成交股数"]), ("", ""))
            self.assertEqual(entry["末日"], row["last"])
            self.assertEqual(entry["旧价"], str(row["values"][0]))
        verify_screen.verify_exports(output, report)
        # A confirmed non-trading session retains the original export policy.
        confirmed = dict(report, history=dict(report["history"], missingDaily=[]))
        screener.exports(output, confirmed, [])
        verify_screen.verify_exports(output, confirmed)
        entry = record("screen.csv")
        self.assertEqual((float(entry["收盘价"]), float(entry["成交股数"])), (183.4, 4000.))
        with self.assertRaisesRegex(ValueError, "收盘价"):
            verify_screen.verify_exports(output, report)

    def test_csv_never_labels_an_earlier_price_or_volume_as_todays(self):
        self.save()
        report = self.screen.result()
        row = report["rows"][2]
        self.assertEqual(row["symbol"], "ZZXC")
        root = self.screen.root
        for expected_volume in (4000, None):
            if not expected_volume:
                row["last"] = self.days[-2]
                screener.exports(root, report, [])
            verify_screen.verify_exports(root, report)
            for name in ("screen.csv", "review.csv"):
                with (root / name).open(encoding="utf-8-sig", newline="") as f:
                    record = next(r for r in csv.DictReader(f) if r["代码"] == "ZZXC")
                self.assertEqual(record["收盘价"], "")
                if expected_volume:
                    self.assertEqual(float(record["成交股数"]), expected_volume)
                else:
                    self.assertEqual(record["成交股数"], "")
