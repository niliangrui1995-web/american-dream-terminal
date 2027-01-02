"""Only proved absences may complete a trading universe without a first bar."""

from contextlib import closing
from datetime import date, timedelta
from email.utils import format_datetime
import json
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb

import daily_store as store
from market_sessions import session_close
import point_in_time as history
import screen_data
import screener
import security_master as ids
import session_evidence
from test_support import start_case
import test_screen_boundaries as fixtures
from test_session_evidence import rss


class PresumptionTests(unittest.TestCase):
    def setUp(self):
        self.f = f = start_case(self, fixtures.DatedEvidenceTests())
        self.day = f.case.day
        self.stamp = int(session_close(self.day).timestamp()) + 3600
        self.key = "s:IPO"
        self.issue = ids.make_issue(self.key, dict(name="Crystal Corp", category="equity_candidate",
                                                   exchange_code="Q"), start=self.day)
        self.db = self.enterContext(store.connect(f.snap.dbfile, write=True))
        f.formula("C>0;")

    def receipt(self, source, result, *, key=None, day=None, retry=1):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,?,?,?)",
                            (day or self.day, key or self.key, source, result, retry))

    def no_sale(self):
        self.f.snap.issues[self.key] = self.issue
        self.receipt("quote", "empty")
        self.receipt("quote_sid", self.issue.sid)

    def market_gaps(self):
        snap, root = self.f.snap, self.f.root
        return history.membership_gaps(snap, self.day, screen_data.stocks(snap, root),
                                       pending=history.unrepresented(snap, root), root=root)

    def publish_full_market(self, report):
        # Legacy archives covered even pre-trade listings. Verify those
        # safeguards separately from today's cap-qualified editions.
        snap, root = self.f.snap, self.f.root
        legacy = dict(report, signature="legacy:" + report["signature"],
                      meta=dict(report["meta"], capUniverse=False),
                      history=dict(report["history"], pendingListings=["IPO"]))
        return history.publish(root, snap, screen_data.stocks(snap, root), {}, legacy)

    def test_bound_absence_keeps_the_traded_pool_and_next_day_ranks(self):
        self.no_sale()
        clock = SimpleNamespace(time=lambda: self.stamp, gmtime=time.gmtime, strftime=time.strftime)
        with patch.object(screener, "time", clock):
            first = self.f.result()
        self.assertTrue(first["history"]["membershipVerified"])
        self.assertEqual(first["history"]["pendingListings"], [])
        self.assertEqual(self.market_gaps(), [])
        self.assertEqual(first["history"]["missingDaily"], [])
        self.assertTrue(history.archived(self.f.root, first))
        self.assertIsNone(history.replay(self.f.root, self.day, known_at=self.stamp-1))
        replay = history.replay(self.f.root, self.day, known_at=self.stamp)
        self.assertEqual([(r["symbol"], r["status"], r["rps50"]) for r in replay["rows"]],
                         [(r["symbol"], r["status"], r["rps50"]) for r in first["rows"]])
        self.assertNotIn("IPO", {r["symbol"] for r in replay["rows"]})
        self.assertFalse(store.read_rows(self.key, path=self.f.snap.dbfile))
        self.f.snap.issues.pop(self.key)
        self.f.advance()
        next_report = self.f.result()
        self.assertTrue(next_report["review"]["comparable"])
        self.assertEqual(next_report["history"]["priorDays"], 1)

    def test_bound_exchange_halt_and_later_contradiction(self):
        self.f.snap.issues[self.key] = self.issue
        at = session_close(self.day) + timedelta(minutes=40)
        message = rss(symbol="IPO", IssueName=self.issue.name, HaltTime="08:15:00",
                      HaltDate=date.fromisoformat(self.day).strftime("%m/%d/%Y"))
        message = message.replace(b"Tue, 29 Dec 2026 13:34:59 GMT", format_datetime(at).encode())
        proof = session_evidence.parse_halts(message, self.day, at.timestamp(), deletions=False)[self.key]

        def record(sid, **changes):
            data = json.dumps({"proofs": {self.key: dict(proof, sid=sid, **changes)}})
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", ("halts:"+self.day, data))

        record("previous-issuer")
        self.assertEqual(self.market_gaps(), ["IPO"])
        # An old on-disk proof may have been usable for display, but cannot
        # establish a new archived cross-section without the original evidence.
        record(self.issue.sid, sha256="")
        incomplete = self.f.case.run_case()
        self.assertTrue(incomplete["history"]["membershipVerified"])
        self.assertFalse(self.publish_full_market(incomplete)["membershipVerified"])
        record(self.issue.sid)
        self.assertNotEqual(incomplete["signature"], self.f.signature())
        published = self.f.result()
        self.assertTrue(published["history"]["membershipVerified"])
        self.assertTrue(self.publish_full_market(published)["membershipVerified"])
        self.receipt("quote_positive", self.issue.sid)
        self.assertNotEqual(published["signature"], self.f.signature())
        self.assertEqual(self.market_gaps(), ["IPO"])
        self.assertEqual(self.f.result()["history"]["missingDaily"], [])

    def test_no_proof_other_day_wrong_security_and_unpaired_receipt(self):
        self.f.snap.issues[self.key] = self.issue
        self.receipt("quote", "empty", day=self.f.case.days[-2])
        self.receipt("quote_sid", self.issue.sid, day=self.f.case.days[-2])
        self.f.evidence(self.day, empty=[self.key])
        for state in ("absent", "wrong_sid", "different_retry", "invalid"):
            with self.subTest(state=state):
                if state != "absent":
                    self.receipt("quote", "empty")
                    self.receipt("quote_sid", "former" if state == "wrong_sid" else self.issue.sid,
                                 retry=2 if state == "different_retry" else 1)
                if state == "invalid":
                    self.receipt("quote", "mismatch")
                report = self.f.case.run_case()
                self.assertEqual(self.market_gaps(), ["IPO"])
                self.assertFalse(report["preliminary"])
                self.assertEqual(report["history"]["missingDaily"], [])
                self.assertTrue(history.archived(self.f.root, report))

    def test_legacy_unbound_empty_does_not_create_or_upgrade_a_rank_edition(self):
        self.f.snap.issues[self.key] = self.issue
        self.receipt("quote", "empty")
        first = self.f.result()
        old = self.publish_full_market(first)
        self.assertFalse(old["membershipVerified"])
        self.assertEqual(history.replay(self.f.root, self.day, known_at=2**40)["id"],
                         first["history"]["edition"])
        self.no_sale()
        published = self.publish_full_market(self.f.result())
        self.assertTrue(published["membershipVerified"])
        self.assertNotEqual(old["edition"], published["edition"])
        with closing(history.read(self.f.root)) as db:
            self.assertEqual(db.execute("SELECT directory_day FROM editions WHERE id=?",
                                        (old["edition"],)).fetchone(), ("",))

    def test_retained_positive_edition_invalidates_only_the_right_absence(self):
        self.no_sale()
        report = self.f.result()
        self.receipt("quote_positive", "former")
        self.receipt("history_close", json.dumps(["former", self.stamp, [15, 1]]))
        self.assertEqual(report["signature"], self.f.signature())
        self.receipt("history_close", json.dumps([self.issue.sid, self.stamp, [15, 1]]))
        self.assertNotEqual(report["signature"], self.f.signature())
        self.assertEqual(self.market_gaps(), ["IPO"])
        self.assertFalse(self.f.case.run_case()["preliminary"])
        self.assertTrue(history.archived(self.f.root, report))
        with self.assertRaises(ValueError):
            self.publish_full_market(report)

    def test_positive_dated_close_vetoes_no_sale_for_unlisted_stock(self):
        self.no_sale()
        self.f.case.quotes["IPO"] = dict(asof=self.day, time=self.day+" 16:02:00", source="tencent_us",
                                          price=15, volume=1, securityId=self.issue.sid)
        screen_data.save_json(self.f.root / "closing_quotes" / (self.day+".json"), self.f.case.quotes)
        self.assertEqual(self.market_gaps(), ["IPO"])
        self.assertEqual(self.f.result()["history"]["missingDaily"], [])

    def test_warning_alone_does_not_block_cumulative_count(self):
        f = self.f
        f.formula("COUNT(C>0,0)>0;")
        flag = f.root / "sources/event_review.csv"
        for severity, expected in (("warn", "pass"), ("review", "review")):
            with self.subTest(severity=severity):
                flag.write_text(f"symbol,day,severity,reason\nZZXC,{f.case.days[0]},{severity},check\n",
                                encoding="utf8")
                row = f.result()["rows"][2]
                self.assertEqual(row["status"], expected)
                self.assertIn("check", " ".join(row["notes"]))
                self.assertTrue(row["cumulativeCount"])

    def test_a_real_action_break_still_blocks_rank_intervals_that_cross_it(self):
        f = self.f
        flag = f.root / "sources/event_review.csv"
        for distance, expected in ((2, "review"), (150, "pass")):
            with self.subTest(distance=distance):
                flag.write_text("symbol,day,severity,reason\nZZXC," + f.case.days[-distance] +
                                ",review,check\n", encoding="utf8")
                row = f.result()["rows"][2]
                self.assertEqual(row["status"], expected)
                self.assertIsNone(row["rps250"])
                self.assertEqual(row["rps120"] is None, distance == 2)
                self.assertEqual(row["rps50"] is None, distance == 2)

    def test_only_the_configured_window_demands_contiguous_positive_bars(self):
        f = self.f
        with duckdb.connect() as db:
            db.execute("""CREATE TEMP TABLE shorter AS SELECT * FROM read_parquet(?)
                          WHERE NOT (symbol='ZZXC' AND date_et=?)""", [str(f.case.src), f.case.days[-202]])
            db.execute("COPY shorter TO ? (FORMAT PARQUET)", [str(f.case.src)])
        f.snap.items["s:ZZXC"]["count"] -= 1
        f.case.save_caps(self.day)
        short = f.result()
        # A zero in ZZXB and a missing bar in ZZXC are both outside the two-bar rule.
        self.assertEqual([r["status"] for r in short["rows"]], ["pass"] * 4)
        self.assertEqual(short["samples"], {"50": 4, "120": 4, "250": 3})
        screen_data.save_json(f.root / "strategy.json", dict(history=279, requireAll=True))
        full = f.result()
        self.assertEqual([r["status"] for r in full["rows"]][1:3], ["review", "review"])
        self.assertEqual(full["samples"], short["samples"])
        f.formula("COUNT(C>0,0)>0;")
        self.assertEqual([r["status"] for r in f.result()["rows"]][1:3], ["review", "review"])
