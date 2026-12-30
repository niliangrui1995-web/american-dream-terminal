"""Offline checks for the publication clock, legacy upgrades and full CSV parity."""
from contextlib import closing
import csv
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import point_in_time as history
import screen_data
import screen_publication
import screen_review
import screener
import test_close_review as fixtures
import test_historical_qa as historical
import security_master as ids
import verify_screen


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.stage = fixtures.StagedScreen()
        self.addCleanup(self.stage.doCleanups)
        self.stage.setUp()
        self.case = self.stage.case
        self.root = self.stage.root
        self.day = self.stage.day
        self.stage.stage(4, market="ready")
        manifest = self.root / "sources/events.json"
        screen_data.save_json(manifest, dict(screen_data.read_json(manifest), finalCheck=self.day))

    def test_release_waits_for_audit_and_file_switch_preserves_first_publication(self):
        start = history.end_of(self.day)-20
        timer = SimpleNamespace(now=start, gmtime=time.gmtime, strftime=time.strftime)
        timer.time = lambda: timer.now
        verify = verify_screen.verify
        replace = Path.replace

        def late(*args, **kwargs):
            timer.now += 300
            return verify(*args, **kwargs)

        def slow_file(src, target):
            if target == self.root / "latest.json":
                timer.now += 7
            return replace(src, target)

        with patch.object(screener, "time", timer), patch.object(verify_screen, "verify", side_effect=late), \
                patch.object(Path, "replace", slow_file):
            first = self.case.run_case()
            released = timer.now
            self.assertEqual(first["generated"], start)
            self.assertEqual(first["verifiedAt"], start+300)
            self.assertGreater(released, first["verifiedAt"])
            self.assertIsNone(history.replay(self.root, self.day))
            self.assertIsNone(history.replay(self.root, self.day, known_at=released-1))
            for cutoff in (released, released+1):
                row = history.replay(self.root, self.day, known_at=cutoff)
                self.assertEqual(row["available"], released)
                self.assertEqual(row["verifiedAt"], start+300)
                self.assertEqual(row["availabilityBasis"], "publication")
            second = self.case.run_case()
            self.assertEqual(first["history"]["edition"], second["history"]["edition"])
            self.assertEqual(history.replay(self.root, self.day, known_at=timer.now)["available"], released)

    def test_slow_signal_record_is_not_visible_at_the_earlier_audit_time(self):
        start = history.end_of(self.day)-20
        timer = SimpleNamespace(now=start, gmtime=time.gmtime, strftime=time.strftime)
        timer.time = lambda: timer.now
        original = screen_review.record

        def delay(db, report):
            signal = original(db, report)
            timer.now += 300.25
            return signal

        with patch.object(screener, "time", timer), patch.object(screen_review, "record", side_effect=delay):
            self.case.run_case()
        self.assertIsNone(history.replay(self.root, self.day, known_at=start+300))
        published = history.replay(self.root, self.day, known_at=start+301)
        self.assertEqual(published["available"], start+301)
        self.assertEqual(published["verifiedAt"], start)

    def test_failed_commit_exposes_no_release_or_marks_and_retry_stamps_success(self):
        def abort(db, _):
            self.assertTrue(db.in_transaction)
            self.assertEqual(db.execute("SELECT count(*) FROM release_times").fetchone()[0], 1)
            with closing(sqlite3.connect(history.path(self.root), timeout=0)) as observer:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    observer.execute("SELECT * FROM editions").fetchall()
            raise ValueError("abort")

        with patch("screen_review.record", side_effect=abort), self.assertRaisesRegex(ValueError, "abort"):
            self.case.run_case()
        self.assertFalse(screen_publication.journal(self.root).is_file())
        self.assertFalse((self.root / "latest.json").is_file())
        self.assertIsNone(history.replay(self.root, self.day, known_at=history.end_of("2099-01-01")))
        current = self.case.run_case()
        row = history.replay(self.root, self.day, known_at=history.end_of("2099-01-01"))
        self.assertGreaterEqual(row["available"], current["verifiedAt"])

    def test_aborted_rerun_cannot_be_mistaken_for_its_committed_predecessor(self):
        first = self.case.run_case()
        saved = {name: (self.root/name).read_bytes() for name in screen_publication.FILES}
        timer = SimpleNamespace(time=lambda: first["generated"]+60, gmtime=time.gmtime, strftime=time.strftime)
        with patch.object(screener, "time", timer), patch("screen_review.record", side_effect=ValueError("abort")), \
                self.assertRaisesRegex(ValueError, "abort"):
            self.case.run_case()
        self.assertFalse(screen_publication.journal(self.root).exists())
        for name, body in saved.items():
            with self.subTest(file=name):
                self.assertTrue((self.root/name).read_bytes() == body)

    def seed_legacy(self, corrupt=False):
        schema = history.MEMBERS.replace("volume REAL", "obsolete INTEGER, volume REAL")
        raw = ("class-X","X","Example","pass",200,12.,4.,501,990,None,"old","old","old")
        prior = self.case.days[-2]
        with closing(sqlite3.connect(history.path(self.root))) as db, db:
            db.executescript(history.SCHEMA+schema)
            db.execute("INSERT INTO editions VALUES (1,?,?,?,?,?,?,?,?)",
                       (prior,history.end_of(prior),"old",prior,prior,1,1,
                        "bad" if corrupt else history.checksum([raw])))
            db.execute("INSERT INTO members VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?)", raw)
        return prior

    def test_legacy_upgrade_precedes_preview_and_is_repeatable(self):
        prior = self.seed_legacy()
        self.stage.stage(3, market="ready")
        self.assertTrue(self.case.run_case()["preliminary"])
        backup, = self.root.glob("point_in_time.legacy-*.sqlite3")
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("SELECT obsolete FROM members").fetchone()[0], 200)
        row = history.replay(self.root, prior)
        self.assertEqual(row["availabilityBasis"], "legacy-generated")
        self.assertEqual(row["rows"][0]["status"], "observed")
        changed = history.path(self.root).stat().st_mtime_ns
        history.ensure_current(self.root)
        self.assertEqual(history.path(self.root).stat().st_mtime_ns, changed)
        self.stage.stage(4, market="ready")
        self.assertFalse(self.case.run_case()["preliminary"])
        self.assertEqual(list(self.root.glob("point_in_time.legacy-*.sqlite3")), [backup])

    def test_corrupt_legacy_never_receives_a_new_digest(self):
        self.seed_legacy(corrupt=True)
        with self.assertRaisesRegex(ValueError, "旧版历史快照"):
            self.case.run_case()
        with closing(history.read(self.root)) as db:
            self.assertEqual(db.execute("SELECT obsolete FROM members").fetchone()[0], 200)
            self.assertEqual(db.execute("SELECT digest FROM editions").fetchone()[0], "bad")
        self.assertFalse((self.root / "latest.json").exists())

    def test_strict_external_window_cannot_promote_an_incomplete_history(self):
        self.case.strategy.write_text("Q:=EXTDATA_USER(2,0)/10; W:=COUNT(Q<90,20); W=0;", encoding="utf8")
        screen_data.save_json(self.root / "strategy.json", dict(history=279, requireAll=True))
        strict = self.case.run_case()
        self.assertEqual(strict["rows"][2]["status"], "review")
        self.assertIn("1/20", " ".join(strict["rows"][2]["issues"]))
        self.assertTrue(strict["meta"]["completeWindows"])
        screen_data.save_json(self.root / "strategy.json", dict(history=279, requireAll=False))
        self.assertEqual(self.case.run_case()["rows"][2]["status"], "pass")

    def test_every_export_column_duplicate_missing_row_and_empty_cells(self):
        report = self.case.run_case()
        path = self.root / "selected.csv"
        with path.open(encoding="utf-8-sig", newline="") as f:
            header, record = csv.reader(f)
        self.assertEqual(record[header.index("成交股数")], "4000.0")
        self.assertEqual(record[header.index("收盘价")], "183.7")
        self.assertEqual(record[header.index("路径")], "通过")
        self.assertEqual(record[header.index("技术公式输出")], "1.0")

        def change(rows):
            with path.open("w", encoding="utf-8-sig", newline="") as f:
                csv.writer(f).writerows(rows)

        for i, column in enumerate(header):
            modified = record.copy()
            modified[i] += "9"
            change([header, modified])
            with self.subTest(column=column), self.assertRaisesRegex(ValueError, "CSV"):
                verify_screen.verify_exports(self.root, report)
        for malformed in ([header], [header,record,record], [header,record[:-1]], [header,record+[""]],
                          [header[:-1]+[header[0]],record]):
            change(malformed)
            with self.assertRaisesRegex(ValueError, "CSV"):
                verify_screen.verify_exports(self.root, report)
        change([header,record])
        verify_screen.verify_exports(self.root, report)
        for filename in ("screen.csv", "review.csv", "price_review.csv"):
            path = self.root / filename
            original = path.read_bytes()
            with path.open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            if filename == "price_review.csv":
                rows.append(["ZZXC", self.day, "extra"] + [""]*len(screen_publication.CSV_RUN))
            else:
                rows[-1][header.index("RPS250")] = "0"
            change(rows)
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "CSV " + filename):
                verify_screen.verify(self.snap, root=self.root, source=self.case.src)
            path.write_bytes(original)
        verify_screen.verify(self.snap, root=self.root, source=self.case.src)

    def test_formula_header_cannot_shadow_an_exported_rank(self):
        self.case.strategy.write_text("RPS50:=C;RPS50>0;", encoding="utf8")
        screen_data.save_json(self.root / "strategy.json", dict(history=2, requireAll=True))
        self.case.run_case()
        with (self.root / "selected.csv").open(encoding="utf-8-sig", newline="") as f:
            header = next(csv.reader(f))
        self.assertEqual(header.count("RPS50"), 1)
        self.assertIn("公式 · RPS50", header)

    @property
    def snap(self):
        return self.stage.snap


class HistoricalEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = historical.HistoricalIssueTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_same_day_category_correction_is_mandatory(self):
        f = self.fixture
        f.rows["s:BNS"] = dict(name="Bank Nova Scotia Halifax Pfd 3 Ordinary Shares",
                              category="preferred", exchange_code="N")
        issues = ids.observe(f.db, f.day, f.rows, {("BNS","NYSE"):9631})
        subset = {key:issue for key,issue in issues.items() if key != "s:BNS"}
        with self.assertRaisesRegex(ValueError, "股票池"):
            f.load(subset)
        result = f.load(issues)
        self.assertTrue(result["membershipVerified"])
        self.assertEqual(result["membershipSource"], "directory")
        self.assertEqual(len(history.replay(f.root, f.day)["rows"]), 4)

    def test_external_declaration_keeps_former_ordinary_shares_but_excludes_depositary_shares(self):
        f = self.fixture
        issues = {"s:"+sym:SimpleNamespace(sid="EXT-"+sym, name=sym+" Ordinary Shares")
                  for sym in ("OLD","ABC","XYZ")}
        issues["s:XYZ"].name = "XYZ American Depositary Shares"
        with self.assertRaisesRegex(ValueError, "股票池"):
            f.load(issues)
        del issues["s:XYZ"]
        result = f.load(issues)
        self.assertFalse(result["membershipVerified"])
        self.assertEqual(result["membershipSource"], "external")
        self.assertFalse(result["directoryDay"])
        replay = history.replay(f.root, f.day)
        self.assertEqual(replay["availabilityBasis"], "source")
        self.assertFalse(replay["membershipVerified"])
        self.assertEqual(replay["membershipSource"], "external")
        self.assertEqual([r["symbol"] for r in replay["rows"]], ["ABC","OLD"])
        self.assertIsNone(history.replay(f.root, f.day, known_at=replay["available"]-1))


if __name__ == "__main__":
    unittest.main()
