"""Isolated data roots, dated identity and offline export regressions."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import daily_store as store
import market_paths
import market_snapshot
import read_daily
import security_master as ids
from test_screen_data import save_events
from test_updates import BASE, NEXT, fixture, make_bar


def isolated(module):
    """Also isolate older implementations which captured DB in argument defaults."""
    spec = importlib.util.spec_from_file_location("_test_" + module.__name__, module.__file__)
    copy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(copy)
    return copy


class DatasetTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.data = root / "backup"
        self.files = fixture(self.data)
        self.db = self.data / "updates/daily.sqlite3"
        self.other = root / "default/updates/daily.sqlite3"
        self.enterContext(patch.object(store, "DB", self.other))
        self.enterContext(patch.object(market_paths, "DB", self.other))
        self.snapshot = isolated(market_snapshot).Snapshot
        self.reader = isolated(read_daily)
        self.listings = {"s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
                         "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}
        self.book = ids.observe(self.db, BASE, self.listings)

    def append(self, path, *keys, price=11):
        with store.connect(path, write=True) as db:
            bars = [make_bar(key, NEXT, price) for key in keys]
            self.assertEqual(store.append(db, NEXT, bars, set(keys)), len(keys))

    def test_cold_hash_does_not_bind_a_replacement_to_the_old_identity(self):
        path = self.data / "sample.py"
        stale = (1, 2, 3, 4, 5)
        with patch.object(store, "file_identity", return_value=stale):
            for raw in (b"one", b"two"):
                path.write_bytes(raw)
                self.assertEqual(store.file_hash(path), hashlib.sha256(raw).hexdigest())

    def test_explicit_root_isolates_updates_and_identity_but_allows_install_override(self):
        self.append(self.db, "i:SPX", "s:AAPL")
        expected = self.snapshot(self.db, data_dir=self.data)
        for populated in (False, True):
            if populated:
                ids.observe(self.other, BASE, {**self.listings, "s:AAPL": dict(
                    name="Other Inc.", category="other", exchange_code="N")})
                self.append(self.other, "s:AAPL", price=78)
            with self.subTest(populated=populated):
                actual = self.snapshot(data_dir=self.data)
                self.assertEqual(actual.dbfile, self.db)
                self.assertEqual(actual.catalog[0], expected.catalog[0])
                self.assertEqual(actual.items["i:SPX"]["last"], NEXT)
                self.assertEqual(actual.items["s:AAPL"]["securityId"], self.book["s:AAPL"].sid)
            for method in (self.reader.bars, self.reader.source_bars):
                with self.subTest(populated=populated, method=method.__name__):
                    self.assertEqual(method("AAPL", data_dir=self.data),
                                     method("AAPL", dbfile=self.db, data_dir=self.data))
        self.assertEqual(self.snapshot(self.other, data_dir=self.data).items["s:AAPL"]["close"], 78)

    def test_audit_cli_fingerprints_the_requested_dataset(self):
        self.append(self.db, "i:SPX")
        home = self.data / "screening"
        home.mkdir()
        save_events(home, end=BASE)
        result = self.data / "audit.json"
        args = ["audit_market.py", "--data", str(self.data), "--output", str(result)]
        with patch.object(market_snapshot, "Snapshot", self.snapshot), patch.object(sys, "argv", args), \
             contextlib.redirect_stdout(io.StringIO()):
            runpy.run_module("audit_market", run_name="__main__")
        data = json.loads(result.read_bytes())["dataset"]
        self.assertEqual((data["version"], data["directoryDay"], data["asof"]), (1, BASE, NEXT))
        self.assertEqual(data["files"], {key: store.file_hash(path) for key, (path, _) in self.files.items()})

    def test_export_uses_only_the_effective_issue_and_surfaces_unresolved_changes(self):
        key = "s:AAPL"
        def read(**options):
            columns, rows = self.reader.bars("AAPL", dbfile=self.db, data_dir=self.data, **options)
            return [dict(zip(columns, row, strict=True)) for row in rows]

        original, = read()
        new = dict(name="Synthetic Preferred Shares", category="preferred", exchange_code="N")
        held = ids.observe(self.db, NEXT, {**self.listings, key: new})
        waiting, = read()
        sid = ids.resolve(self.db, key, expected_id=held[key].sid, expected_name=new["name"],
                          effective=NEXT, new_issue=True, evidence="https://example.invalid/reissue")
        self.append(self.db, key)
        item = self.snapshot(self.db, data_dir=self.data).items[key]
        self.assertEqual(read(end=BASE), [])
        latest, = read()
        self.assertEqual(latest["asset_type"], item["category"])
        self.assertEqual((str(latest["date_et"]), latest["security_id"]), (item["first"], sid))
        self.assertEqual((original["asset_type"], original["security_id"]),
                         ("equity_candidate", self.book[key].sid))
        self.assertNotEqual(original["security_id"], latest["security_id"])
        self.assertEqual(waiting["identity_issue"], held[key].status)
        self.assertFalse(waiting["security_id"])
        self.assertFalse(latest["identity_issue"])

    def test_legacy_fields_survive_without_an_identity_ledger_and_indices_do_not_change(self):
        home = self.data / "screening"
        home.mkdir()
        save_events(home, end=NEXT)
        self.append(self.other, "s:AAPL", "i:SPX")
        original = ["symbol", "date_et", "open", "high", "low", "close", "volume", "source",
                    "asset_type", "adjustment"]
        for basis in ("source", "forward", "backward"):
            with self.subTest(basis=basis):
                columns, rows = self.reader.bars("AAPL", dbfile=self.other, data_dir=self.data, basis=basis)
                factors = [] if basis == "source" else ["price_factor", "volume_factor", "review_notes"]
                self.assertEqual(columns, original + ["zero_volume"] + factors + ["security_id", "identity_issue"])
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[-1][6], 12345)
                self.assertEqual(rows[-1][columns.index("asset_type")], "equity_candidate")
                self.assertEqual(rows[-1][-2:], (None, ids.UNRESOLVED))
        cols, _ = self.reader.bars("SPX", dbfile=self.other, data_dir=self.data, index=True)
        self.assertEqual(cols, original + ["review_close"])
