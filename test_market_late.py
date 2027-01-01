"""Synthetic closing corrections. A raw day is never built from a price or a volume alone."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
import sqlite3
import unittest
from unittest.mock import patch

import duckdb

import close_review
import daily_sources as src
from daily_update import SessionPlan
import late_print
import market_late
from market_sessions import session_close
from market_snapshot import Snapshot
import screen_data
import session_evidence
import test_late_print as fixtures
from test_market_cap import feed, quote
from test_session_evidence import NOW, rss
import volume_review


class MarketLate(unittest.TestCase):
    def setUp(self):
        f = self.f = fixtures.LatePrint()
        self.addCleanup(f.doCleanups)
        f.prepare(status="close_conflict")
        self.key, self.sid, self.day = f.key, f.issue.sid, f.day
        self.job, self.db = f.job, f.db
        self.file = f.cache / (self.day + ".parquet")
        self.ohlc = (10, 12, 9, 11)
        self.write_file()
        self.prints()
        self.archive = f.archive.read_bytes()
        self.issue = f.issue
        self.set_flags()
        f.attach_feed()
        self.client = self.job.feeds()
        self.addCleanup(self.client.close)
        close = session_close(self.day)
        self.now = close + timedelta(hours=10)
        self.plan = SessionPlan(self.job, self.db, self.day, close, self.now, None)
        self.review = dict(step=3, market="ready", retry=0, checked=self.plan.stamp - 3600)
        close_review.save(self.db, self.day, self.review)

    def write_file(self, *, volume=7, symbol="AAPL", prices=None):
        with duckdb.connect() as con:
            con.execute("""COPY (SELECT ? AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                        ? AS open, ? AS high, ? AS low, ? AS close, ? AS volume)
                        TO ? (FORMAT PARQUET)""", [symbol, self.day, *(prices or self.ohlc), volume, str(self.file)])
        self.refs = src.market_file(self.file, self.day, [self.key])

    def prints(self, *, high=None):
        f = self.f
        o, h, low, c = self.ohlc
        f.price = c
        f.raw = [[self.day, o, c, h, low, f.volume]]
        f.qt_override[True] = {5: str(o), 33: str(h), 34: str(low)}
        f.repeat = f.print_body(f.volume, **{"5": str(o), "33": str(h if high is None else high), "34": str(low)})

    def set_flags(self, *fields, **extra):
        sid = self.sid
        flags = dict(quote_positive=sid, quote_rejection=json.dumps([sid, ["price_or_size"]]),
                     quote_difference=json.dumps([sid, fields or ["archive_volume"]]))
        with self.db:
            self.db.executemany("INSERT OR REPLACE INTO checked VALUES(?,?,?,?,0)",
                                [(self.day, self.key, k, v) for k, v in (flags | extra).items()])

    def accept(self, step=3, limit=32):
        return market_late.reconcile(self.plan, self.client, self.refs, step, limit)

    def snap(self):
        return Snapshot(self.job.path, data_dir=self.job.data_root)

    def test_correction_is_atomic_and_pinned_to_the_first_print_and_bar_version(self):
        before = self.snap()
        self.assertEqual(self.accept(), 1)
        self.assertEqual(self.accept(), 0)
        self.assertFalse(market_late.due(self.db, self.day, 4))
        self.assertEqual(self.f.requests, ["repeat", "raw"])
        self.assertEqual(self.f.archive.read_bytes(), self.archive)
        after, initial = self.snap(), json.loads(self.archive)
        self.assertEqual(after.version, before.version + 1)
        self.assertEqual(late_print.signature(self.db, before, self.day), [])
        proof = json.loads(next(iter(self.f.proofs().values())))
        self.assertEqual((proof["version"], proof["raw"], proof["file"]), (2, [*self.ohlc, 7], [*self.ohlc, 7]))
        self.assertEqual(volume_review.confirmed_quotes(before, self.day, initial), initial)
        updated = volume_review.confirmed_quotes(after, self.day, initial)
        self.assertEqual(updated["AAPL"], dict(initial["AAPL"], volume=7))
        self.assertEqual(initial["AAPL"]["volume"], 6)
        for other in (dict(volume=5), dict(securityId="changed"), dict(price=12)):
            rows = {"AAPL": dict(initial["AAPL"], **other)}
            self.assertEqual(volume_review.confirmed_quotes(after, self.day, rows), rows)
        self.assertFalse(self.db.execute("SELECT 1 FROM checked WHERE day=? AND ticker=?",
                                         (self.day, self.key)).fetchone())

    def test_missing_opening_high_on_one_endpoint_requires_two_valid_candles(self):
        self.ohlc = (12, 12, 9, 11)
        self.write_file()
        self.prints(high=11.8)
        self.set_flags("archive_volume", "unclassified")
        self.assertEqual(self.accept(), 1)
        row = self.db.execute("SELECT open,high,low,close,volume,source FROM bars WHERE day=? AND ticker=?",
                              (self.day, self.key)).fetchone()
        self.assertEqual(tuple(row), (*self.ohlc, 7, "tencent"))
        self.assertEqual(json.loads(next(iter(self.f.proofs().values())))["quoteHigh"], 11.8)

    def test_small_price_uses_actual_quoted_scale_never_borrows_extra_digits(self):
        self.ohlc = (.115, .12, .11, .114)
        self.write_file(prices=(.115, .12, .11, .1144))
        self.prints()
        original = json.loads(self.archive)
        original["AAPL"]["price"] = .114
        screen_data.save_json(self.f.archive, original)
        self.assertEqual(self.accept(), 1)
        row = self.db.execute("SELECT close,source FROM bars WHERE day=? AND ticker=?",
                              (self.day, self.key)).fetchone()
        self.assertEqual(tuple(row), (.114, "tencent"))
        self.assertEqual(volume_review.confirmed_quotes(self.snap(), self.day, original)["AAPL"]["price"], .114)

    def test_ordinary_sweep_revisits_eligible_rows_once_without_advancing_the_stage(self):
        before = self.db.execute("SELECT * FROM runs WHERE day=?", (self.day,)).fetchone()
        for _ in range(2):
            self.job.review_day(self.db, self.day, 3, self.review, self.plan.stamp, False, None, self.client,
                                live=True)
        self.assertEqual(self.f.requests, ["repeat", "raw"])
        self.assertEqual(self.review["step"], 3)
        self.assertEqual(self.review.get("conflicts", {}), {})
        self.assertEqual(self.db.execute("SELECT * FROM runs WHERE day=?", (self.day,)).fetchone(), before)
        self.assertEqual(len(self.f.proofs()), 1)

    def test_real_price_objections_unknown_alone_or_stale_identity_are_never_overruled(self):
        for flags in (("unclassified",), ("archive_volume", "archive_close"), ("archive_volume", "batch_close")):
            self.set_flags(*flags)
            self.assertEqual(self.accept(), 0)
        for extra in (dict(quote_positive="another"), dict(quote_rejection=json.dumps([self.sid, ["identity"]])),
                      dict(quote_difference=json.dumps(["other", ["archive_volume"]])),
                      dict(quote_rejection="broken"), dict(daily_difference="unknown")):
            self.set_flags(**extra)
            self.assertEqual(self.accept(), 0)
        self.assertFalse(self.f.requests)
        self.f.assert_gap()

    def test_unverified_directory_or_duplicate_mappings_do_not_even_send_requests(self):
        self.job.identities[self.key] = replace(self.issue, name="A different issuer")
        self.assertEqual(self.accept(), 0)
        self.job.identities[self.key] = self.issue
        self.refs *= 2
        self.assertEqual(self.accept(), 0)
        self.refs.pop()
        with patch.object(market_late.ids, "directory", return_value=("", {})):
            self.assertEqual(self.accept(), 0)
        self.assertFalse(self.f.requests)
        self.f.assert_gap()

    def test_a_later_nasdaq_objection_remains_a_veto_after_a_file_roll(self):
        self.f.publish(8)
        self.assertEqual(self.accept(), 0)
        with self.db:
            self.job._history_close(self.db, self.day, self.key, self.sid, (11, 8), self.plan.stamp)
        self.f.publish(7)
        self.assertEqual(self.accept(), 0)
        self.assertFalse(self.f.requests)
        self.f.assert_gap()

    def test_a_new_objection_during_the_request_wins(self):
        self.f.during_raw = lambda: self.f.publish(8)
        self.assertEqual(self.accept(), 0)
        self.assertEqual(self.f.requests, ["repeat", "raw"])
        self.f.assert_gap()

    def test_very_small_fractional_volume_is_not_rounded_into_agreement(self):
        self.write_file(volume=Decimal("7.000000000000000001"))
        self.assertEqual(self.refs[0].volume, 7)
        self.assertEqual(self.accept(), 0)
        self.assertFalse(self.f.requests)
        self.write_file()
        self.f.raw[0][5] = "7.000000000000000001"
        self.assertEqual(self.accept(), 0)
        self.assertEqual(self.f.requests, ["repeat", "raw"])
        self.f.assert_gap()

    def test_adjusted_only_rows_duplicate_raw_rows_and_bad_envelopes_cannot_supply_a_bar(self):
        proof = market_late._objects(self.plan, {self.key: self.refs[0]})[self.key]
        quoted = market_late._quote(self.f.repeat, self.issue, proof)
        body = self.f.reply("腾讯日线", "/kline/kline?")[0]
        for rows in ([], self.f.raw * 2, [[self.day, 10, 11, 13, 9, 7]], [[self.day, 10, 11, 12, 9, True]]):
            data = json.loads(body)
            data["data"]["us" + self.f.code].update(day=rows, qfqday=self.f.raw, hfqday=self.f.raw)
            self.assertIsNone(market_late._bar(json.dumps(data), self.issue, proof, quoted))
        with self.assertRaises(ValueError):
            market_late._bar(b'{"code":0,"code":1}', self.issue, proof, quoted)
        self.f.assert_gap()

    def test_embedded_quote_and_separate_line_need_the_same_identity_time_price_and_quantity(self):
        proof = market_late._objects(self.plan, {self.key: self.refs[0]})[self.key]
        quoted = market_late._quote(self.f.repeat, self.issue, proof)
        self.assertEqual(quoted, [*self.ohlc, 7])
        for index, value in {2: "AAPL.N", 3: "11.00000000000000001", 5: "9", 6: "8",
                             30: self.day + " 16:00:00", 33: "11.8", 34: "8", 35: "HKD",
                             36: "8", 56: "ETF"}.items():
            with self.subTest(index=index):
                fields = self.f.repeat.split(b"~")
                fields[index] = value.encode()
                check = market_late._quote(b"~".join(fields), self.issue, proof)
                self.f.qt_override[True][index] = value
                body = self.f.reply("腾讯日线", "/kline/kline?")[0]
                self.assertIsNone(market_late._bar(body, self.issue, proof, quoted))
                self.prints()
                if check:
                    normal = self.f.reply("腾讯日线", "/kline/kline?")[0]
                    self.assertIsNone(market_late._bar(normal, self.issue, proof, check))
        self.f.assert_gap()

    def test_multiple_close_lines_or_contradictions_in_this_pass_cannot_be_outvoted(self):
        self.client.refused_lines[self.key] = [self.f.print_body(6)]
        self.assertEqual(self.accept(), 0)
        self.client.refused_lines.clear()
        self.f.repeat += b"\n" + self.f.repeat
        self.assertEqual(self.accept(step=4), 0)
        self.assertEqual(self.f.requests, ["repeat", "repeat"])
        self.f.assert_gap()

    def test_network_deferral_and_bounded_attempts_preserve_the_existing_cooldowns(self):
        def ordinary():
            return list(map(tuple, self.db.execute(
                "SELECT * FROM checked WHERE source IN ('daily','quote') ORDER BY source")))
        clocks = ordinary()
        self.assertEqual(self.accept(step=2), 0)
        self.assertEqual(self.accept(limit=0), 0)
        with patch.object(self.client, "batch_deferred", return_value=True):
            self.assertEqual(self.accept(), 0)
        self.assertTrue(market_late.due(self.db, self.day, 3))
        self.assertFalse(self.f.requests)
        self.f.raw = []
        self.assertEqual(self.accept(), 0)
        self.assertFalse(market_late.due(self.db, self.day, 3))
        self.assertEqual(self.accept(), 0)
        self.assertEqual(self.f.requests, ["repeat", "raw"])
        self.assertEqual(ordinary(), clocks)
        self.assertTrue(market_late.due(self.db, self.day, 4))
        self.prints()
        self.assertEqual(self.accept(step=4), 1)

    def test_changed_market_file_at_commit_rolls_back_both_evidence_and_price(self):
        self.f.during_raw = lambda: self.write_file(volume=8)
        with self.assertLogs("daily", level="WARNING"):
            self.assertEqual(self.accept(), 0)
        self.assertIn(self.key, self.plan.missing)
        self.f.assert_gap()

    def test_db_abort_leaves_old_snapshot_and_receipts_intact(self):
        before = self.snap()
        self.db.execute("""CREATE TEMP TRIGGER reject_proof BEFORE INSERT ON metadata
                         WHEN NEW.name LIKE 'late_print:%' BEGIN SELECT RAISE(ABORT, 'test rollback'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "test rollback"):
            self.accept()
        self.assertEqual(self.snap().version, before.version)
        self.assertIn(self.key, self.plan.missing)
        self.f.assert_gap()

    def test_tampered_proof_cannot_change_the_projected_bar_even_with_a_new_digest(self):
        self.assertEqual(self.accept(), 1)
        name, raw = next(iter(self.f.proofs().items()))
        proof = json.loads(raw)
        proof.pop("digest")
        proof["file"][4] += 1
        proof["digest"] = close_review.evidence_digest(proof)
        with self.db:
            self.db.execute("UPDATE metadata SET value=? WHERE name=?", (json.dumps(proof), name))
        with self.assertRaisesRegex(ValueError, "补报凭据"):
            volume_review.confirmed_quotes(self.snap(), self.day, json.loads(self.archive))

    def test_a_full_session_halt_still_blocks_trade_recovery_when_display_suppresses_it(self):
        proof = session_evidence.parse_halts(rss(), self.day, NOW.timestamp(), deletions=False)[self.key]
        with self.db:
            self.db.execute("INSERT INTO metadata VALUES(?,?)",
                            ("halts:" + self.day, json.dumps(dict(proofs={self.key: dict(proof, sid=self.sid)}))))
        self.assertIn(self.key, session_evidence.confirmed(self.db, self.day, self.job.identities, strict=True))
        self.assertNotIn(self.key, session_evidence.no_trade(self.db, self.day, self.job.identities)[1])
        self.assertEqual(self.accept(), 0)
        self.assertFalse(self.f.requests)
        self.f.assert_gap()

    def test_a_retired_issuers_dispute_does_not_follow_a_reused_ticker(self):
        self.review.update(nasdaqDisputes={self.key: [10, 6]}, conflicts={self.key: "price"})
        close_review.save(self.db, self.day, self.review)
        self.assertEqual(self.accept(), 0)
        self.review["conflictIds"] = {self.key: "old SID"}
        close_review.save(self.db, self.day, self.review)
        self.assertEqual(self.accept(), 1)

    def test_an_orphaned_exact_receipt_needs_a_newer_countercheck_for_the_same_sid(self):
        at = self.plan.stamp - 60
        self.set_flags(history_exact=json.dumps([self.sid, at, [11, 5]]))
        self.assertEqual(self.accept(), 0)
        with self.db:
            self.job._history_close(self.db, self.day, self.key, self.sid, (11, 7), at)
        self.assertEqual(self.accept(), 0)
        with self.db:
            self.job._history_close(self.db, self.day, self.key, self.sid, (11, 7), at + 1)
        self.assertEqual(self.accept(), 1)

    def test_empty_verified_file_and_duplicate_rows_cannot_hide_objections(self):
        self.f.publish(7)
        path = self.job.path.parent / "market_caps/source.json"
        stored = screen_data.read_json(path)
        path.write_bytes(b"")
        self.assertEqual(self.accept(), 0)
        row = quote("AAPL", self.issue.name, "$11", "7")
        for other in (row, quote("AAPL", self.issue.name, "$12", "9")):
            body = feed(row, other, asof=self.day)
            screen_data.save_json(path, dict(stored, payload=body.decode(), sha256=hashlib.sha256(body).hexdigest()))
            self.assertEqual(self.accept(), 0)
        self.assertFalse(self.f.requests)
        body = feed(row, quote(), quote(), asof=self.day)
        screen_data.save_json(path, dict(stored, payload=body.decode(), sha256=hashlib.sha256(body).hexdigest()))
        self.assertEqual(self.accept(), 1)

    def test_outage_can_retry_once_at_a_later_wake_after_the_provider_recovers(self):
        self.client.get.side_effect = src.Unavailable("temporary")
        self.assertEqual(self.accept(step=4), 0)
        self.assertEqual(self.client.get.call_count, 1)
        self.plan.stamp += 3599
        self.assertEqual(self.accept(step=4), 0)
        self.plan.stamp += 1
        self.assertTrue(market_late.due(self.db, self.day, 4, self.plan.stamp))
        with patch.object(self.client, "batch_deferred", return_value=True):
            self.assertEqual(self.accept(step=4), 0)
        self.assertEqual(self.client.get.call_count, 1)
        self.assertEqual(self.accept(step=4), 0)
        self.plan.stamp += 7200
        self.assertEqual(self.accept(step=4), 0)
        self.assertEqual(self.client.get.call_count, 2)
        self.f.assert_gap()

    def test_interrupted_final_batch_can_resume_without_reopening_completed_checks(self):
        self.assertEqual(self.accept(limit=1), 0)
        self.assertFalse(self.f.requests)
        with patch.object(self.plan, "save", side_effect=src.Paused), self.assertRaises(src.Paused):
            self.accept(step=4)
        self.assertTrue(market_late.due(self.db, self.day, 4))
        self.f.assert_gap()
        self.assertEqual(self.accept(step=4, limit=2), 1)
        self.assertEqual(self.accept(step=4), 0)
        self.assertEqual(self.f.requests, ["repeat", "raw"] * 2)
