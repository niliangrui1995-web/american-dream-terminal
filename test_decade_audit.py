"""Small offline fixtures for the independent stock history checks."""
import csv
from datetime import date
from pathlib import Path
import tempfile
import unittest

import duckdb

import decade_audit as audit


class DecadeAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.prices = self.root / "prices.parquet"

    def csv(self, name, fields, rows):
        with (self.root / (name + ".csv")).open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(fields.split(","))
            writer.writerows(rows)

    def bars(self, *rows):
        with duckdb.connect() as db:
            db.execute("""CREATE TABLE p(symbol VARCHAR,date_et DATE,open DOUBLE,
                high DOUBLE,low DOUBLE,close DOUBLE,volume DOUBLE)""")
            db.executemany("INSERT INTO p VALUES (?,?,?,?,?,?,?)",
                           [(s, d, c, c, c, c, v) for s, d, c, v in rows])
            db.execute("COPY p TO ? (FORMAT parquet)", [str(self.prices)])

    def run_checks(self):
        return audit.audit(self.prices, self.root, self.root / "results",
                           date(2026, 6, 1), date(2026, 6, 30))

    def test_prelisting_duplicates_session_and_bad_prices_fail(self):
        self.bars(("SPCX", "2026-06-11", 30, 50), ("SPCX", "2026-06-12", 28, 50),
                  ("SPCX", "2026-06-12", 29, 50), ("SPCX", "2026-06-13", 25, 50),
                  ("SPCX", "2026-06-15", 26, -1), ("SPCX", "2026-06-16", float("nan"), 50))
        result = self.run_checks()
        self.assertEqual(result["invalid_rows"], 5)
        self.assertFalse(result["structural_pass"])

    def test_inclusive_segment_and_exact_approval(self):
        self.bars(("A", "2026-06-11", 1, 2), ("A", "2026-06-12", 10, 2),
                  ("B", "2026-06-11", 1, 2), ("B", "2026-06-12", 8, 2),
                  ("B", "2026-06-15", 1, 2))
        self.csv("price_segments", "symbol,start_et,end_et,price_ratio,volume_ratio,evidence",
                 [("A", "2026-06-11", "2026-06-11", 10, .1, "fixture")])
        self.csv("approved_jumps", "symbol,day,evidence", [("B", "2026-06-12", "fixture")])
        before = self.prices.read_bytes()
        result = self.run_checks()
        self.assertEqual(before, self.prices.read_bytes())
        self.assertTrue(result["structural_pass"])
        self.assertEqual((result["raw_moves"], result["scaled_moves"],
                          result["approved_moves"], result["unresolved_moves"]), (3, 2, 1, 1))

    def test_effective_day_is_not_rescaled_and_two_events_compound(self):
        self.csv("split_overrides", "symbol,day,price_ratio,evidence", [
            ("S", "2026-06-15", 5, "fixture"), ("S", "2026-06-12", 20, "fixture")])
        self.bars(("S", "2026-06-11", 1, 500), ("S", "2026-06-12", 20, 25),
                  ("S", "2026-06-15", 100, 5))
        result = self.run_checks()
        self.assertEqual((result["scaled_rows"], result["scaled_moves"]), (2, 0))
        self.assertEqual([(x[3], x[4]) for x in audit.intervals(self.root)],
                         [(100, .01), (5, .2)])

    def test_hold_is_not_an_approval(self):
        self.bars(("A", "2026-06-11", 1, 2), ("A", "2026-06-12", 20, 2),
                  ("A", "2026-06-15", 1, 2), ("A", "2026-06-16", 10, 2))
        self.csv("review", "symbol,day,first_safe_date,severity,evidence",
                 [("A", "2026-06-12", "2026-06-15", "hold", "fixture")])
        result = self.run_checks()
        self.assertEqual((result["approved_moves"], result["held_moves"],
                          result["unresolved_moves"]), (0, 2, 1))

    def test_display_only_events_and_calendar_coverage(self):
        self.bars(("A", "2026-06-11", 1, 10), ("A", "2026-06-12", 1, 10))
        self.csv("split_overrides", "symbol,day,price_ratio,evidence,adjusted",
                 [("A", "2026-06-12", 50, "fixture", "1")])
        result = self.run_checks()
        self.assertEqual((result["scaled_rows"], result["sessions_seen"]), (0, 2))
        self.assertEqual(result["missing_sessions"], result["expected_sessions"] - 2)
        self.assertEqual(result["snapshot_sha256"], audit.sha256(self.prices))

    def test_invalid_or_overlapping_factors_are_rejected(self):
        fields = "symbol,start_et,end_et,price_ratio,volume_ratio,evidence"
        clean = ("A", "2026-06-01", "2026-06-12", 2, .5, "fixture")
        for other in [("A", "2026-06-12", "2026-06-15", 10, .1, "fixture"),
                      ("B", "2026-06-12", "2026-06-15", "inf", 1, "fixture"),
                      ("B", "2026-06-12", "2026-06-15", 1, 1, "")]:
            self.csv("price_segments", fields, [clean, other])
            with self.assertRaises(ValueError):
                audit.intervals(self.root)
        self.csv("price_segments", fields, [clean])
        self.csv("split_overrides", "symbol,day,price_ratio,evidence",
                 [("A", "2026-06-15", 2, "fixture")])
        with self.assertRaises(ValueError):
            audit.intervals(self.root)


if __name__ == "__main__":
    unittest.main()
