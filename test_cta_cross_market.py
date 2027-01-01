"""Synthetic when-issued tapes with venue and consolidated prices on different bases."""
from decimal import Decimal, localcontext
import unittest

from cta_summary import parse
from test_cta_summary import changed, file, group


DAY = "2026-12-31"
STAMP = "Thu Dec 31 21:04:00 EST 2026 prod"
TARGETS = {"KBRw": "NYSE", "TZICw": "NYSE"}


def session(symbol):
    # Each participant supplies its own close, high, low, open and quantity.
    if symbol == "KBRw":
        tape = (10, 14, 8, 140)
        venues = [("NYSE", 10, 12, 9, 12, 100), ("FINRA", 11, 14, 11, 13, 30),
                  ("BATS_BYX", 8, 10, 8, 9, 10)]
    else:
        tape = (12, 12, 6, 200.125)
        venues = [("NYSE", 12, 12, 6, 7, 130), ("FINRA", 6.5, 7, 6, 6, 50.125),
                  ("NASDAQ", 9, 9, 5, 5, 20)]
    lines = group(symbol, previous=False)
    result = []
    for pos in range(0, len(lines), 3):
        total = lines[pos].split(",")
        total[7:10] = [f"{v:.6f}" for v in tape[:3]]
        total[11], total[15] = f"{tape[3]:.6f}", str(len(venues))
        result.append(",".join(total))
        for offset, (venue, *values) in enumerate(venues, 1):
            part = lines[pos+1].split(",")
            part[2], part[5] = f"_{int(total[2][1:]) + offset}", venue
            part[7:12] = [f"{v:.6f}" for v in values]
            result.append(",".join(part))
    return result


def all_batches(lines, *edits):
    for pos in range(0, len(lines), 4):
        for participant, column, value in edits:
            lines = changed(lines, pos + participant, column, value)
    return lines


class CrossMarketTests(unittest.TestCase):
    def qualify(self, lines):
        return parse(file(lines, STAMP), DAY, TARGETS, history_symbols=set(TARGETS))

    def test_only_the_exchange_can_supply_a_price_or_confirm_the_whole_shares(self):
        lines = session("KBRw") + session("TZICw")
        with localcontext() as ctx:
            ctx.prec = 2
            records = self.qualify(lines)
        for symbol, price, volume, exact, high, low, close in (
                ("KBRw", 13, 140, "140.000000", 14, 8, 10),
                ("TZICw", 6, 200, "200.125000", 12, 6, 12)):
            item = records[symbol]
            self.assertIsNone(item.open)
            self.assertEqual(item.opening_witnesses, (("FINRA", Decimal(price)),))
            self.assertEqual((item.high, item.low, item.close), (high, low, close))
            self.assertEqual(item.volume, Decimal(volume))
            self.assertEqual(str(item.consolidated_volume), exact)

    def test_exact_date_symbols_venue_and_explicit_history_scope_are_required(self):
        lines = session("KBRw") + session("TZICw")
        raw = file(lines, STAMP)
        self.assertEqual(parse(raw, DAY, TARGETS, regular_symbols=set(TARGETS)), {})
        self.assertEqual(parse(raw, DAY, TARGETS, history_symbols="XKBRw"), {})
        self.assertEqual(set(parse(raw, DAY, TARGETS, history_symbols={"KBRw"})), {"KBRw"})
        self.assertEqual(parse(raw, DAY, {"KBRw": "ARCA"}, history_symbols={"KBRw"}), {})
        self.assertEqual(parse(file(lines, "Wed Dec 30 21:04:00 EST 2026 prod"), "2026-12-30",
                               TARGETS, history_symbols=set(TARGETS)), {})
        other = file([r.replace("KBRw", "ABCw") for r in session("KBRw")], STAMP)
        self.assertEqual(parse(other, DAY, {"ABCw": "NYSE"}, history_symbols={"ABCw"}), {})
        self.assertEqual(self.qualify([r.replace("KBRw", "TZICw") for r in session("KBRw")]), {})
        self.assertEqual(self.qualify([r.replace("TZICw", "KBRw") for r in session("TZICw")]), {})

    def test_a_narrower_primary_range_needs_both_extrema_and_a_stable_finra_open(self):
        kbr = session("KBRw")
        for edits in (
                ((1, 7, "10.100000"),), ((1, 10, "11.000000"),), ((1, 9, "7.990000"),),
                ((2, 8, "13.990000"),), ((2, 10, "12.000000"),), ((2, 6, "_12/30/2026"),),
                ((2, 5, "ARCA"),), ((3, 5, "IEX"),), ((3, 7, "9.000000"), (3, 9, "8.010000")),
                ((0, 11, "140.001000"), (2, 11, "30.001000")),
                ((2, 11, "0.000000"), (1, 11, "130.000000"))):
            with self.subTest(edits=edits):
                self.assertEqual(set(self.qualify(all_batches(kbr, *edits) + session("TZICw"))), {"TZICw"})

    def test_fractional_volume_must_be_unambiguous_and_belong_to_the_opening_witness(self):
        tzic = session("TZICw")
        for edits in (
                ((1, 9, "6.100000"),), ((1, 10, "6.000000"),), ((1, 8, "12.500000"),),
                ((1, 7, "11.900000"),), ((2, 10, "6.500000"),), ((2, 6, "_12/30/2026"),),
                ((0, 11, "200.500000"), (2, 11, "50.500000")),
                ((0, 11, "200.900000"), (2, 11, "50.900000")),
                ((1, 11, "130.125000"), (2, 11, "50.000000")),
                ((2, 11, "50.005000"), (3, 11, "20.120000")),
                ((1, 11, "0.000000"), (2, 11, "180.125000"))):
            with self.subTest(edits=edits):
                self.assertEqual(set(self.qualify(session("KBRw") + all_batches(tzic, *edits))), {"KBRw"})

    def test_single_batch_changes_and_invalid_totals_cannot_be_hidden_by_other_venues(self):
        for symbol in TARGETS:
            lines = session(symbol)
            for idx, col, value in ((0, 7, "10.500000"), (5, 10, "9.500000"), (10, 10, "6.750000"),
                                    (15, 5, "IEX"), (7, 8, "9.500000"), (4, 13, "ARCA")):
                with self.subTest(symbol=symbol, line=idx, column=col):
                    self.assertEqual(self.qualify(changed(lines, idx, col, value)), {})
            with self.assertRaises(ValueError):
                self.qualify(changed(lines, 2, 11, "99.000000"))
