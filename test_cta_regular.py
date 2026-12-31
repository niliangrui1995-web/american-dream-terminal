"""Synthetic CTA checks for opt-in regular-way HLC and cumulative volume."""
from decimal import Decimal as D, localcontext
import unittest

from cta_summary import Summary, parse
from test_cta_summary import DAY, changed, file, group


def regular(symbol="EX", market="TXSE", sizes=("2", "2.000001", "2.000001", "5.654863")):
    rows = group(symbol, market, previous=False)
    for i, size in enumerate(sizes):
        rows = changed(rows, i * 3, 11, f"{D(size) + 106:.6f}")
        rows = changed(rows, i * 3 + 1, 11, f"{D(size):.6f}")
    return rows


class RegularTests(unittest.TestCase):
    def test_exact_symbol_and_market_opt_in_without_an_open(self):
        data = file(regular() + group("EX.A", previous=False))
        markets = {"EX": "TXSE", "EX.A": "NYSE"}
        tx = Summary("", D(8), D("111.654863"), None, D(9), D(7), 12)
        ny = Summary("", D(8), D(108), None, D(9), D(7), 24)
        self.assertEqual(parse(data, DAY, markets), {})
        with localcontext() as context:
            context.prec = 5
            self.assertEqual(parse(data, DAY, markets, regular_symbols=markets), {"EX": tx, "EX.A": ny})
        self.assertEqual(parse(data, DAY, markets, regular_symbols={"EX.A"}), {"EX.A": ny})
        self.assertEqual(parse(data, DAY, markets, regular_symbols="EX.A"), {"EX.A": ny})
        self.assertEqual(parse(data, DAY, markets, regular_symbols={"EX.B", "ex", "s:EX"}), {})
        self.assertEqual(parse(data, DAY, {"EX": "NYSE", "EX.A": "TXSE"}, regular_symbols=markets), {})

    def test_each_batch_must_have_stable_valid_prices_and_positive_nondecreasing_volume(self):
        rows = regular()
        zero = rows
        for i in (0, 1, 2):
            zero = changed(zero, i, 11, "0.000000")
        for invalid in (regular(sizes=("2", "3.000001", "3", "4")), regular(sizes=("2", "3", "4", "3")),
                        zero, changed(rows, 0, 7, "8.500000"), changed(rows, 3, 8, "9.500000"),
                        changed(rows, 6, 9, "7.500000"), changed(rows, 9, 6, "_06/08/2026")):
            self.assertEqual(parse(file(invalid), DAY, {"EX": "TXSE"}, regular_symbols={"EX"}), {})
        for old, new in ((b"Equity", b"Bond"), (b"TXSE,_,", b"TXSE,_06/08/2026,"), (b"7.000000", b"0.000000"),
                         (b"7.000000", b"8.100000"), (b"9.000000", b"7.900000")):
            self.assertEqual(parse(file(rows).replace(old, new), DAY, {"EX": "TXSE"}, regular_symbols={"EX"}), {})
        for invalid in (rows[:-3], changed(rows, 7, 11, "2.000000")):
            with self.assertRaises(ValueError):
                parse(file(invalid), DAY, {"EX": "TXSE"}, regular_symbols={"EX"})

    def test_prior_close_and_when_issued_stay_on_their_own_paths(self):
        data = file(group("AB") + regular("AB.V", "NYSE") + group("ABw", previous=False)
                    + regular("CDw", "NYSE"))
        markets = dict.fromkeys(("AB", "AB.V", "ABw", "CDw"), "NYSE")
        expected = parse(data, DAY, markets)
        self.assertEqual(set(expected), {"AB", "ABw"})
        self.assertEqual(expected["AB"].previous, "2026-06-08")
        self.assertEqual(expected["ABw"].open, D("7.25"))
        self.assertEqual(parse(data, DAY, markets, regular_symbols=markets), expected)
