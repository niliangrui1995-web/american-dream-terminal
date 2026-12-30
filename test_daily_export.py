"""Basis selection and auditability in CLI and offline exports."""
import csv
from datetime import timedelta
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
from zipfile import ZipFile

import duckdb
import numpy as np

from export_daily import export_actions
from market_sessions import session_close
from read_daily import bars
from screen_data import save_json
from test_market_cap import feed, quote
from test_screen_data import DAY, DAYS, save_events


class DailyExportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.home = self.data / "screening"
        self.home.mkdir()
        self.file = self.data / "美股日线.parquet"
        self.dbfile = self.data / "updates.sqlite"
        save_events(self.home, [("ZZ", DAYS[2], "2:1")], [("ZZ", DAYS[1], 1)])
        with duckdb.connect() as db:
            db.execute("""CREATE TABLE raw(symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE,
                low DOUBLE, close DOUBLE, volume DOUBLE, adjustment VARCHAR)""")
            db.executemany("INSERT INTO raw VALUES ('ZZ',?,?,?,?,?,?,'unknown')",
                           [(d, p, p, p, p, v) for d,p,v in zip(
                               DAYS, [100, 98, 49, 50], [1000, 0, 2000, 4000], strict=True)])
            db.execute("COPY raw TO ? (FORMAT PARQUET)", [str(self.file)])

    def read(self, **kwargs):
        fields, rows = bars("zz", dbfile=self.dbfile, data_dir=self.data, **kwargs)
        return [dict(zip(fields, row, strict=True)) for row in rows]

    def test_complete_basis_before_date_slice(self):
        self.assertEqual(len(self.read()), 4)
        adjusted = self.read(basis="forward")
        self.assertEqual(len(adjusted), 3)
        self.assertEqual([r["volume"] for r in adjusted], [2000, 2000, 4000])
        np.testing.assert_allclose([r["close"] for r in adjusted], [49, 49, 50])
        self.assertEqual(self.read(end=DAYS[1], basis="forward"), adjusted[:1])
        rear = self.read(basis="backward")
        self.assertEqual(self.read(start=DAYS[2], basis="backward"), rear[1:])
        self.assertAlmostEqual(rear[0]["close"], 100)
        self.assertAlmostEqual(rear[-1]["close"], 50/.49)
        with self.assertRaises(ValueError):
            self.read(index=True, basis="forward")

    def test_zip_event_ledger_replays_forward_prices(self):
        path = self.data / "case.zip"
        with duckdb.connect() as db, ZipFile(path, "w") as archive:
            export_actions(db, archive, self.data, stock=self.file, home=self.home)
        with ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(json.loads(archive.read("action_manifest.json"))["baseThrough"], DAY)
            steps = list(csv.DictReader(io.StringIO(archive.read("company_actions.csv").decode("utf-8-sig"))))
        self.assertEqual([r["type"] for r in steps], ["cash", "split"])
        np.testing.assert_allclose([float(r["price_multiplier"]) for r in steps], [.98, .5])
        self.assertEqual([r["effective_bar"] for r in steps], DAYS[1:3])

    def test_newer_ledger_does_not_restate_cash_in_an_older_archive(self):
        with duckdb.connect() as db:
            db.execute("CREATE TABLE prices AS SELECT * REPLACE (1000 AS volume) FROM read_parquet(?) "
                       "WHERE date_et<=?::DATE", [str(self.file), DAYS[1]])
            db.execute("COPY prices TO ? (FORMAT PARQUET)", [str(self.file)])
        self.assertEqual([r["close"] for r in self.read(basis="forward")], [98, 98])
        path = self.data / "earlier.zip"
        with duckdb.connect() as db, ZipFile(path, "w") as archive:
            export_actions(db, archive, self.data, stock=self.file, home=self.home)
        with ZipFile(path) as archive:
            records = csv.DictReader(io.StringIO(archive.read("company_actions.csv").decode("utf-8-sig")))
            event, = records
            self.assertEqual(event["type"], "cash")
            self.assertEqual(float(event["cash_per_share"]), 2.)
            self.assertEqual(float(event["price_multiplier"]), .98)

    def test_adjusted_queries_only_apply_validated_volume_for_same_issue_and_raw_close(self):
        with duckdb.connect() as db:
            db.execute("CREATE TABLE prices AS SELECT *, 'ayush' AS source FROM read_parquet(?)",
                       [str(self.file)])
            db.execute("COPY prices TO ? (FORMAT PARQUET)",[str(self.file)])
        issue = SimpleNamespace(sid="one", start=DAYS[0], status="", name="Demo Common Stock")
        stamp = self.file.stat()
        raw = feed(quote("ZZ", issue.name, price="$50", volume="4016"), asof=DAY)
        digest = hashlib.sha256(raw).hexdigest()
        save_json(self.data/"market_caps/source.json", dict(day=DAY, verified=True, sha256=digest,
                  payload=raw.decode(), captured=(session_close(DAY)+timedelta(minutes=31)).isoformat()))
        save_json(self.data/"market_caps"/(DAY+".json"),
                  dict(source="Nasdaq",day=DAY,asOf=DAY,sourceSHA256=digest,files=[[stamp.st_size,stamp.st_mtime_ns]],
                       volumes={"s:ZZ":["one",50,4000,4016]}))
        with patch("security_master.directory", return_value=(DAY,{"s:ZZ":issue})):
            self.assertEqual(self.read()[-1]["volume"],4000)
            for basis in ("forward","backward"):
                self.assertEqual(self.read(basis=basis)[-1]["volume"],4016)
            issue.sid="other"
            self.assertEqual(self.read(basis="forward")[-1]["volume"],4000)

    def test_zip_blocks_cash_with_untraded_reference(self):
        # A non-traded day differs from the previous traded close.
        save_events(self.home, [], [("ZZ", DAYS[2], 1)])
        path = self.data / "case.zip"
        with duckdb.connect() as db, ZipFile(path, "w") as archive:
            export_actions(db, archive, self.data, stock=self.file, home=self.home)
        with ZipFile(path) as archive:
            steps = list(csv.DictReader(io.StringIO(archive.read("company_actions.csv").decode("utf-8-sig"))))
            notes = archive.read("action_review.csv").decode("utf-8-sig")
        self.assertFalse(any(step["type"] == "cash" for step in steps))
        self.assertIn("除息日前收缺少真实成交", notes)


if __name__ == "__main__":
    unittest.main()
