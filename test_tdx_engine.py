"""Numeric edge cases for the supported, non-executable expression subset."""
import unittest

import numpy as np

from tdx_engine import RuleError, compile_rules, count_series, evaluate, extreme_bars, reference, rolling_drawdown


def calculate(text, close, ext=None, **kwargs):
    data = {key: np.atleast_2d(np.array(value, dtype=float)) for key, value in kwargs.items()}
    data["C"] = np.atleast_2d(np.array(close, dtype=float))
    return evaluate(compile_rules(text), data, ext or {})


class FormulaTests(unittest.TestCase):
    def test_extensions_and_strict_threshold(self):
        result = calculate(r"{说明} 值:=EXTDATA_USER(1,0)/10;\ 选择:=IF(值<=94.99,0,1); 选择;",
                           [[4], [6], [7]], {1: np.array([[949.0], [950.0], [np.nan]])})
        np.testing.assert_equal(result["值"], [94.9, 95., np.nan])
        np.testing.assert_equal(result[""], [0., 1., np.nan])

    def test_priority_and_missing(self):
        a = calculate("p:=1+2*3=7 AND 0 OR 1; f:=1/0; q:=f>1 AND 0; p OR f;", [1, 2])
        self.assertEqual(a["P"][0], 1)
        self.assertTrue(np.isnan(a["F"][0]))
        self.assertEqual(a["Q"][0], 0)
        self.assertEqual(a[""][0], 1)
        self.assertTrue(np.isnan(calculate("IF(C/0,1,0);", [2])[""][0]))
        self.assertTrue(np.isnan(calculate("MA(C,3)>1;", [1, 2])[""][0]))

    def test_no_executable_syntax_or_forward_reference(self):
        for text in ("", "C:=1;C;", "p:=1;P:=2;p;", "p:=q;q:=1;p;", "X:=1;", "C;C;",
                     "C.__class__;", "__import__('os');", "EXTDATA_USER(4,0);",
                     "EXTDATA_USER(1,1);", "MA(C,0);", "EVERY(C,0);", "REF(C,-1);",
                     "COUNT(C,1.25);", "REF(C,10,1);", "UNKNOWN(C);", "{bad;C;", "MA(C, C);"):
            with self.subTest(text=text), self.assertRaises(RuleError):
                calculate(text, [1, 2, 3])

    def test_extreme_bars_and_reference_against_naive_windows(self):
        rng = np.random.default_rng(499)
        a = rng.integers(1, 12, size=(7, 121)).astype(float)
        a[0, :] = np.nan
        a[1, 0:9] = np.nan
        a[2, 4::5] = np.nan
        spans = rng.integers(0, 135, size=a.shape).astype(float)
        spans[0:4, ::8] = np.nan
        for high in (True, False):
            expected = np.full_like(a, np.nan)
            wanted = expected.copy()
            for i, j in np.ndindex(a.shape):
                if not np.isfinite(spans[i, j]):
                    continue
                k = int(spans[i, j]) or j + 1
                vals = a[i, max(0, j-k+1):j+1][::-1]
                if np.any(np.isfinite(vals)):
                    offset = (np.nanargmax if high else np.nanargmin)(vals)
                    expected[i, j] = offset
                    wanted[i, j] = vals[offset]
            got = extreme_bars(a, spans, high)
            np.testing.assert_equal(got, expected)
            np.testing.assert_equal(reference(a, got), wanted)

    def test_current_peak_and_low_after_peak(self):
        expr = ("顶:=HHVBARS(H,8); 底:=IF(顶=0,0,LLVBARS(L,顶));"
                "价:=REF(L,底); 价<=C;")
        out = calculate(expr, [[2]*5, [2]*5], H=[[4, 6, 6, 5, 5], [5, 1, 4, 7, 7]],
                        L=[[2, 1, 1, 3, 4], [2, 1, 4, 5, 2]])
        np.testing.assert_equal(out["顶"], [2, 0])
        np.testing.assert_equal(out["底"], [1, 0])
        np.testing.assert_equal(out["价"], [3, 2])
        np.testing.assert_equal(out[""], [0, 1])

    def test_count_zero_is_not_an_empty_window(self):
        a = np.array([[np.nan, 1, 0, 1, 1, 0]])
        spans = np.array([[1, 1, 2, 0, 3, 0]])
        np.testing.assert_equal(count_series(a, spans, False), [[np.nan, 1, 1, 2, 2, 3]])
        np.testing.assert_equal(count_series(a, 2, True), [[np.nan, np.nan, 0, 0, 1, 0]])
        got = calculate("N:=HHVBARS(C,3); COUNT(C<3,N)=0;", [1, 2, 7])
        self.assertEqual(got["N"][0], 0)
        self.assertEqual(got[""][0], 0)

    def test_drawdown_survives_recovery_and_excludes_same_day_and_prior_peak(self):
        # 300 is outside the window. 120 -> 72 is the deepest decline,
        # even with a new record high today and a very wide first candle.
        expr = ("D:=MDD(H,L,4); P:=MDDPEAKBARS(H,L,4); T:=MDDTROUGHBARS(H,L,4);"
                "顶:=REF(H,P); 底:=REF(L,T); D<=0.4;")
        r = calculate(expr, [300, 115, 80, 95, 150], H=[300, 120, 90, 100, 180],
                      L=[280, 60, 72, 90, 100])
        self.assertEqual([r[k][0] for k in ("D", "P", "T", "顶", "底", "")],
                         [0.4, 3, 2, 120, 72, 1])

    def test_drawdown_full_window_missing_and_thresholds(self):
        r = calculate("D:=MDD(C,C,3); D<=0.35;",
                      [[100, 65, 110], [100, 64.99, 110], [10, 20, 30],
                       [100, np.nan, 70], [100, 0, 110], [np.nan, 90, 10]])
        np.testing.assert_equal(r[""], [1, 0, 1, np.nan, np.nan, np.nan])
        self.assertEqual(r["D"][2], 0)
        self.assertTrue(np.isnan(calculate("MDD(C,C,20)<1;", [5, 6])[""][0]))
        for n in ("0", "1", "-2", "2.5", "C"):
            with self.subTest(n=n), self.assertRaises(RuleError):
                calculate(f"MDD(C,C,{n});", [1, 2, 3])

    def test_drawdown_all_dates_against_ordered_pairs(self):
        rng = np.random.default_rng(35120)
        high = rng.integers(50, 150, (3, 153)).astype(float)
        low = high - rng.integers(0, 25, high.shape)
        low[1, 21] = np.nan
        high[2, 4] = np.nan
        for n in (2, 3, 7, 20, 120):
            losses, peaks, troughs = rolling_drawdown(high, low, n)
            first, second = np.triu_indices(n, 1)
            for i, j in np.ndindex(high.shape):
                lo = j - n + 1
                if lo < 0 or not np.isfinite(high[i, lo:j+1] + low[i, lo:j+1]).all():
                    self.assertTrue(all(np.isnan(x[i, j]) for x in (losses, peaks, troughs)))
                    continue
                h, l = high[i, lo+first], low[i, lo+second]
                loss = max(0., np.max((h-l)/h))
                self.assertEqual(losses[i, j], loss)
                if loss:
                    a, b = j-int(peaks[i, j]), j-int(troughs[i, j])
                    self.assertTrue(lo <= a < b <= j)
                    self.assertEqual((high[i, a]-low[i, b])/high[i, a], loss)

    def test_expanding_and_full_periods(self):
        got = calculate("顶:=HHV(C,0);底:=LLV(C,0);M:=MA(C,3);EVERY(C>=REF(C,1),2);",
                        [[10, 2, 4, 6], [np.nan, np.nan, 3, 3]])
        np.testing.assert_equal(got["顶"], [10, 3])
        np.testing.assert_equal(got["底"], [2, 3])
        np.testing.assert_equal(got["M"], [4, np.nan])
        np.testing.assert_equal(got[""], [1, np.nan])

    def test_volume_uses_traded_units_and_strict_boundary(self):
        out = calculate(r"v:=VOL\*2; v<200;", [[1], [2], [1]], VOL=[[100], [99], [np.nan]])
        np.testing.assert_equal(out[""], [0, 1, np.nan])


if __name__ == "__main__":
    unittest.main()
