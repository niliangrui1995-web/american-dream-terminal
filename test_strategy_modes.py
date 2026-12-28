"""Synthetic strategies. No private formula or historical input files are required."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np

from strategy_modes import strategies
from tdx_engine import RuleError, compile_rules, evaluate
import verify_rules


FORMULA = """
P:=MDDPEAKBARS(H,L,3);
T:=MDDTROUGHBARS(H,L,3);
TOP:=IF(MDD(H,L,3)>0,REF(H,P),0);
BOTTOM:=IF(MDD(H,L,3)>0,REF(L,T),0);
DD:=MDD(H,L,3);
SHALLOW:=DD<=0.20;
MEDIUM:=DD<=0.35;
SHALLOW AND MEDIUM;
"""


class DrawdownModes(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "strategy.tdx").write_text(FORMULA, encoding="utf-8")
        self.layout = self.root / "strategy.json"
        self.layout.write_text("{}", encoding="utf-8")

    def test_same_input_new_high_changes_dynamic_count_but_not_window_drawdown(self):
        (normal, meta), (original, both) = strategies(self.root)
        self.assertEqual((meta["drawdownMode"], both["drawdownMode"]), ("window", "tdx"))
        self.assertNotEqual(meta["strategyId"], both["strategyId"])
        data = dict(H=[100,60,90,95,110],L=[99,50,89,94,109],C=[99,55,90,94,110])
        arr = {k: np.array([v],float) for k,v in data.items()}
        for rules, wanted in ((normal,1), (original,0)):
            vals = [float(v[0]) for v in evaluate(rules,arr,{}).values()]
            self.assertEqual(vals[-1], wanted)
            verify_rules.compare(rules, vals, data, None, "AA")
            vals[-1] = 1-wanted
            with self.assertRaisesRegex(ValueError,"独立复算"):
                verify_rules.compare(rules, vals, data, None, "AA")
        self.layout.write_text(json.dumps(dict(drawdownMode="tdx")),encoding="utf-8")
        self.assertEqual(strategies(self.root), ((original,both),(normal,meta)))

    def test_unrecognized_formula_is_never_partially_rewritten(self):
        path = self.root / "strategy.tdx"
        path.write_text(FORMULA.replace("REF(H,P)", "REF(H,1)"), encoding="utf-8")
        primary, other = strategies(self.root)
        self.assertEqual(primary[1]["drawdownMode"], "custom")
        self.assertIsNone(other)
        for mode in ("tdx", "misspelled"):
            self.layout.write_text(json.dumps(dict(drawdownMode=mode)),encoding="utf-8")
            with self.assertRaises(RuleError):
                strategies(self.root)

    def test_scalar_audit_matches_batch_on_multiple_windows_ties_and_short_series(self):
        rules = compile_rules(FORMULA.replace("SHALLOW AND MEDIUM;",
            "N:=HHVBARS(H,4);X:=COUNT(C>MA(C,3),N);Y:=EVERY(L<=REF(C,1),2);"
            "Z:=COUNT(L=LLV(L,3),0);X>0 OR Y;"))
        rand = np.random.default_rng(617)
        for width in (1,2,3,5,20):
            close = rand.integers(10,20,(32,width)).astype(float)
            arrays = dict(H=close+1,L=close-1,C=close)
            result = evaluate(rules,arrays,{})
            for i in range(len(close)):
                values = [None if np.isnan(v[i]) else v[i] for v in result.values()]
                verify_rules.compare(rules,values,{k:v[i].tolist() for k,v in arrays.items()},None,"AA")
