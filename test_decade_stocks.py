"""Offline integration tests for the ten-year extension, using isolated files."""

import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

import decade_stocks as dec


class DecadeStockTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = db = duckdb.connect(config={"threads": 2})
        self.addCleanup(db.close)
        self.listing = self.root / "listing.csv"
        with self.listing.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(("symbol", "source_symbol", "category", "name", "exchange_code", "etf"))
            for symbol in ("EX.A", "EXB", "EXC", "EXD", "SPCX"):
                w.writerow((symbol, symbol.replace(".", "-"), "equity_candidate", symbol, "N", "N"))
        db.execute("SET VARIABLE start_date=?", [dec.START])
        db.execute("SET VARIABLE cut_date=?", [dec.CUT])
        db.execute("SET VARIABLE end_date=?", [dec.END])
        db.execute("SET VARIABLE excluded=?", [str(self.root / "pre_listing.parquet")])
        db.execute("""CREATE TEMP TABLE sessions AS
            SELECT date_et, row_number() OVER () AS idx FROM
            unnest([DATE '2016-12-27', DATE '2021-12-23', DATE '2021-12-27', DATE '2026-06-12']) t(date_et)""")
        db.execute("""CREATE TEMP TABLE raw(symbol VARCHAR, date_et DATE, open DOUBLE, high DOUBLE,
                  low DOUBLE, close DOUBLE, volume DOUBLE, source VARCHAR)""")
        db.executemany("INSERT INTO raw VALUES (?,?,10,12,8,10,?,?)", [
            ("EX-A", "2016-12-27", 100, "ayush"),
            ("EX-A", "2021-12-23", 0, "ayush"),
            ("EX-A", "2021-12-27", 90, "ayush"),
            ("EX-A", "2021-12-23", 45, "defeatbeta"),
            ("EXB", "2021-12-23", 200, "defeatbeta"),
            ("EXB", "2021-12-27", 100, "defeatbeta"),
            ("EXC", "2021-12-23", 100, "ayush"),
            ("EXC", "2021-12-27", 110, "market_history"),
            ("EXD", "2016-12-27", 100, "ayush"),
            ("EXD", "2021-12-27", 120, "ayush"),
            ("SPCX", "2016-12-27", 10, "ayush"),
            ("SPCX", "2021-12-27", 20, "ayush"),
            ("SPCX", "2026-06-12", 50, "ayush"),
        ])
        self.base = self.root / "base.parquet"
        self.write_base()

    def write_base(self):
        dec.output(self.db, """SELECT replace(symbol, '-', '.') AS symbol,date_et,open,high,low,close,volume,
             'equity_candidate' AS asset_type, source,'unknown' AS adjustment, volume=0 AS zero_volume
             FROM raw WHERE date_et >= DATE '2021-12-25' ORDER BY symbol,date_et""", self.base)

    def prepare(self):
        a, b = self.root / "a.parquet", self.root / "b.parquet"
        dec.output(self.db, "SELECT * FROM raw WHERE source='ayush'", a)
        dec.output(self.db, """SELECT symbol,date_et::VARCHAR AS report_date,open,high,low,close,volume
                   FROM raw WHERE source='defeatbeta'""", b)
        dec.setup(self.db, self.base, self.listing)
        sources = dec.normalize(self.db, a, b, self.root)
        dec.source_checks(self.db, sources, self.root)
        dec.candidate(self.db, self.root)

    def test_extend_with_same_source_and_clipped_identity(self):
        before = dec.sha256(self.base)
        self.prepare()
        path = self.root / "holds.csv"
        path.write_text("symbol,through_day,reason\nEXD,2021-12-23,identity pending\n")
        dec.release(self.db, self.root, path)
        result = dec.verify(self.db)
        self.assertEqual(result["added"], 3)
        self.assertEqual(result["held"], 1)
        self.assertEqual(result["baseline_removed"], 1)
        self.assertEqual(result["discrepancies"], 0)
        self.assertEqual(result["symbols"], 5)
        self.assertEqual(before, dec.sha256(self.base))
        self.assertEqual(self.db.execute("""SELECT symbol,bars,zero_volume FROM coverage
                            ORDER BY symbol""").fetchall(),
                         [("EX.A", 3, 1), ("EXB", 2, 0), ("EXC", 1, 0), ("EXD", 1, 0), ("SPCX", 1, 0)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM stocks WHERE date_et=DATE '2021-12-24'").fetchone()[0], 0)

    def test_reject_mismatched_ohlcv(self):
        self.db.execute("UPDATE raw SET close=11 WHERE symbol='EX-A' AND date_et=DATE '2021-12-27'")
        with self.assertRaisesRegex(ValueError, "overlap"):
            self.prepare()

    def partial_manifest(self, *, volume=50000, old_volume=100, high=13.425, title="EXB", low=7):
        self.prepare()
        day = "2021-12-27"
        a = self.root / "EXB.json"
        a.write_text(json.dumps({"code": 0, "data": {"usEXB.N": {
            "day": [[day, "10", "10", "13.43", str(low), "50000"]]
        }}}), encoding="utf-8")
        b = self.root / "EXB_stockanalysis.html"
        data = [[day], [10], [high], [low], [10], [4.45], [volume]]
        b.write_text(f"<title>Company ({title}) Stock Price History</title>" +
                     'cols:["t","o","h","l","c","a","v"],v:' + json.dumps(data), encoding="utf-8")
        manifest = self.root / "partial.csv"
        with manifest.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(("symbol", "date_et", "open", "high", "low", "close", "volume",
                             "source", "ticker", "path", "sha256", "url", "note", "second_path",
                             "second_sha256", "second_url", "old_open", "old_high", "old_low",
                             "old_close", "old_volume"))
            writer.writerow(("EXB", day, 10, 13.43, low, 10, 50000, "tencent", "usEXB.N", a.name,
                             dec.sha256(a), "test", "venue transfer", b.name, dec.sha256(b),
                             "https://stockanalysis.com/stocks/exb/history/", 10, 12, 8, 10, old_volume))
        return manifest

    def test_partial_keeps_precise_session_and_archives_original(self):
        path = self.partial_manifest()
        dec.release(self.db, self.root, partials=path)
        stats = dec.verify(self.db)
        self.assertEqual((stats["baseline_partial_replaced"], stats["discrepancies"]), (1, 0))
        self.assertEqual(self.db.execute("""SELECT open,high,low,close,volume,source FROM stocks
            WHERE symbol='EXB' AND date_et='2021-12-27'""").fetchone(),
            (10, 13.425, 7, 10, 50000, "tencent_stockanalysis"))
        self.assertEqual(self.db.execute("SELECT high,low,volume FROM read_parquet(?)",
            [str(self.root / "superseded_partial_bars.parquet")]).fetchall(), [(12, 8, 100)])

    def test_partial_rejects_disputed_volume(self):
        with self.assertRaisesRegex(ValueError, "disagree on OHLCV"):
            dec.release(self.db, self.root, partials=self.partial_manifest(volume=49999))

    def test_official_daily_share_class_and_volume(self):
        first = self.root / "EX.A_nasdaq_history.json"
        first.write_text(json.dumps({
            "status": {"rCode": 200},
            "data": {"symbol": "EX/A", "tradesTable": {"rows": [{
                "date": "12/24/2026", "open": "$1,025.00", "high": "$1,100.00",
                "low": "$1,010.25", "close": "$1,070", "volume": "36"
            }]}}
        }))
        body = first.read_bytes()
        self.assertEqual(dec._nasdaq_bar(body, "EX.A", dec.END), (1025, 1100, 1010.25, 1070, 36))
        with self.assertRaisesRegex(ValueError, "listing"):
            dec._nasdaq_bar(body, "EX.B", dec.END)
        with self.assertRaisesRegex(ValueError, "historical quote"):
            dec._nasdaq_bar(body, "EX.A", dec.START)

    def test_manifest_digest_refers_to_the_rows_used_after_same_length_edit(self):
        path = self.partial_manifest()
        before = dec.sha256(path)
        pinned = dec._ReviewManifest(path)
        path.write_bytes(path.read_bytes().replace(b"50000", b"49999"))
        self.assertNotEqual(before, dec.sha256(path))
        dec.release(self.db, self.root, partials=pinned)
        volume = self.db.execute(
            "SELECT volume FROM stocks WHERE symbol='EXB' AND date_et='2021-12-27'").fetchone()
        self.assertEqual(volume, (50000,))
        self.assertEqual(pinned.digest(), before)

    def test_partial_cannot_reduce_volume_without_official_evidence(self):
        path = self.partial_manifest(volume=36)
        a = self.root / "EXB.json"
        before = dec.sha256(a)
        a.write_text(a.read_text().replace("50000", "36"))
        path.write_text(path.read_text().replace("50000", "36").replace(before, dec.sha256(a)))
        with self.assertRaisesRegex(ValueError, "stale or ineligible"):
            dec.release(self.db, self.root, partials=path)

    def test_partial_rejects_disputed_high(self):
        with self.assertRaisesRegex(ValueError, "disagree on OHLCV"):
            dec.release(self.db, self.root, partials=self.partial_manifest(high=13.44))

    def test_partial_rejects_wrong_symbol(self):
        with self.assertRaisesRegex(ValueError, "quote symbol"):
            dec.release(self.db, self.root, partials=self.partial_manifest(title="EXC"))

    def test_partial_rejects_changed_baseline(self):
        with self.assertRaisesRegex(ValueError, "stale or ineligible"):
            dec.release(self.db, self.root, partials=self.partial_manifest(old_volume=50))

    def test_partial_does_not_drop_original_low(self):
        with self.assertRaisesRegex(ValueError, "stale or ineligible"):
            dec.release(self.db, self.root, partials=self.partial_manifest(low=9))

    def reviewed_correction(self, secondary_volume=10000, existing_price=11):
        self.db.execute("""CREATE TEMP TABLE listed AS SELECT 'BCTX' AS symbol,
                           'Q' AS exchange_code, 'equity_candidate' AS category""")
        self.db.execute("""CREATE TEMP TABLE eligible AS SELECT 'BCTX' AS symbol,
            DATE '2021-02-24' AS date_et, ? AS open, 11 AS high, 11 AS low, 11 AS close, 0 AS volume""",
            [existing_price])
        day = "2021-02-24"
        a = self.root / "primary.json"
        b = self.root / "BCTX_sina.txt"
        a.write_text(json.dumps({"code": 0, "data": {"usBCTX.OQ": {
            "day": [[day, "2", "2.5", "3", "1", "10000"]]
        }}}), encoding="utf-8")
        b.write_text("var usdaily=(" + json.dumps([{
            "d": day, "o": "2", "c": "2.5", "h": "3", "l": "1", "v": secondary_volume
        }]) + ");", encoding="utf-8")
        manifest = self.root / "replacements.csv"
        with manifest.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(("symbol", "date_et", "open", "high", "low", "close", "volume",
                             "source", "ticker", "path", "sha256", "url", "note", "second_path",
                             "second_sha256", "old_open", "old_high", "old_low", "old_close", "old_volume"))
            writer.writerow(("BCTX", day, 2, 3, 1, 2.5, 10000, "tencent", "usBCTX.OQ", a.name,
                             dec.sha256(a), "test", "test", b.name, dec.sha256(b), 11, 11, 11, 11, 0))
        dec.revise_early_history(self.db, self.root, manifest)

    def test_reviewed_correction_matches_existing_vendor_basis_only_once(self):
        reads = []
        original = Path.open

        def tracked(path, mode="r", *args, **kwargs):
            if path.name == "replacements.csv" and "r" in mode:
                reads.append(path)
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", tracked):
            self.reviewed_correction()
        self.assertEqual(reads, [self.root / "replacements.csv"])
        self.assertEqual(self.db.execute(
            "SELECT open,high,low,close,volume,adjustment FROM revised"
        ).fetchone(), (20, 30, 10, 25, 1000, "vendor_basis"))
        self.assertEqual(self.db.execute("SELECT open,volume FROM read_parquet(?)",
            [str(self.root / "superseded_bars.parquet")]).fetchone(), (11, 0))

    def test_reviewed_correction_rejects_volume_disagreement(self):
        with self.assertRaisesRegex(ValueError, "disagree on OHLCV"):
            self.reviewed_correction(secondary_volume=9999)

    def test_replacing_secondary_after_read_cannot_change_pinned_quote(self):
        original = Path.read_bytes
        changed = []

        def rotate(path):
            body = original(path)
            if path.name == "BCTX_sina.txt":
                changed.append(path)
                path.write_bytes(body.replace(b"9999", b"10000"))
            return body

        with patch.object(Path, "read_bytes", rotate), self.assertRaisesRegex(ValueError, "disagree on OHLCV"):
            self.reviewed_correction(secondary_volume=9999)
        self.assertEqual(changed, [self.root / "BCTX_sina.txt"])

    def test_reviewed_correction_rejects_stale_snapshot(self):
        with self.assertRaisesRegex(ValueError, "stale or ineligible"):
            self.reviewed_correction(existing_price=10)

    def alias_example(self, *, source_volume=11400, reported_volume=0, matches=20):
        day = "2026-04-13"
        self.db.execute("""CREATE TEMP VIEW zero_issues AS SELECT symbol,date_et FROM raw WHERE false""")
        self.db.execute("""CREATE TEMP VIEW revised AS SELECT symbol,date_et FROM raw WHERE false""")
        self.db.execute("""CREATE TEMP TABLE eligible AS
            SELECT 'EXB' AS symbol, DATE '2026-04-13'-i::INTEGER AS date_et, 'equity_candidate' AS asset_type,
                   9 AS open, 9 AS high, 9 AS low, 9 AS close, if(i=0,?,500) AS volume
            FROM range(?) t(i)""", [reported_volume, matches + 1])
        vendor = self.root / "archive.parquet"
        dec.output(self.db, f"""SELECT 'PREV' AS symbol,date_et::VARCHAR AS report_date,
            open,high,low,close,volume FROM eligible WHERE date_et<'2026-04-13'
            UNION ALL SELECT 'PREV','2026-04-13',10,12.004,8,11,{source_volume}""", vendor)
        self.db.execute("SET VARIABLE vendor_b=?", [str(vendor)])
        p = self.root / "response.json"
        p.write_text(json.dumps({"code": 0, "data": {"usPREV.N": {
            "day": [[day, 10, 11, 12, 8, 11423]]
        }}}), encoding="utf-8")
        manifest = self.root / "aliases.csv"
        with manifest.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(("symbol", "date_et", "alias", "url", "note", "source", "ticker", "path",
                             "sha256", "open", "high", "low", "close", "volume", "old_close"))
            writer.writerow(("EXB", day, "PREV", "https://www.sec.gov/Archives/test", "test",
                             "tencent", "usPREV.N", p.name, dec.sha256(p), 10, 12, 8, 11, 11423, 9))
        dec.revise_aliases(self.db, self.root, manifest)

    def test_alias_keeps_precise_vendor_high_and_full_share_quantity(self):
        self.alias_example()
        self.assertEqual(self.db.execute(
            "SELECT open,high,low,close,volume FROM alias_bars"
        ).fetchone(), (10, 12.004, 8, 11, 11423))
        self.assertEqual(self.db.execute("SELECT close,volume FROM read_parquet(?)",
            [str(self.root / "superseded_alias_bars.parquet")]).fetchone(), (9, 0))

    def test_alias_never_overwrites_reported_trade(self):
        with self.assertRaisesRegex(ValueError, "non-placeholder"):
            self.alias_example(reported_volume=1)

    def test_alias_rejects_volume_disagreement(self):
        with self.assertRaisesRegex(ValueError, "Unverified alias"):
            self.alias_example(source_volume=11424)

    def test_alias_rejects_insufficient_overlapping_history(self):
        with self.assertRaisesRegex(ValueError, "Unverified alias"):
            self.alias_example(matches=19)

    def test_split_placeholders_excluded_but_saved_and_other_flat_days_remain(self):
        self.db.execute("""UPDATE raw SET open=.5,high=.5,low=.5,close=.5,volume=0
                         WHERE symbol IN ('EX-A','EXB') AND date_et='2021-12-27'""")
        self.db.execute("""INSERT INTO raw VALUES
            ('EX-A','2026-06-12',10,12,8,10,125,'ayush'),
            ('EXB','2026-06-12',10,12,8,10,175,'defeatbeta')""")
        self.write_base()
        self.prepare()
        splits = self.root / "splits.parquet"
        dec.output(self.db, """SELECT 'EX-A' AS symbol,'2021-12-27' AS report_date,'1:20' AS split_factor""",
                   splits)
        dec.release(self.db, self.root, splits=splits)
        stats = dec.verify(self.db)
        self.assertEqual(stats["baseline_zero_removed"], 1)
        self.assertEqual(stats["baseline_removed"], 2)
        self.assertEqual(stats["zero_review_blocks"], 1)
        self.assertEqual(self.db.execute("SELECT symbol FROM stocks WHERE close=.5").fetchall(), [("EXB",)])
        self.assertEqual(self.db.execute("""SELECT symbol,volume,close,reason FROM read_parquet(?)""",
                   [str(self.root / "zero_anomalies.parquet")]).fetchall(),
                   [("EX.A", 0, 0.5, "split_flat_zero")])

    def test_single_pre_split_jump_is_not_sufficient(self):
        self.db.execute("""UPDATE raw SET open=.5,high=.5,low=.5,close=.5
                         WHERE symbol='EX-A' AND date_et='2021-12-23' AND source='ayush'""")
        self.prepare()
        splits = self.root / "splits.parquet"
        dec.output(self.db, """SELECT 'EX-A' AS symbol,'2021-12-27' AS report_date,'1:20' AS split_factor""",
                   splits)
        dec.release(self.db, self.root, splits=splits)
        stats = dec.verify(self.db)
        self.assertEqual(stats["zero_anomalies"], 0)
        self.assertEqual(stats["zero_review_blocks"], 1)

    def test_drop_exchange_holiday_invalid_prices_and_ambiguous_backup_rows(self):
        self.db.execute("""INSERT INTO raw VALUES
            ('EX-A','2021-12-24',10,12,8,11,100,'ayush'),
            ('EXB','2016-12-27',10,12,8,15,100,'defeatbeta'),
            ('EXB','2021-12-23',10,12,8,11,100,'defeatbeta')""")
        self.prepare()
        dec.release(self.db, self.root)
        self.assertEqual(dec.verify(self.db)["added"], 3)
        self.assertEqual(self.db.execute("""SELECT date_et::VARCHAR FROM stocks WHERE symbol='EXB'
                        """).fetchall(), [("2021-12-27",)])
        self.assertEqual(self.db.execute("""SELECT count(*) FROM stocks
                      WHERE date_et=DATE '2021-12-24'""").fetchone()[0], 0)

    def test_directory_cannot_map_two_classes_to_one_vendor_ticker(self):
        text = self.listing.read_text(encoding="utf-8").replace("EXB,EXB,", "EXB,EX-A,")
        self.listing.write_text(text, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "symbol mapping"):
            self.prepare()

    def test_complete_source_switch_keeps_old_rows(self):
        self.db.execute("""INSERT INTO raw VALUES
            ('EXB','2021-12-23',7,8,6,7,55,'ayush'),
            ('EXB','2021-12-27',8,9,7,8,75,'ayush')""")
        changes = (("EXB", "defeatbeta", "ayush", "2021-12-27", "verified predecessor", "fixture"),)
        with patch.object(dec, "SOURCE_CHANGES", changes):
            self.prepare()
        dec.release(self.db, self.root)
        stats = dec.verify(self.db)
        self.assertEqual(stats["changed_sources"], 1)
        self.assertEqual(stats["baseline_vendor_replaced"], 1)
        self.assertEqual(self.db.execute("SELECT source,close FROM stocks WHERE symbol='EXB' ORDER BY date_et")
                         .fetchall(), [("ayush", 7), ("ayush", 8)])
        self.assertEqual(self.db.execute("SELECT source,close FROM read_parquet(?)",
                         [str(self.root / "superseded.parquet")]).fetchall(), [("defeatbeta", 10)] * 2)

    def test_vendor_switch_cannot_drop_dates(self):
        changes = (("EXB", "defeatbeta", "ayush", "2021-12-27", "verified predecessor", "fixture"),)
        with patch.object(dec, "SOURCE_CHANGES", changes), self.assertRaisesRegex(ValueError, "trading dates"):
            self.prepare()

    def gap_fixture(self, day="2021-12-23", digest=None):
        payload = self.root / "raw.json"
        payload.write_text(json.dumps({"code": 0, "data": {"usEXD.N": {
            "day": [[day, "8", "10", "11", "7", "520.00"]]
        }}}))
        manifest = self.root / "fills_input.csv"
        with manifest.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow("symbol,date_et,open,high,low,close,volume,source,ticker,path,sha256,url,note".split(","))
            w.writerow(("EXD", day, 8, 11, 7, 10, 520, "tencent", "usEXD.N", "raw.json",
                        digest or dec.sha256(payload), "fixture", "verified"))
        return manifest

    def test_verified_gap_supplement_preserves_ohlcv_order(self):
        self.prepare()
        dec.release(self.db, self.root, fills=self.gap_fixture())
        stats = dec.verify(self.db)
        self.assertEqual(stats["gap_rows"], 1)
        self.assertEqual(stats["baseline_gaps_filled"], 0)
        self.assertEqual(self.db.execute("""SELECT symbol,open,high,low,close,volume,adjustment
                     FROM stocks WHERE source='tencent'""").fetchall(), [("EXD", 8, 11, 7, 10, 520, "unadjusted")])

    def test_gap_supplement_cannot_overwrite_an_observation(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "overwrite"):
            dec.release(self.db, self.root, fills=self.gap_fixture(day="2021-12-27"))

    def test_gap_supplement_requires_verified_response(self):
        self.prepare()
        with self.assertRaisesRegex(ValueError, "Unverified"):
            dec.release(self.db, self.root, fills=self.gap_fixture(digest="a" * 64))

    def test_temporary_hold_cannot_delete_existing_rows(self):
        self.prepare()
        path = self.root / "holds.csv"
        path.write_text("symbol,through_day,reason\nEXD,2021-12-27,error\n")
        with self.assertRaisesRegex(ValueError, "baseline"):
            dec.release(self.db, self.root, path)

    def test_xnys_calendar(self):
        self.db.execute("DROP TABLE sessions")
        n = dec.sessions(self.db)
        self.assertEqual(n, 2513)
        self.assertEqual(self.db.execute("""SELECT min(date_et)::VARCHAR,max(date_et)::VARCHAR
                          FROM sessions""").fetchone(), ("2016-12-27", "2026-12-24"))


if __name__ == "__main__":
    unittest.main()
