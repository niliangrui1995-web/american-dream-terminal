"""Export starter and decade databases and exercise interrupted builds in temp roots."""
import contextlib
import csv
from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import build
import dataset_install
import duckdb
import export_daily
import init_data
import install_decade
import market_snapshot
from market_paths import INSTALL_MARKER
import read_daily
import universe
from test_dataset_integrity import isolated
import test_install_decade as decade
from test_updates import BASE, FakeFeeds, fixture, make_bar, utc


class StarterFeeds(FakeFeeds):
    def listings(self):
        return BASE, {"s:" + symbol: dict(name=symbol, category="equity_candidate", exchange_code="Q")
                      for symbol in ("AAPL", "WAIT", "MISS")}

    def stocks(self, day, keys):
        return [make_bar("s:AAPL", day), replace(make_bar("s:WAIT", day), volume=0)]

    def cboe(self, key, closes, latest, etag):
        return ([], "") if key == "i:VIX" else super().cboe(key, closes, latest, etag)

    def kaggle(self, key, days, latest):
        return [] if key == "i:VIX" else super().kaggle(key, days, latest)


class ExportTests(unittest.TestCase):
    def export(self, data):
        with patch.multiple(universe, DATA=data, REPORT=data / "reports"):
            exporter = isolated(export_daily)
            self.assertEqual(exporter.DATA, data)
            with contextlib.redirect_stdout(io.StringIO()):
                exporter.export()
        archive, = data.glob("*.zip")
        return archive

    def test_new_install_exports_all_base_rows_and_zero_or_missing_coverage(self):
        for n in (3, 5):
            with self.subTest(days=n), TemporaryDirectory() as temp:
                root = Path(temp)
                with contextlib.redirect_stdout(io.StringIO()):
                    init_data.bootstrap(root, n, utc("2026-12-27T11:00"), StarterFeeds)
                data = root / "data"
                with ZipFile(self.export(data)) as archive:
                    self.assertIsNone(archive.testzip())
                    entries = csv.DictReader(io.StringIO(archive.read("代码覆盖表.csv").decode("utf-8-sig")))
                    table = {r["代码"]: r for r in entries}
                    for key in ("indices/SPX.csv", "stocks/AAPL.csv", "stocks/WAIT.csv"):
                        self.assertEqual(len(archive.read(key).splitlines()), n + 1)
                    self.assertEqual(table["WAIT"]["零成交量条数"], str(n))
                    self.assertEqual(table["AAPL"]["行情来源"], "test")
                    for key in ("MISS", "VIX"):
                        self.assertEqual(table[key]["交易日缺数（含上市前）"], str(n))
                        self.assertEqual(table[key]["日线条数"], "0")
                self.assertEqual(market_snapshot.Snapshot(data_dir=data).items["s:AAPL"]["count"], n)

    def test_legacy_incomplete_reports_explain_all_missing_inputs_without_overwriting(self):
        with TemporaryDirectory() as temp:
            data = Path(temp)
            fixture(data)
            path = data / "代码覆盖表.csv"
            before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, r"sessions\.csv.*indices\.csv.*traded_days"):
                self.export(data)
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(list(data.glob("*.zip")))

    def test_decade_report_contract_still_exports(self):
        case = decade.RestoreTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        n = len(case.days)
        (case.report / "stocks.csv").write_text(
            "symbol,name,category,exchange_code,first_day,last_day,bars,zero_volume,source,traded_days\n"
            f"AAPL,Demo Common,equity_candidate,Q,{case.days[0]},{BASE},{n},0,test,{n}\n", encoding="utf8")
        (case.report / "indices.csv").write_text(
            "symbol,first_day,last_day,bars,missing_sessions,source\n"
            f"SPX,{case.days[0]},{BASE},{n},0,test\n", encoding="utf8")
        archive = self.export(case.stage)
        self.assertTrue(archive.name.startswith("十年"))
        with ZipFile(archive) as z:
            self.assertEqual(len(z.read("stocks/AAPL.csv").splitlines()), n + 1)
            self.assertEqual(len(z.read("indices/SPX.csv").splitlines()), n + 1)
            self.assertIn("index_audit.csv", z.namelist())


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(TemporaryDirectory())) / "data"
        fixture(self.data)
        reports = self.data / "reports"
        inputs = self.data / "normalized"
        inputs.mkdir()
        self.enterContext(patch.multiple(universe, DATA=self.data, REPORT=reports,
                                         TMP=inputs, RAW=self.data / "raw"))
        (reports / "listing.csv").write_text(
            "symbol,source_symbol,category,name,exchange_code,etf\nZZ,ZZ,equity_candidate,Demo,Q,N\n")
        (reports / "sessions.csv").write_text("date_et\n2026-12-24\n")
        (reports / "cboe_levels.csv").write_text("symbol,date_et,value\nVIX,2026-12-24,11\n")
        (reports / "sha256.txt").write_text("previous generation")
        (inputs / "broad.csv").write_text(
            "symbol,date_et,open,high,low,close\nSPX,2026-12-24,34,36,30,32\n")
        with duckdb.connect() as db:
            db.execute("""CREATE TABLE bars AS SELECT 'ZZ' AS symbol, DATE '2026-12-24' AS date_et,
                10::DOUBLE AS open, 11::DOUBLE AS high, 9::DOUBLE AS low, 10::DOUBLE AS close,
                100::DOUBLE AS volume, 'ayush' AS source""")
            db.execute("COPY bars TO ? (FORMAT PARQUET)", [str(inputs / "ayush_1d.parquet")])
            db.execute("COPY (FROM bars LIMIT 0) TO ? (FORMAT PARQUET)", [str(inputs / "secondary_1d.parquet")])
            db.execute("""COPY (SELECT 'VIX' AS symbol, date_et, open, high, low, close, NULL::DOUBLE AS volume,
                'cboe' AS source, 'index' AS asset_type, 'index_level' AS adjustment FROM bars)
                TO ? (FORMAT PARQUET)""", [str(inputs / "cboe_1d.parquet")])

    def hashes(self):
        return {p.relative_to(self.data).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.data.rglob("*") if p.is_file() and p.suffix != ".lock"}

    def execute(self):
        with contextlib.chdir(self.data), contextlib.redirect_stdout(io.StringIO()):
            runpy.run_module(build.__name__, run_name="__main__")

    def test_missing_indices_cannot_install_equities(self):
        (self.data / "normalized/cboe_1d.parquet").unlink()
        before = self.hashes()
        with self.assertRaises(duckdb.Error):
            self.execute()
        self.assertEqual(self.hashes(), before)

    def test_failure_while_writing_reports_keeps_every_previous_file(self):
        replace_file = Path.replace
        def fail(source, target):
            if target.name == "indices.csv":
                raise OSError("disk full")
            return replace_file(source, target)

        before = self.hashes()
        with patch.object(Path, "replace", fail), self.assertRaisesRegex(OSError, "disk full"):
            self.execute()
        self.assertEqual(self.hashes(), before)

    def test_duplicate_index_detected_before_switch_even_with_python_optimizations(self):
        with (self.data / "normalized/broad.csv").open("a") as f:
            f.write("SPX,2026-12-24,34,36,30,32\n")
        before = self.hashes()
        with self.assertRaisesRegex(ValueError, "indices"):
            self.execute()
        self.assertEqual(self.hashes(), before)

    def test_interrupt_after_rename_rolls_the_entire_generation_back(self):
        replace_file = Path.replace
        switched = []
        def interrupt(source, target):
            result = replace_file(source, target)
            if target.parent == self.data and target.suffix == ".parquet":
                switched.append(target)
                if len(switched) == 2:
                    raise KeyboardInterrupt()
            return result

        before = self.hashes()
        with patch.object(Path, "replace", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute()
        self.assertEqual(self.hashes(), before)

    def test_success_switches_catalog_prices_and_recomputes_manifest(self):
        self.execute()
        result = market_snapshot.Snapshot(data_dir=self.data)
        self.assertEqual(set(result.items), {"s:ZZ", "i:SPX", "i:VIX"})
        with (self.data / "代码覆盖表.csv").open(encoding="utf-8-sig") as f:
            records = {r["代码"] for r in csv.DictReader(f)}
        self.assertEqual(records, {"ZZ", "SPX", "VIX"})
        hashes = self.hashes()
        expected = {p: hashes[p] for p in ("美股日线.parquet", "指数日线.parquet", "代码覆盖表.csv")}
        lines = (self.data / "reports/sha256.txt").read_text(encoding="utf8").splitlines()
        self.assertEqual({name: digest for digest, name in (line.split(" ", 1) for line in lines)}, expected)

    def test_decade_install_archives_previous_manifest_and_replaces_it(self):
        stage = self.data / "ten_year/candidate"
        stage.mkdir(parents=True)
        fixture(stage)
        backup = self.data / "ten_year/before-test"
        install_decade.replace_checked(stage, self.data, backup)
        self.assertEqual((backup / "reports/sha256.txt").read_text(), "previous generation")
        lines = (self.data / "reports/sha256.txt").read_text(encoding="utf8").splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            digest, name = line.split(" ", 1)
            self.assertEqual(digest, dataset_install.sha(self.data / name))

    def test_second_interruption_preserves_recoverable_backup_and_readers_fail_closed(self):
        stage = self.data / "ten_year/candidate"
        stage.mkdir(parents=True)
        fixture(stage)
        backup = self.data / "ten_year/before-failure"
        old = self.hashes()
        (stage / "reports/stocks.csv").write_text("new stocks")
        (stage / "代码覆盖表.csv").write_text("new catalog")
        replace_file = Path.replace
        def interrupt(source, target):
            if target == self.data / "代码覆盖表.csv":
                raise KeyboardInterrupt()
            if source.is_relative_to(backup):
                raise OSError("recovery interrupted")
            return replace_file(source, target)

        with patch.object(Path, "replace", interrupt), self.assertRaisesRegex(OSError, "recovery interrupted"):
            install_decade.replace_checked(stage, self.data, backup)
        self.assertTrue((self.data / INSTALL_MARKER).exists())
        with self.assertRaisesRegex(ValueError, "切换未完成"):
            market_snapshot.Snapshot(data_dir=self.data)
        with self.assertRaisesRegex(ValueError, "切换未完成"):
            read_daily.bars("AAPL", data_dir=self.data)
        dataset_install.recover(self.data)
        dataset_install.recover(self.data)
        self.assertFalse((self.data / INSTALL_MARKER).exists())
        self.assertEqual(market_snapshot.Snapshot(data_dir=self.data).items["s:AAPL"]["close"], 10)
        restored = self.hashes()
        self.assertEqual({k: v for k, v in restored.items() if not k.startswith("ten_year/")},
                         {k: v for k, v in old.items() if not k.startswith("ten_year/")})

    def test_recovery_refuses_to_modify_an_unrelated_file(self):
        original = self.data / "normalized/broad.csv"
        before = original.read_bytes()
        marker = self.data / INSTALL_MARKER
        marker.write_text(json.dumps(dict(backup="ten_year/before-test", files={
            "normalized/broad.csv": [None, dataset_install.sha(original)]})), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "清单"):
            dataset_install.recover(self.data)
        self.assertEqual(original.read_bytes(), before)
