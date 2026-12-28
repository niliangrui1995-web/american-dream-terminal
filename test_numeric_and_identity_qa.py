"""Standalone offline regressions. Run python -m unittest -v test_numeric_and_identity_qa."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

import close_review
from daily_sources import parse_quotes
from daily_store import DailyBar
from screener import quality, strength
import security_master as master
from tdx_engine import compile_rules, evaluate
from verify_screen import rank_by_sort


class BoundaryTests(unittest.TestCase):
    def test_nyse_common_shares_with_misleading_directory_abbreviation(self):
        from dataclasses import replace
        row = dict(name="Bank Nova Scotia Halifax Pfd 3 Ordinary Shares",
                   category="preferred", exchange_code="N")
        issue = master.make_issue("s:BNS", row, cik=9631)
        items = {"s:BNS": {"symbol": "BNS", "id": "s:BNS"}}
        master.identify(items, {"s:BNS": issue})
        self.assertEqual(items["s:BNS"]["category"], "equity_candidate")
        self.assertEqual(items["s:BNS"]["securityId"], issue.sid)
        self.assertTrue(issue.matches(row))
        for change in (dict(cik=None), dict(cik=12345), dict(ticker="s:BNSX"), dict(exchange_code="Q"),
                       dict(status=master.DIFFERENT), dict(name="Bank Nova Scotia Pfd Shares")):
            self.assertEqual(master.trading_category(replace(issue, **change)), "preferred")

    def test_reject_weekend_and_exchange_holiday_at_storage_boundary(self):
        import daily_store
        with tempfile.TemporaryDirectory() as folder:
            with daily_store.connect(Path(folder) / "bars.sqlite3", write=True) as db:
                for day in ("2026-12-25", "2026-12-26", "2026-12-27"):
                    fake = DailyBar("s:QA", day, 11, 12, 10, 11, 1024, "fixture")
                    with self.subTest(day=day), self.assertRaisesRegex(ValueError, "交易日"):
                        daily_store.append(db, day, [fake], {fake.ticker})
                self.assertEqual(db.execute("SELECT count(*) FROM bars").fetchone()[0], 0)

    def test_formula_new_listing_is_independent_of_other_symbols_history(self):
        rules = compile_rules("X:=COUNT(1,0);Y:=REF(1,1);Z:=MA(1,3);W:=EVERY(1,2);X>=2;")
        first = evaluate(rules, {"C": np.array([[10.]])}, {})
        np.testing.assert_equal([v[0] for v in first.values()], [1., np.nan, np.nan, np.nan, 0.])
        for width in (2, 3, 20, 279):
            data = np.full((2, width), 10.)
            data[1, :-1] = np.nan
            combined = evaluate(rules, {"C": data}, {})
            with self.subTest(width=width):
                np.testing.assert_equal([v[1] for v in combined.values()], [v[0] for v in first.values()])

    def test_true_equal_returns_tie_even_when_prices_are_inexact_binary_floats(self):
        for period in (50, 120, 250):
            a = np.tile(np.array([1., 3., 10., 2., 1.]), (period + 1, 1))
            a[-1] = (1.10, 3.30, 11., 2.1999, 1.1001)
            changes = dict(enumerate(a[-1] / a[0] - 1))
            with self.subTest(period=period, path="screen"):
                np.testing.assert_equal(strength(a, np.zeros_like(a), period)[-1], [500, 500, 500, 0, 1000])
            with self.subTest(period=period, path="audit"):
                self.assertEqual(rank_by_sort(changes), {0: 50, 1: 50, 2: 50, 3: 0, 4: 100})

    def test_exactly_one_cent_or_half_percent_is_not_a_conflict(self):
        day = "2026-11-27"
        for base, border, above in ((1., 1.01, 1.0101), (2., 1.99, 1.9899), (20., 20.10, 20.1001)):
            for observed, conflicting in ((border, False), (above, True)):
                other = DailyBar("s:QA", day, observed, observed, observed, observed, 10300, "cross")
                quote = dict(asof=day, price=observed, volume=10300)
                with self.subTest(base=base, observed=observed, path="quote"):
                    self.assertEqual(bool(quality(quote, base, 10000, day)), conflicting)
                with self.subTest(base=base, observed=observed, path="daily"):
                    self.assertEqual(bool(close_review.difference((base,)*4 + (10000,), other)), conflicting)

    def test_empty_quote_must_be_a_confirmed_close(self):
        close = datetime(2026, 11, 27, 18, tzinfo=timezone.utc)
        for stamp, volume2, empty in (("12:59:59", "0", set()), ("13:00:00", "1", set()),
                                      ("13:00:00", "", set()), ("13:00:00", "0", {"s:QA"})):
            fields = [""] * 37
            for i, x in {0:'v_usQA="200', 2:"QA.OQ", 3:"3", 5:"0", 6:"0", 30:"2026-11-27 "+stamp,
                         33:"0", 34:"0", 35:"USD", 36:volume2}.items():
                fields[i] = x
            with self.subTest(stamp=stamp, second_volume=volume2):
                body = ("~".join(fields) + '~0~"\n').encode()
                self.assertEqual(parse_quotes(body, close, {"QA":"s:QA"}), ([], empty))

    def test_approved_rename_without_sec_response_does_not_erase_prior_cik(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "daily.sqlite3"
            def observe(day, name, cik):
                row = dict(name=name, category="equity_candidate", exchange_code="Q")
                refs = {("QA","Nasdaq"): cik} if cik else {}
                return master.observe(db, day, {"s:QA":row}, refs)["s:QA"]
            old = observe("2026-11-23", "Original", 111)
            self.assertEqual(observe("2026-11-24", "Renamed", None).status, master.DIFFERENT)
            sid = master.resolve(db,"s:QA", expected_id=old.sid, expected_name="Renamed",
                                 effective="2026-11-24", new_issue=False, evidence="https://example.invalid/rename")
            self.assertEqual(sid, old.sid)
            self.assertEqual(observe("2026-11-25", "Renamed", 222).status, master.CIK_CHANGE)
            self.assertEqual(master.directory(db, "2026-11-23", exact=True)[1]["s:QA"], old)


if __name__ == "__main__":
    unittest.main()
