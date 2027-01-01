"""A derived rounded-volume correction is never proof of the exact share count."""
from datetime import timedelta
import os
import unittest
from unittest.mock import patch

import duckdb

import market_cap
import screen_data
from test_support import start_case
import test_screen_boundaries as fixtures


class BaselineVolumeTests(unittest.TestCase):
    def setUp(self):
        f = self.f = start_case(self, fixtures.DatedEvidenceTests())
        self.key = "s:ZZXA"
        self.day = f.case.day
        f.case.save_caps(self.day, volumes={self.key: 4023})
        self.path = market_cap.cache_path(f.snap, self.day)
        self.retained = self.path.with_name("base-source.json")
        self.source = self.path.with_name("source.json")

    def edit_precision(self):
        data = screen_data.read_json(self.path)
        data["volumes"][self.key][3] = 4049
        screen_data.save_json(self.path, data)

    def test_current_and_later_sessions_rederive_the_value_from_raw_evidence(self):
        f = self.f
        self.assertEqual(market_cap.base_volumes(f.snap)[self.key][3], 4023)
        self.edit_precision()
        self.assertEqual(market_cap.base_volumes(f.snap)[self.key][3], 4023)
        f.advance()
        self.assertNotEqual(screen_data.read_json(self.source)["day"], self.day)
        self.assertEqual(screen_data.read_json(self.retained)["day"], self.day)
        f.formula("REF(VOL,1)=4049;")
        self.assertEqual(f.result()["rows"][0]["status"], "fail")
        f.formula("REF(VOL,1)=4023;")
        self.assertEqual(f.result()["rows"][0]["status"], "pass")

    def test_replacing_a_single_historical_value_cannot_create_an_official_signal(self):
        f = self.f
        f.advance()
        f.formula("REF(VOL,1)=4049;")
        self.assertEqual(f.result()["rows"][0]["status"], "fail")
        self.edit_precision()
        self.assertEqual(f.result()["rows"][0]["status"], "fail")

    def test_copying_parquet_to_a_different_filesystem_keeps_verified_shares(self):
        f = self.f
        stock = f.case.src
        for rollover in (False, True):
            if rollover:
                f.advance()
            with self.subTest(rollover=rollover):
                self.assertEqual(market_cap.base_volumes(f.snap)[self.key][3], 4023)
                stamp = stock.stat()
                os.utime(stock, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))
                with patch.object(market_cap, "daily_observations",
                                  wraps=market_cap.daily_observations) as observations:
                    self.assertEqual(market_cap.base_volumes(f.snap)[self.key][3], 4023)
                    observations.assert_called_once_with(f.snap, self.day)
                market_cap.revalidate_stored(f.snap, f.snap.directory_day)
                self.assertEqual(len(market_cap.screen_data_source(f.snap, f.snap.directory_day)[0]), 4)
                self.assertEqual(market_cap.base_volumes(f.snap)[self.key][3], 4023)
        f.formula("REF(VOL,1)=4023;")
        self.assertEqual(f.result()["rows"][0]["status"], "pass")

    def test_moved_history_still_requires_matching_bar_source_and_identity(self):
        f = self.f
        f.advance()
        stock = f.case.src
        original = stock.with_name("original.parquet")
        original.write_bytes(stock.read_bytes())
        stamp = stock.stat()
        for index, change in enumerate(("close=close+.01", "volume=4100", "source='other'", None), 1):
            with self.subTest(change=change):
                with duckdb.connect() as db:
                    db.execute("CREATE TABLE bars AS SELECT * FROM read_parquet(?)", [str(original)])
                    if change:
                        db.execute(f"UPDATE bars SET {change} WHERE symbol='ZZXA' AND date_et=?", [self.day])
                    else:
                        f.snap.items[self.key]["securityId"] = "reissued"
                    db.execute("COPY bars TO ? (FORMAT PARQUET)", [str(stock)])
                os.utime(stock, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + index * 2_000_000_000))
                confirmed, pending = market_cap.base_volume_batch(f.snap)
                self.assertNotIn(self.key, confirmed)
                self.assertIn(self.key, pending)

    def test_missing_correction_or_derived_file_cannot_turn_rounded_volume_into_a_signal(self):
        f = self.f
        f.advance()
        f.formula("REF(VOL,1)=4000;")
        self.assertEqual(f.result()["rows"][0]["status"], "fail")
        data = screen_data.read_json(self.path)
        data["volumes"].clear()
        screen_data.save_json(self.path, data)
        self.assertEqual(f.result()["rows"][0]["status"], "review")
        self.path.unlink()
        self.assertEqual(f.result()["rows"][0]["status"], "review")

    def test_corrupt_original_can_use_a_matching_live_copy_but_never_another_day(self):
        f = self.f
        damaged = screen_data.read_json(self.retained)
        damaged["payload"] = damaged["payload"].replace("4023", "4049")
        screen_data.save_json(self.retained, damaged)
        self.assertEqual(market_cap.base_volumes(f.snap)[self.key][3], 4023)
        f.advance()
        screen_data.save_json(self.retained, damaged)
        self.assertFalse(market_cap.base_volumes(f.snap))
        f.formula("REF(VOL,1)=4000;")
        self.assertEqual(f.result()["rows"][0]["status"], "review")

    def test_missing_rerolled_evidence_warns_and_blocks_only_dependent_formulas(self):
        f = self.f
        f.advance()
        self.assertTrue(self.retained.exists())
        raw = self.retained.read_bytes()
        clean = f.signature()
        before = market_cap.revision(f.snap)
        self.retained.unlink()
        self.assertNotEqual(f.signature(), clean)
        self.assertNotEqual(market_cap.revision(f.snap), before)
        with self.assertLogs("market_cap", level="WARNING"):
            self.assertFalse(market_cap.base_volumes(f.snap))
        self.assertIn(self.key, market_cap.catalog(f.snap)["volumeReview"])
        f.formula("REF(VOL,1)=4000;")
        self.assertEqual(f.result()["rows"][0]["status"], "review")
        self.assertEqual(f.result()["rows"][2]["status"], "pass")
        f.formula("C>0;")
        self.assertEqual(f.result()["rows"][0]["status"], "pass")
        self.retained.write_bytes(raw)
        f.formula("REF(C,1)>180;")
        self.assertEqual(f.signature(), clean)
        self.assertEqual(market_cap.base_volumes(f.snap)[self.key][3], 4023)

    def test_legacy_source_is_saved_by_the_real_refresh_before_rollover(self):
        f = self.f
        self.retained.unlink(missing_ok=True)
        raw = screen_data.read_json(self.source)
        raw.pop("baseClaims")
        f.advance()
        current = screen_data.read_json(self.source)["payload"].encode()
        screen_data.save_json(self.source, raw)
        self.retained.unlink(missing_ok=True)
        market_cap.cache_path(f.snap, f.snap.directory_day).unlink()
        with patch.object(market_cap, "_now", return_value=market_cap.session_close(f.snap.directory_day)
                          + timedelta(minutes=31)), patch.object(market_cap, "_download",
                          return_value=current) as fetch:
            self.assertEqual(market_cap.refresh(f.snap), 4)
            fetch.assert_called_once()
        saved = screen_data.read_json(self.retained)
        self.assertEqual(saved["day"], self.day)
        self.assertEqual(saved["baseClaims"][self.key], f.snap.items[self.key]["securityId"])
        self.edit_precision()
        self.assertEqual(market_cap.base_volumes(f.snap)[self.key][3], 4023)

    def test_same_size_and_timestamps_do_not_conceal_a_corrected_historical_batch(self):
        f = self.f
        f.case.save_caps(self.day, volumes={self.key: 4049})
        revised = {p: p.read_bytes() for p in (self.path, self.retained)}
        f.case.save_caps(self.day, volumes={self.key: 4023})
        f.advance()
        f.formula("REF(VOL,1)=4049;")
        self.assertEqual(f.result()["rows"][0]["status"], "fail")
        self.assertFalse(f.staged.service.state(f.snap)["stale"])
        generation = (f.snap.version, getattr(f.snap, "volume_revision", 0))
        before = market_cap.revision(f.snap)
        for path, body in revised.items():
            stamp = path.stat()
            self.assertEqual(stamp.st_size, len(body))
            path.write_bytes(body)
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertNotEqual(before, market_cap.revision(f.snap))
        self.assertTrue(f.staged.service.state(f.snap)["stale"])
        self.assertEqual(market_cap.catalog(f.snap)["volumes"][self.key][3], 4049)
        self.assertEqual(f.result()["rows"][0]["status"], "pass")
        self.assertEqual(generation, (f.snap.version, getattr(f.snap, "volume_revision", 0)))

    def test_artwork_can_reuse_a_recent_content_check_but_market_data_cannot(self):
        f = self.f
        expected = market_cap.revision(f.snap)
        with patch.object(market_cap.hashlib, "file_digest", wraps=market_cap.hashlib.file_digest) as digest:
            self.assertEqual(market_cap.revision(f.snap, allow_cached=True), expected)
            digest.assert_not_called()
            self.assertEqual(market_cap.revision(f.snap), expected)
            self.assertGreaterEqual(digest.call_count, 3)
            self.retained.unlink()
            self.assertNotEqual(market_cap.revision(f.snap, allow_cached=True), expected)

    def test_catalog_volume_keys_have_stable_order_across_processes(self):
        f = self.f
        f.case.save_caps(self.day, volumes={"s:ZZXD": 3998, "s:ZZXB": 4018, self.key: 4023})
        keys = sorted(("s:ZZXD", "s:ZZXB", self.key))
        self.assertEqual(list(market_cap.catalog(f.snap)["volumes"]), keys)
        f.advance()
        self.retained.unlink()
        self.assertEqual(list(market_cap.catalog(f.snap)["volumeReview"]), keys)

    def test_only_a_volume_dispute_can_withdraw_verified_shares_and_never_silently(self):
        f = self.f
        f.advance()
        f.formula("REF(VOL,1)=4000;")
        sid = f.snap.items[self.key]["securityId"]
        clean = market_cap.revision(f.snap)
        self.assertEqual(f.result()["rows"][0]["status"], "fail")

        def dispute(fields, identity=sid):
            f.evidence(self.day, conflicts={self.key: "待核"}, conflictIds={self.key: identity},
                       conflictFields={self.key: fields} if fields else {})

        dispute(["c"])
        self.assertEqual(market_cap.revision(f.snap), clean)
        self.assertEqual(market_cap.base_volumes(f.snap)[self.key][-1], 4023)
        self.assertEqual(f.result()["rows"][0]["status"], "fail")
        for fields in (["v", "c"], [], ["invalid"]):
            with self.subTest(fields=fields):
                dispute(fields)
                self.assertNotEqual(market_cap.revision(f.snap), clean)
                self.assertFalse(market_cap.base_volumes(f.snap))
                self.assertIn(self.key, market_cap.catalog(f.snap)["volumeReview"])
                self.assertEqual(f.result()["rows"][0]["status"], "review")
        dispute(["v"], "other")
        self.assertEqual(market_cap.revision(f.snap), clean)
        self.assertEqual(market_cap.base_volumes(f.snap)[self.key][-1], 4023)
        f.evidence(self.day, zeroPending={self.key: {"securityId": sid}})
        self.assertIn(self.key, market_cap.catalog(f.snap)["volumeReview"])
        self.assertNotEqual(market_cap.revision(f.snap), clean)
        dispute(["c"])
        self.retained.unlink()
        self.assertIn(self.key, market_cap.catalog(f.snap)["volumeReview"])
        self.assertEqual(f.result()["rows"][0]["status"], "review")
