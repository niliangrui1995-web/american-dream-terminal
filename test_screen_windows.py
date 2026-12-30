"""Constant lookbacks, full-window semantics and per-batch ownership."""
import gc
import unittest
import weakref

import numpy as np

import tdx_engine as engine
import verify_rules


class WindowTests(unittest.TestCase):
    def test_fixed_windows_match_dynamic_windows_including_boundaries(self):
        data = np.array([[1., np.nan, 0., 3., -1., 2.], [np.nan]*6, [0.]*6])[:, ::-1]
        original = data.copy()
        for n in (-1, 0, 1, 2, 6, 7, 1_000_000):
            spans = np.full(data.shape, n, dtype=float)
            with self.subTest(width=n):
                if n >= 0:
                    np.testing.assert_equal(engine.reference(data, float(n)), engine.reference(data, spans))
                for every in (False, True):
                    if every and n <= 0:
                        continue
                    np.testing.assert_equal(engine.count_series(data, n, every),
                                            engine.count_series(data, spans, every))
                for external in (True, False):
                    fast = engine._coverage(data, float(n), np.isnan(data), external)
                    general = engine._coverage(data, spans, np.isnan(data), external)
                    for left, right in zip(fast, general, strict=True):
                        np.testing.assert_equal(left, right)
        np.testing.assert_equal(data, original)
        for bad in (1.5, 1_000_001, -1):
            with self.assertRaises(engine.RuleError):
                engine.reference(data, bad)
            with self.assertRaises(engine.RuleError):
                engine.count_series(data, bad, True)
        self.assertTrue(np.isnan(engine.reference(data, np.nan)).all())
        self.assertTrue(np.isnan(engine.count_series(data, np.nan, False)).all())

    def test_three_valued_logic_with_broadcast_constants(self):
        values = np.array([0., -2., 1., np.nan])
        for op, expected in (
            ("AND", [[0,0,0,0], [0,1,1,np.nan], [0,1,1,np.nan], [0,np.nan,np.nan,np.nan]]),
            ("OR", [[0,1,1,np.nan], [1,1,1,1], [1,1,1,1], [np.nan,1,1,np.nan]]),
        ):
            np.testing.assert_equal(engine.binary(op, values[:, None], values), expected)
            for i, scalar in enumerate(values):
                np.testing.assert_equal(engine.binary(op, float(scalar), values), expected[i])
                np.testing.assert_equal(engine.binary(op, values, float(scalar)), expected[i])

    def test_drawdown_grouping_preserves_entire_time_series_and_ties(self):
        rng = np.random.default_rng(7502)
        # The length is deliberately not a multiple of the row group size.
        low = rng.integers(1, 12, size=(17, 2101)).astype(float)
        high = low + rng.integers(0, 6, low.shape)
        high[1, :1679] = np.nan
        low[5, 654] = 0
        high[7] = low[7] = 12
        for n in (2, 55, 250):
            together = engine.rolling_drawdown(high, low, n)
            for i in range(len(low)):
                single = engine.rolling_drawdown(high[i:i+1], low[i:i+1], n)
                for series, part in zip(together, single, strict=True):
                    np.testing.assert_equal(series[i], part[0])

    def test_drawdown_window_is_resolved_before_either_execution_path(self):
        for span in ("3", "N", "1+2", "N*2/2", "1+N-1"):
            with self.subTest(span=span):
                program = engine.compile_rules(
                    f"N:=3;D:=MDD(C,C,{span});P:=MDDPEAKBARS(C,C,{span});"
                    f"T:=MDDTROUGHBARS(C,C,{span});D<=.2;")
                data = {"C": np.array([[10.,8.,11.]])}
                batch = engine.evaluate(program, data, {})
                scalar = verify_rules.replay(program, {"C": data["C"][0].tolist()}, None)
                self.assertEqual([x[0] for x in batch.values()], [3.,.2,2.,1.,1.])
                self.assertEqual(list(x[0] for x in batch.values()), scalar)
        for bad in ("1", "N", "C", "2.5", "20/0", "1-2", "1000001"):
            with self.subTest(bad=bad), self.assertRaisesRegex(engine.RuleError, "第 2 项"):
                engine.compile_rules(f"N:=REF(C,1); MDD(C,C,{bad})>0;")

    def check(self, text, ext, strict, expected):
        rules = engine.compile_rules(text)
        data = {"C": np.ones((1, len(ext)))}
        series = np.array([ext], dtype=float)
        batch = engine.evaluate(rules, data, {2:series}, strict=strict)
        scalar = verify_rules.replay(rules, {"C":data["C"][0].tolist()}, lambda _, i: ext[i], strict=strict)
        if expected is None:
            self.assertTrue(np.isnan(batch[""][0]))
            self.assertIsNone(scalar[-1])
        else:
            self.assertEqual(batch[""][0], expected)
            self.assertEqual(scalar[-1], expected)

    def test_missing_ranks_for_fixed_and_expanding_windows(self):
        for expression in ("COUNT(Q<900,20)=0", "LLV(Q,20)>=900", "HHV(Q,20)>900",
                           "HHVBARS(Q,20)=0", "LLVBARS(Q,20)=0", "COUNT(Q<900,0)=0", "LLV(Q,0)>=900"):
            for missing in (19, 1, 0):
                values = [None]*missing + [950]*(20-missing)
                formula = "Q:=EXTDATA_USER(2,0);"+expression+";"
                with self.subTest(expr=expression, missing=missing):
                    self.check(formula, values, False, 1.)
                    self.check(formula, values, True, None if missing else 1.)
            self.check(formula, [950]*8+[None]+[950]*11, True, None)

    def test_window_crossing_listing_and_unused_branches(self):
        self.check("COUNT(C>0,20)>0;", [950]*19, True, None)
        self.check("COUNT(C>0,20)>0;", [950]*19, False, 1.)
        self.check("COUNT(C>=REF(C,1),0)=19;", [950]*20, True, 1.)
        self.check("IF(C>0,1,COUNT(EXTDATA_USER(2,0)>0,20));", [None]*19+[950], True, 1.)
        self.check("Q:=EXTDATA_USER(2,0);N:=10;COUNT(Q<900,N)=0;", [None]*10+[950]*10, True, 1.)

    def test_success_and_failure_release_matrices_without_cyclic_collection(self):
        def run(program):
            matrix = np.ones((4, 250))
            ref = weakref.ref(matrix)
            try:
                result = engine.evaluate(program, {"C":matrix}, {})
            except engine.RuleError:
                result = None
            return ref, result
        normal = engine.compile_rules("M:=MA(C,5); C=M;")
        broken = engine.compile_rules("M:=MA(C,5); REF(C,-1)>0;")
        active = gc.isenabled()
        gc.disable()
        try:
            for _ in range(3):
                ref, result = run(normal)
                self.assertIsNone(ref())
                np.testing.assert_array_equal(result[""], np.ones(4))
                ref, result = run(broken)
                self.assertIsNone(result)
                self.assertIsNone(ref())
        finally:
            if active:
                gc.enable()


if __name__ == "__main__":
    unittest.main()
