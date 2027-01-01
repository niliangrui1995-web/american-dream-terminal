"""Synthetic CTA production files. No market data or network access."""
from decimal import Decimal as D, localcontext
import unittest

from cta_summary import Summary, parse


DAY = "2026-06-09"
HEADER = ("Msg Cat/Type,TransTime,SeqNum,Symbol,instrumentType,partiId,prevClosePriceDate,"
          "lastClosePrice,highPrice,lowPrice,openPrice,totalVolume,shortSaleRestrictionInd,"
          "primaryListingMarketPartiId,financialStausInd,numberOfParticipants")
STAMP = "Tue Jun  9 20:48:19 EDT 2026 prod"
PAGES = ("16:15", "17:05", "18:40", "20:00")


def group(symbol="EX.A", venue="NYSE", *, previous=True, pages=PAGES):
    records = []
    for n, tm in enumerate(pages):
        seq = 100 * (n + 1)
        old = "_06/08/2026" if previous else "_"
        prices = "5.015000,0.000000,0.000000" if previous else "8.000000,9.000000,7.000000"
        market_prices = "5.015000,5.100000,5.100000" if previous else prices
        opening = "5.100000" if previous else "7.250000"
        total = f"{n+3}.593501" if previous else "108.000000"
        other = f"{n+1}.593501" if previous else "2.000000"
        size = "2.000000" if previous else "106.000000"
        records.extend([
            f"FractionalConsolidatedEODSummary,_{tm}:00.,_{seq},{symbol},Equity,{venue},"
            f"{old},{prices},,{total}, ,{venue},0,2,",
            f"FractionalParticipantEODSummary,_{tm}:00.01,_{seq+1},{symbol},Equity,FINRA,"
            f"_,0.000000,0.000000,0.000000,0.000000,{other},,,,, ",
            f"FractionalParticipantEODSummary,_{tm}:00.02,_{seq+2},{symbol},Equity,{venue},"
            f"{old},{market_prices},{opening},{size},,,,,0+",
        ])
    return records


def file(lines, stamp=STAMP):
    return ("\n".join([stamp, HEADER, *lines, f"total {len(lines)}"]) + "\n").encode("ascii")


def changed(lines, i, col, value):
    fields = lines[i].split(",")
    fields[col] = value
    return [*lines[:i], ",".join(fields), *lines[i+1:]]


class SummaryTests(unittest.TestCase):
    def test_previous_price_and_when_issued_are_distinct(self):
        data = file(group("AB", "ARCA") + group("EX.A") + group("EXw", previous=False))
        expected = {
            "EX.A": Summary("2026-06-08", D("5.015"), D("6.593501"), None, None, None, 24),
            "EXw": Summary("", D(8), D(108), D("7.25"), D(9), D(7), 36),
        }
        with localcontext() as context:
            context.prec = 5
            for raw in (data, data.replace(b"\n", b"\r\n")):
                self.assertEqual(parse(raw, DAY, {"EX.A": "NYSE", "EXw": "NYSE"}), expected)
        self.assertEqual(parse(data, DAY, {"EX.A": "ARCA", "EXW": "NYSE", "EX.V": "NYSE",
                                           "EX/A": "NYSE", "AB": "NYSE"}), {})

    def test_early_close_and_holiday(self):
        raw = file(group(pages=("13:15", "14:05", "15:40", "17:00")),
                   "Fri Nov 27 17:45:00 EST 2026 prod")
        self.assertIn("EX.A", parse(raw, "2026-11-27", {"EX.A": "NYSE"}))
        with self.assertRaises(ValueError):
            parse(raw.replace(b"Fri Nov 27", b"Thu Nov 26"), "2026-11-26", {"EX.A": "NYSE"})

    def test_last_batch_must_reach_the_end_of_extended_hours(self):
        for day, stamp, pages, early in (
            (DAY, STAMP, PAGES, "19:59:59"),
            ("2026-12-24", "Thu Dec 24 17:45:20 EST 2026 prod", ("13:15", "14:05", "15:40", "17:00"), "16:59:59"),
            ("2026-12-29", "Tue Dec 29 20:45:22 EDT 2026 prod", PAGES, "19:59:59"),
        ):
            raw = file(group(pages=pages), stamp)
            cutoff = pages[-1] + ":00"
            hour = pages[-1][:2]
            for last in (early, cutoff, f"{hour}:00:20", f"{hour}:06:37"):
                with self.subTest(day=day, last=last):
                    data = raw.replace(("_" + cutoff).encode(), ("_" + last).encode())
                    if last == early:
                        with self.assertRaises(ValueError):
                            parse(data, day, {"EX.A": "NYSE"})
                    else:
                        self.assertIn("EX.A", parse(data, day, {"EX.A": "NYSE"}))

    def test_bad_envelope_or_incomplete_batches_even_for_unrequested_symbol(self):
        rows = group()
        data = file(rows)
        for raw in (b"", data[:-5], data + b"extra\n", data.replace(b"total 12", b"total 14"),
                    data.replace(b"prod", b"test"), data.replace(b"Jun  9", b"Jun  8"),
                    data.replace(b"Tue", b"Mon"), data.replace(b"lowPrice", b"other"),
                    data.replace(b"_16:15", b"_15:59"), data.replace(b"_17:05", b"_18:40"),
                    data.replace(b"_200", b"_100").replace(b"_201", b"_101").replace(b"_202", b"_102"),
                    file(rows + group("OTHER", pages=("16:15", "17:10", "18:40", "20:00"))),
                    file(rows[:-3]), file(rows + rows), file(rows[:-1]), file(rows + rows[-1:]),
                    file(rows[:3] + rows[6:9] + rows[3:6] + rows[9:]), file([])):
            with self.subTest(last=raw[-50:]), self.assertRaises(ValueError):
                parse(raw, DAY, {"OTHER": "NYSE"})

    def test_wrong_columns_missing_participant_and_inconsistent_market_totals(self):
        rows = group()
        for i, col, bad in ((0, 15, "1"), (0, 10, "8.000000"),
                            (0, 11, "3.593500"), (1, 11, "NaN"), (2, 11, "-2.000000"),
                            (1, 1, "_17:05:00.01"), (1, 2, "_999"), (1, 3, "EX.B"),
                            (2, 4, "Bond"), (2, 5, "FINRA"), (3, 3, "EX.B"), (2, 12, "9"),
                            (3, 6, "_02/30/2026"), (9, 7, "9,0"), (10, 11, "4.5935011")):
            with self.subTest(i=i, col=col, bad=bad), self.assertRaises(ValueError):
                parse(file(changed(rows, i, col, bad)), DAY, {"EX.A": "NYSE"})

    def test_disputed_venue_is_local_even_when_the_symbol_is_not_requested(self):
        rows = group("NTEST")
        both = changed(changed(rows, 0, 5, "ARCA"), 3, 5, "ARCA")
        moved = changed(changed(rows, 9, 13, "ARCA"), 9, 5, "ARCA")
        peers = {"AA": "NYSE", "OK": "NYSE"}
        for bad in (both, moved, changed(rows, 0, 13, "ARCA"), changed(rows, 9, 13, "ARCA")):
            data = file(group("AA") + bad + group("OK"))
            for requested in (peers, dict(peers, NTEST="ARCA"), dict(peers, NTEST="NYSE")):
                self.assertEqual(set(parse(data, DAY, requested)), set(peers))
            self.assertEqual(parse(file(bad), DAY, {"NTEST": "NYSE"}), {})

    def test_venue_disagreement_cannot_hide_a_broken_file(self):
        mixed = changed(group("NTEST"), 0, 5, "ARCA")
        for bad in (mixed[:-3], changed(mixed, 3, 3, "OTHER"), changed(mixed, 0, 11, "1.000000"),
                    changed(mixed, 1, 2, "_999"), changed(mixed, 6, 1, "_17:05:00.01")):
            with self.assertRaises(ValueError):
                parse(file(bad + group("OK")), DAY, {"OK": "NYSE"})
        with self.assertRaises(ValueError):
            parse(file(mixed + group("OK")).replace(b"total 24", b"total 23"), DAY, {"OK": "NYSE"})

    def test_previous_price_must_be_positive_old_and_unchanged(self):
        self.assertEqual(parse(file(group()).replace(b"Equity", b"Bond"), DAY, {"EX.A": "NYSE"}), {})
        for col, value in ((6, "_"), (6, "_06/09/2026"), (6, "_06/10/2026"),
                           (6, "_06/05/2026"), (7, "5.010000"), (8, "5.000000"),
                           (9, "5.015000")):
            rows = changed(group(), 6, col, value) + group("OK")
            with self.subTest(col=col, value=value):
                self.assertEqual(set(parse(file(rows), DAY, {"EX.A": "NYSE", "OK": "NYSE"})),
                                 {"OK"})
        for col, value in ((6, "_06/07/2026"), (6, "_06/09/2026"), (6, "_06/10/2026"),
                           (7, "0.000000")):
            rows = group()
            for i in range(0, len(rows), 3):
                rows = changed(rows, i, col, value)
            self.assertEqual(parse(file(rows), DAY, {"EX.A": "NYSE"}), {})
        rows = group()
        for i in (0, 1, 2):
            rows = changed(rows, i, 11, "0.000000")
        self.assertEqual(parse(file(rows), DAY, {"EX.A": "NYSE"}), {})

    def test_only_matching_nyse_when_issued_with_stable_full_prices(self):
        for symbol, venue in (("EX", "NYSE"), ("EXw", "ARCA"), ("EXW", "NYSE")):
            data = file(group(symbol, venue, previous=False))
            self.assertEqual(parse(data, DAY, {symbol: venue}), {})
        for edits in ([(5, 6, "_06/08/2026")], [(5, 10, "7.260000")], [(6, 8, "9.010000")],
                      [(11, 5, "ARCA")], [(8, 7, "8.010000")], [(9, 6, "_06/08/2026")],
                      [(3, 11, "109.000000"), (4, 11, "3.000000")],
                      [(5, 11, "0.000000"), (4, 11, "108.000000")],
                      [(i, 10, "9.010000") for i in (2, 5, 8, 11)],
                      [(i, 11, "108.500000" if i % 3 == 0 else "2.500000")
                       for i in range(12) if i % 3 != 2]):
            rows = group("EXw", previous=False)
            for edit in edits:
                rows = changed(rows, *edit)
            with self.subTest(edits=edits):
                self.assertEqual(parse(file(rows), DAY, {"EXw": "NYSE"}), {})
