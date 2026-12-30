"""Restore a synthetic archive into a second, independent data root."""
import csv
from dataclasses import replace
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest

import duckdb

import daily_store as store
import install_decade as install
import read_daily
from market_sessions import sessions
from corporate_actions import read_table
import security_master as identities
from test_updates import BASE, NEXT, make_bar


class RestoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.data, self.stage = root / "data", root / "candidate"
        self.file = self.data / "updates/daily.sqlite3"
        self.report = self.stage / "reports"
        self.report.mkdir(parents=True)
        days = [d for d, _ in sessions("2016-12-25", 2026) if "2016-12-25" <= d <= BASE]
        self.days = days
        (self.report / "sessions.csv").write_text("date_et\n" + "\n".join(days), encoding="utf8")
        (self.report / "stocks.csv").write_text(
            "symbol,name,category,exchange_code,first_day,last_day,bars,zero_volume\n"
            f"AAPL,Demo Common,equity_candidate,Q,{days[0]},{BASE},{len(days)},0\n", encoding="utf8")
        (self.report / "indices.csv").write_text(
            "symbol,first_day,last_day,bars,missing_sessions\n"
            f"SPX,{days[0]},{BASE},{len(days)},0\n", encoding="utf8")
        (self.report / "index_audit.csv").write_text("symbol,launch_in_window,sqlite_rows\nSPX,,0\n",
                                                       encoding="utf8")
        (self.report / "index_non_xnys.csv").write_text("symbol,date_et\n", encoding="utf8")
        (self.stage / "代码覆盖表.csv").write_text(
            "代码,类型,证券名称\nSPX,指数,SP500\nAAPL,证券,Demo Common\n", encoding="utf8")
        self.write_prices(self.stage, days)
        self.stock = dict(name="Demo Common", category="equity_candidate", exchange_code="Q")

    def write_prices(self, folder, days, *, index=False):
        folder.mkdir(exist_ok=True, parents=True)
        with duckdb.connect() as db:
            for sym, kind, flag, name, volume in [
                    ("AAPL", "equity_candidate", "zero_volume", install.STOCKS, 120),
                    ("SPX", "index", "review_close", install.INDICES, None)]:
                if index and kind != "index":
                    continue
                db.execute(f"""COPY (SELECT ? AS symbol,unnest(?)::DATE date_et,10 AS open,
                    12 AS high,9 AS low,11 AS close,?::DOUBLE AS volume,? AS asset_type,
                    'test' AS source,false AS {flag}) TO ? (FORMAT PARQUET)""",
                           [sym, days, volume, kind, str(folder / name)])

    def test_reused_symbol_must_not_inherit_history(self):
        for changed in ({"name": "Another Issuer"}, {"category": "preferred"}, {"exchange_code": "N"}):
            with self.subTest(changed=changed):
                target = self.data / str(next(iter(changed))) / "updates/daily.sqlite3"
                identities.observe(target, NEXT, {"s:AAPL": dict(self.stock, **changed)})
                with self.assertRaisesRegex(ValueError, "AAPL.*身份"):
                    install.validate(self.stage, target)

    def test_prepare_rejects_mixed_builds_before_overwriting_anything(self):
        base = self.data / "ten_year"
        stocks, indices = base / "stocks", base / "indices"
        stocks.mkdir(parents=True)
        indices.mkdir()
        shutil.copy2(self.stage / install.STOCKS, stocks)
        shutil.copy2(self.stage / install.INDICES, indices)
        shutil.copy2(self.report / "sessions.csv", stocks)
        (stocks / "stocks.csv").write_text(
            "symbol,name,category,exchange_code,first_day,last_day,bars,zero_volume,traded_days,source\n"
            f"AAPL,Demo Common,equity_candidate,Q,{self.days[0]},{BASE},{len(self.days)},0,1,test\n",
            encoding="utf8")
        (stocks / "identity_exclusions.csv").write_text("symbol\n", encoding="utf8")
        (stocks / "validation.json").write_text(json.dumps({
            "sha256": install.sha(stocks / install.STOCKS),
            "catalog_sha256": install.sha(stocks / "stocks.csv")}), encoding="utf8")
        for name in ("index_audit.csv", "index_non_xnys.csv"):
            shutil.copy2(self.report / name, indices)
        (indices / "indices.csv").write_text(
            "symbol,source,first_day,last_day,bars,missing_sessions\n"
            f"SPX,test,{self.days[0]},{BASE},{len(self.days)},0\n", encoding="utf8")
        for name in ("index_gaps", "index_crosscheck", "index_sources", "index_disagreements"):
            (indices / (name + ".csv")).write_text("symbol,date_et\n", encoding="utf8")
        (indices / "summary.json").write_text(json.dumps({
            "sha256": {p.name: install.sha(p) for p in indices.iterdir()}}), encoding="utf8")
        target = self.data / "preview"
        target.mkdir()
        install.prepare(base, target)
        self.assertEqual(install.validate(target, self.file)["total"], len(self.days) * 2)
        for file in (stocks / "stocks.csv", indices / "indices.csv", indices / "index_audit.csv",
                     indices / install.INDICES):
            with self.subTest(file=file.name):
                original = file.read_bytes()
                file.write_bytes(original + b" ")
                with self.assertRaisesRegex(ValueError, "快照与"):
                    install.prepare(base, target)
                file.write_bytes(original)
                self.assertFalse((self.data / install.STOCKS).exists())

    def test_never_drop_the_target_tail_even_if_the_name_matches(self):
        identities.observe(self.file, NEXT, {"s:AAPL": self.stock})
        self.write_prices(self.data, [NEXT])
        before = install.sha(self.data / install.STOCKS)
        with self.assertRaisesRegex(ValueError, "AAPL.*倒退"):
            install.validate(self.stage, self.file)
        self.assertEqual(install.sha(self.data / install.STOCKS), before)

    def test_documented_rename_is_continuous_but_a_reissue_is_not(self):
        for reissue in (False, True):
            with self.subTest(reissue=reissue):
                file = self.data / str(reissue) / "updates/daily.sqlite3"
                identities.observe(file, BASE, {"s:AAPL": self.stock})
                first = identities.directory(file)[1]["s:AAPL"]
                identities.observe(file, NEXT, {"s:AAPL": dict(self.stock, name="Changed Common")})
                identities.resolve(file, "s:AAPL", expected_id=first.sid, expected_name="Changed Common",
                                   effective=NEXT, new_issue=reissue, evidence="https://example.invalid/change")
                if reissue:
                    with self.assertRaisesRegex(ValueError, "AAPL.*身份"):
                        install.validate(self.stage, file)
                else:
                    self.assertEqual(install.validate(self.stage, file)["identityChecks"], 1)

    def test_legacy_increment_without_identity_cannot_be_mislabeled(self):
        with store.connect(self.file, write=True) as db:
            store.append(db, NEXT, [make_bar("s:AAPL", NEXT)], {"s:AAPL"})
        with self.assertRaisesRegex(ValueError, "AAPL.*身份"):
            install.validate(self.stage, self.file)
        old = self.data / "reports/stocks.csv"
        old.parent.mkdir(exist_ok=True)
        old.write_text("symbol,name,category,exchange_code\nAAPL,Other,equity_candidate,Q\n",
                       encoding="utf8")
        with self.assertRaisesRegex(ValueError, "AAPL.*身份"):
            install.validate(self.stage, self.file)

    def test_old_trade_in_the_middle_cannot_silently_disappear(self):
        identities.observe(self.file, NEXT, {"s:AAPL": self.stock})
        self.write_prices(self.data, [self.days[3], BASE])
        self.write_prices(self.stage, self.days[:3] + self.days[4:])
        with self.assertRaisesRegex(ValueError, "丢失已成交日线"):
            install.validate(self.stage, self.file)

    def test_incomplete_master_cannot_hide_a_later_conflicting_listing(self):
        old = self.data / "reports/stocks.csv"
        old.parent.mkdir(parents=True)
        shutil.copy2(self.report / "stocks.csv", old)
        with store.connect(self.file, write=True) as db:
            db.execute("INSERT INTO listings VALUES ('s:AAPL',?,'New Issuer Preferred','preferred','N')", [NEXT])
            store.append(db, NEXT, [make_bar("s:AAPL", NEXT)], {"s:AAPL"})
        for has_master in [False, True]:
            if has_master:
                identities.observe(self.file, BASE, {"s:AAPL": self.stock})
            with self.subTest(master=has_master):
                with self.assertRaisesRegex(ValueError, "AAPL.*身份"):
                    install.validate(self.stage, self.file)
                with self.assertRaisesRegex(ValueError, "AAPL.*身份"):
                    install.Snapshot(self.file, data_dir=self.stage)
                columns, rows = read_daily.source_bars("AAPL", start=BASE, dbfile=self.file, data_dir=self.stage)
                self.assertEqual(len(rows), 2)
                for values in rows:
                    row = dict(zip(columns, values, strict=True))
                    self.assertIsNone(row["security_id"])
                    self.assertIsNone(row["asset_type"])
                    self.assertEqual(row["identity_issue"], identities.CATALOG_CONFLICT)
                with self.assertRaisesRegex(ValueError, "AAPL.*身份"):
                    read_daily.bars("AAPL", basis="forward", dbfile=self.file, data_dir=self.stage)
        with store.connect(self.file, write=True) as db:
            db.execute("UPDATE listings SET name='Demo Common',category='equity_candidate',exchange_code='Q'")
            db.commit()
        self.assertEqual(install.validate(self.stage, self.file)["identityChecks"], 1)

    def test_a_reported_gap_cannot_delete_an_existing_active_index_day(self):
        old = self.days[3]
        self.write_prices(self.data, [old, BASE], index=True)
        kept = self.days[:3] + self.days[4:]
        self.write_prices(self.stage, kept, index=True)
        (self.report / "indices.csv").write_text(
            "symbol,first_day,last_day,bars,missing_sessions\n"
            f"SPX,{kept[0]},{BASE},{len(kept)},1\n", encoding="utf8")
        (self.report / "index_gaps.csv").write_text(f"symbol,date_et\nSPX,{old}\n", encoding="utf8")
        with self.assertRaisesRegex(ValueError, f"丢失指数交易日 SPX {old}"):
            install.validate(self.stage, self.file)

    def test_same_issuer_extension_keeps_prior_bars_and_increment(self):
        identities.observe(self.file, NEXT, {"s:AAPL": self.stock})
        self.write_prices(self.data, [BASE])
        with store.connect(self.file, write=True) as db:
            store.append(db, NEXT, [make_bar("s:AAPL", NEXT)], {"s:AAPL"})
        result = install.validate(self.stage, self.file)
        self.assertEqual(result["total"], len(self.days) * 2 + 1)
        self.assertEqual(result["identityChecks"], 1)

    def index_tail(self, n):
        kept, tail = self.days[:-n], self.days[-n:]
        self.write_prices(self.stage, kept, index=True)
        source = self.stage / "source.sqlite3"
        with store.connect(source, write=True) as db:
            for d in tail:
                store.append(db, d, [make_bar("i:SPX", d)], {"i:SPX"})
            evidence = store.index_evidence(db, kept[0], BASE)
        metadata = [[d, *evidence["SPX", d]] for d in tail]
        (self.report / "indices.csv").write_text(
            "symbol,source,first_day,last_day,bars,missing_sessions\n"
            f"SPX,test,{kept[0]},{kept[-1]},{len(kept)},0\n", encoding="utf8")
        with (self.report / "index_audit.csv").open("w", newline="", encoding="utf8") as f:
            writer = csv.writer(f)
            writer.writerow(["symbol", "launch_in_window", "sqlite_rows", "sqlite_evidence"])
            writer.writerow(["SPX", "", n, json.dumps(metadata)])
        return tail

    def test_index_increment_must_match_every_date_price_and_source(self):
        first, middle, last = self.index_tail(3)
        original = [make_bar("i:SPX", d) for d in (first, middle, last)]
        for i, rows in enumerate([[], original[:-1], original[::2],
                                  [*original[:-1], make_bar("i:SPX", NEXT)],
                                  [*original[:-1], make_bar("i:SPX", last, 13)],
                                  [*original[:-1], replace(original[-1], source="other")], original]):
            file = self.data / str(i) / "updates/daily.sqlite3"
            with self.subTest(i=i), store.connect(file, write=True) as db:
                for bar in rows:
                    store.append(db, bar.day, [bar], {"i:SPX"})
                db.commit()
                if rows != original:
                    with self.assertRaisesRegex(ValueError, "SPX.*增量"):
                        install.validate(self.stage, file)
                else:
                    result = install.validate(self.stage, file)
                    self.assertEqual(result["total"], len(self.days) * 2)
                    self.assertEqual(result["indexCoverage"],
                                     dict(required=3, restored=3, baseMissing=[["SPX", d] for d in self.days[-3:]],
                                          mergedMissing=[]))

    def test_legacy_dependency_needs_rebuild_and_zip_shows_base_coverage(self):
        self.index_tail(1)
        (self.report / "index_audit.csv").write_text("symbol,launch_in_window,sqlite_rows\nSPX,,1\n",
                                                      encoding="utf8")
        with self.assertRaisesRegex(ValueError, "SPX.*逐日凭据"):
            install.validate(self.stage, self.file)
        (self.report / "stocks.csv").write_text("symbol,source,category\n", encoding="utf8")
        dest = self.stage / "codes.csv"
        install.catalog(self.report, dest)
        row, = read_table(dest)
        self.assertEqual(row["交易日缺数（含上市前）"], "1")
        self.assertIn("1 日依赖原库增量", row["覆盖情况"])

    def test_missing_raw_index_directory_preserves_only_the_target_index_label(self):
        self.index_tail(1)
        for name in ("indices.csv", "index_audit.csv"):
            path = self.report / name
            path.write_text(path.read_text(encoding="utf8").replace("SPX", "COR10D"), encoding="utf8")
        (self.report / "stocks.csv").write_text("symbol,source,category\n", encoding="utf8")
        (self.stage / "代码覆盖表.csv").write_text(
            "代码,类型,证券名称\nCOR10D,指数,Original Label\nCOR10D,证券,Another Company\n", encoding="utf8")
        dest = self.stage / "codes.csv"
        raw = self.stage / "raw"
        install.catalog(self.report, dest)
        self.assertEqual(read_table(dest)[0]["证券名称"], "Original Label")
        raw.mkdir()
        (raw / "index_directory.csv").write_text("Symbol,Description\nCOR10D,Latest Label\n", encoding="utf8")
        install.catalog(self.report, dest)
        self.assertEqual(read_table(dest)[0]["证券名称"], "Latest Label")
