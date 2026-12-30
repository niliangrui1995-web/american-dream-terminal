"""Offline checks for ten-year index dates, identities, coverage and source selection."""

import hashlib
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import duckdb
import pandas as pd

import decade_indices as indices


class IndexQuotes(unittest.TestCase):
    def test_identity_zone_interval_and_array_lengths(self):
        meta = dict(symbol="^DJU", instrumentType="INDEX", exchangeTimezoneName="America/New_York",
                    dataGranularity="1d")
        quote = {key: [8.0] for key in indices.FIELDS}
        # 2023-01-04 00:00 UTC is still the prior trading day in New York.
        data = dict(meta=meta, timestamp=[1672790400], indicators={"quote": [quote]})

        def rows():
            return list(indices.yahoo_rows(json.dumps({"chart": {"result": [data]}}), "DJU"))

        self.assertEqual(rows(), [("2023-01-03", 8.0, 8.0, 8.0, 8.0)])
        for field, value in (("symbol", "^DJT"), ("instrumentType", "ETF"),
                             ("exchangeTimezoneName", "UTC"), ("dataGranularity", "1wk")):
            with self.subTest(field=field), patch.dict(meta, {field: value}), self.assertRaises(ValueError):
                rows()
        quote["high"] = []
        with self.assertRaises(ValueError):
            rows()

    def test_foreign_feed_field_order(self):
        row = ["2020-10-16", "10", "11", "12", "9", "0"]
        quote = {"qt": {"usNBI": ["", "", ".NBI"]}, "day": [row]}
        raw = json.dumps({"data": {"usNBI": quote}})
        self.assertEqual(list(indices.qq_rows(raw, "NBI")), [(row[0], "10", "12", "9", "11")])
        with self.assertRaises(ValueError):
            list(indices.qq_rows(raw.replace(".NBI", ".NDX"), "NBI"))

    def test_invalid_and_duplicate_rows_fail_closed(self):
        day = "2020-10-16"
        good = (day, 5, 6, 4, 5)
        bad = [(day, 5, 4, 6, 5), (day, 5, None, 4, 5), (day, 0, 6, 0, 5),
               ("2020-10-17", 5, 6, 4, 5)]
        problems = []
        actual = indices.prices("SPX", "naver", bad + [good], {day}, problems)
        self.assertEqual(actual, {day: good[1:]})
        self.assertEqual([v[3] for v in problems], ["invalid_ohlc_range", "missing_ohlc",
                                                     "nonpositive_level", "outside_market_session"])
        with self.assertRaises(ValueError):
            indices.prices("SPX", "naver", [good, good], {day}, [])
        conflict = (day, 5, 6, 4, 6)
        with self.assertRaises(ValueError):
            indices.prices("SPX", "tencent", [good, conflict], {day}, [])
        self.assertFalse(indices.reject_reason("COR3M", (-1, 1, -3, -2)))

    def test_publisher_holiday_exception_is_specific_to_vix(self):
        row = ("2023-01-16", 18, 20, 17, 19)
        for symbol, source, allowed in (("VIX", "cboe", True), ("VIX", "naver", False),
                                        ("VXD", "cboe", False), ("SPX", "naver", False)):
            actual = indices.prices(symbol, source, [row], set(), [])
            self.assertEqual(bool(actual), allowed)

    def test_close_only_never_becomes_ohlc(self):
        self.assertIsNone(indices.select_quote("RVX", {}, 19.73))
        flat = (15.0,) * 4
        self.assertEqual(indices.select_quote("VXD", {"cboe": flat}, 15.0), (*flat, "cboe_eod", False))
        chosen = indices.select_quote("SP600", {"yahoo": flat, "tencent": (14, 16, 13, 15)}, None)
        self.assertEqual(chosen, (14, 16, 13, 15, "tencent", False))

    def test_reference_selects_complete_source_without_splicing(self):
        stale = (100, 103, 95, 97)
        real = (100.3, 104, 96, 101.05)
        options = {"yahoo": stale, "tallac": real}
        self.assertIsNone(indices.select_quote("DJTA", options, 98))
        self.assertEqual(indices.select_quote("RUI", options, 101.05), (*real, "tallac", False))
        self.assertEqual(indices.select_quote("RUA", options, None, {"yahoo": -70, "tallac": .02}),
                         (*real, "tallac", False))
        self.assertIsNone(indices.select_quote("RUA", options, None, {"yahoo": -70, "tallac": 9}))

    def test_consensus_with_a_reference_disagreement_requires_review(self):
        bar = (101, 103, 99, 102)
        options = {"naver": bar, "tencent": bar}
        self.assertEqual(indices.select_quote("IXIC", options, 101), (*bar, "naver", True))
        self.assertIsNone(indices.select_quote("IXIC", {"naver": bar}, 101))

    def test_prior_close_misreported_as_daily_high(self):
        true = (90, 92, 87, 91)
        stale = (90, 100, 87, 91)
        options = {"naver": true, "tencent": stale, "yahoo": stale}
        self.assertEqual(indices.select_quote("NDX", options, 91, previous=100), (*true, "naver", False))

    def test_no_unverified_mapping(self):
        quotes = {str(i): (10, 12, 8, 11) for i in range(120)}
        with self.assertRaises(ValueError):
            indices.check_feeds("DJUA", {"yahoo": quotes}, {"fred_DJUA": {d: 110 for d in quotes}})


class IndexSnapshot(unittest.TestCase):
    def test_live_separation_and_sqlite_overlap(self):
        dates = ["2023-04-21", "2023-04-24", "2023-04-25", "2023-04-26"]
        calendar = type("Calendar", (), {"sessions": pd.DatetimeIndex(dates)})()
        quotes = {d: (10, 12, 8, 11) for d in dates[:3]}
        feeds = {"VIX1D": {"cboe": quotes}}
        with TemporaryDirectory() as root:
            data = Path(root)
            dest = data / "ten_year" / "indices"
            updates = data / "updates" / "daily.sqlite3"
            updates.parent.mkdir()
            db = sqlite3.connect(updates)
            db.execute("CREATE TABLE bars(ticker TEXT,day TEXT,open REAL,high REAL,low REAL,close REAL,source TEXT)")
            db.execute("INSERT INTO bars VALUES ('i:VIX1D','2023-04-25',10,12,8,11,'cboe'),"
                       " ('s:VIX1D','2023-04-24',1,2,1,2,'stock')")
            db.commit()
            db.close()
            before = updates.read_bytes()
            with (patch.multiple(indices, DATA=data, OUT=dest, SYMBOLS=["VIX1D"]),
                  patch.object(indices.xc, "get_calendar", return_value=calendar),
                  patch.object(indices, "feeds", return_value=feeds),
                  patch.object(indices, "references", return_value={"VIX1D": {}})):
                summary = indices.build(offline=True)
            self.assertEqual(updates.read_bytes(), before)
            self.assertFalse((data / "指数日线.parquet").exists())
            self.assertEqual([summary[k] for k in ("live", "prelaunch", "missing", "sqlite_rows")], [1, 1, 1, 1])
            proof = json.loads(pd.read_csv(dest / "index_audit.csv").iloc[0].sqlite_evidence)
            self.assertEqual([p[:2] for p in proof], [[dates[2], "cboe"]])
            self.assertEqual(len(proof[0][2]), 64)
            for name in ("指数日线.parquet", "index_audit.csv", "indices.csv", "index_gaps.csv", "index_non_xnys.csv"):
                self.assertEqual(summary["sha256"][name], hashlib.sha256((dest / name).read_bytes()).hexdigest())
            with duckdb.connect() as con:
                for filename, expected in (("指数日线.parquet", dates[1]), ("index_prelaunch.parquet", dates[0])):
                    actual = con.execute("SELECT date_et::VARCHAR,volume,asset_type,adjustment FROM read_parquet(?)",
                                         [str(dest / filename)]).fetchall()
                    self.assertEqual(actual, [(expected, None, "index", "index_level")])
            self.assertEqual(pd.read_csv(dest / "index_gaps.csv").date_et.to_list(), [dates[-1]])

    def test_launch_boundaries_and_scope(self):
        self.assertEqual(len(indices.SYMBOLS), 39)
        self.assertEqual(indices.LAUNCH["COR10D"][0], "2022-03-18")
        self.assertEqual(indices.LAUNCH["VXSMH"][0], "2025-11-03")
        self.assertEqual(indices.LAUNCH["SPOTVOL"][0], "2024-03-14")
        # This provider's same-named SPOTVOL points to another index.
        self.assertNotIn("SPOTVOL", indices.YAHOO)


if __name__ == "__main__":
    unittest.main()
