"""Price-only CTA holds in the formula evaluator and the independent replay."""
import csv
import unittest

import screen_inputs
import screener
import test_screen_boundaries as fixtures
import verify_screen


class PriorCloseScreen(unittest.TestCase):
    def setUp(self):
        self.screen = fixtures.DatedEvidenceTests()
        self.addCleanup(self.screen.doCleanups)
        self.screen.setUp()
        self.key = "s:ZZXC"
        self.sid = self.screen.snap.items[self.key]["securityId"]
        self.days = self.screen.case.days

    def save(self, offset=-1, *, sid=None, **other):
        day = self.days[offset]
        proof = dict(securityId=sid or self.sid, symbol="ZZXC", previous=self.days[offset - 1],
                     volume="4000", last="183.7", line=12)
        self.screen.evidence(day, cta=dict(day=day, previous={self.key: proof}), **other)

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
