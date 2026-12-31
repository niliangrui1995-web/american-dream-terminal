"""Offline closing checkpoints for a missing candle and a same-time volume revision."""
from datetime import timedelta
import hashlib
import json
import sqlite3
from threading import Event
import unittest
from unittest.mock import Mock

import duckdb

import close_review
from daily_sources import Feeds, SUFFIX
from daily_update import remember
from market_sessions import session_close
from market_snapshot import Snapshot
import screen_data
import test_cta_review as cta
import test_daily_recovery as recovery
from test_market_cap import feed as nasdaq, quote
from test_tencent_daily import packet
from test_updates import BASE, NEXT, make_bar
import volume_review


class LatePrint(unittest.TestCase):
    def prepare(self, *, carried=False, status="mismatch"):
        f = cta.CTAReview() if carried else recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.job, self.db = f.job, f.db
        if carried:
            f.prepare_carried()
            self.day, self.key, self.price, self.volume = cta.DAY, cta.OLD, 5.01, 6
            plan = f.plan
        else:
            self.day, self.key, self.price, self.volume = NEXT, f.key, 11, 7
            plan = f.plan()
        self.symbol = self.key[2:]
        self.issue = self.job.identities[self.key]
        self.code = self.symbol + "." + SUFFIX[self.issue.exchange_code]
        self.home = self.job.data_root / "screening"
        self.archive = self.home / "closing_quotes" / (self.day + ".json")
        self.cache = self.job.path.parent / "incoming"
        self.cache.mkdir(exist_ok=True, parents=True)
        remember(self.db, "directory_day", self.day)
        with self.db:
            self.db.executemany("INSERT INTO runs VALUES(?,6,0,NULL,'',0)",
                                [(d,) for d in sorted({BASE, NEXT, self.day})])
        plan.save([make_bar(k, self.day) for k in plan.missing if k != self.key])
        if status:
            if not carried:
                close_review.save(self.db, self.day, {"step": 2})
                self.archive_batches([self.print_body(self.volume - 1)])
            else:
                # The CTA fixture normally starts with an already matching print.
                first = screen_data.read_json(self.archive)
                first[self.symbol]["volume"] -= 1
                screen_data.save_json(self.archive, first)
            plan.record([self.key], "quote", "mismatch", 3600)
            plan.record([self.key], "daily", status, 3600)
        self.primary = self.repeat = self.print_body(self.volume)
        self.flat = [self.day, self.price, self.price, self.price, self.price, self.volume]
        self.regular = self.raw = [self.flat]
        self.qt_override = {}
        self.during_raw = None
        self.job.after_close = self.archive_batches

    def print_body(self, volume, **changes):
        fields = packet(self.code, self.issue.name)["qt"]["us" + self.code]
        fields[0], fields[3], fields[30] = f'v_us{self.symbol}="200', str(self.price), self.day + " 16:00:01"
        fields[6] = fields[36] = str(volume)
        fields[5] = fields[33] = fields[34] = "0"
        for index, value in changes.items():
            fields[int(index)] = value
        return ("~".join(fields) + '";').encode()

    def archive_batches(self, batches):
        item = dict(id=self.key, name=self.issue.name, category=self.issue.category,
                    securityId=self.issue.sid, exchange_code=self.issue.exchange_code)
        screen_data.sync_closing_quotes(self.home, self.day, {self.symbol: item}, None, str, batches)

    def market_file(self):
        # The independent file arrived, but supplied only another listing.
        with duckdb.connect() as con:
            con.execute("""COPY (SELECT 'ABR.D' AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                        10 AS open, 12 AS high, 9 AS low, 11 AS close, 12345 AS volume)
                        TO ? (FORMAT PARQUET)""", [self.day, str(self.cache / (self.day + ".parquet"))])

    def publish(self, volume, hour=22):
        body = nasdaq(quote(self.symbol, self.issue.name, "$" + str(self.price), str(volume)), asof=self.day)
        screen_data.save_json(self.job.path.parent / "market_caps/source.json",
                              dict(day=self.day, captured=f"{self.day}T{hour}:30:00+00:00", verified=True,
                                   payload=body.decode(), sha256=hashlib.sha256(body).hexdigest()))

    def reply(self, name, url, **options):
        if name == "腾讯收盘":
            self.requests.append("quote")
            return self.primary, {}
        if name == "腾讯收盘复核":
            self.requests.append("repeat")
            return self.repeat, {}
        self.assertEqual(name, "腾讯日线")
        raw = "/kline/kline?" in url
        self.requests.append("raw" if raw else "day")
        if raw and self.during_raw:
            self.during_raw()
        payload = packet(self.code, self.issue.name, day=self.raw if raw else self.regular, qfqday=[self.flat])
        qt = payload["qt"]["us" + self.code]
        qt[3], qt[6], qt[30], qt[36] = str(self.price), str(self.volume), self.day + " 16:00:01", str(self.volume)
        qt[5] = qt[33] = qt[34] = "0"
        for index, value in self.qt_override.get(raw, {}).items():
            qt[index] = value
        return json.dumps(dict(code=0, data={"us" + self.code: payload})).encode(), {}

    def attach_feed(self):
        self.requests = []
        client = Feeds(Event(), self.cache)
        client.get = Mock(side_effect=self.reply)
        client.stocks = client.history = Mock(return_value=[])
        client.halt_feed = client.consolidated = Mock(return_value=b"")
        self.job.feeds = lambda *_: client

    def checkpoint(self, minutes=540):
        self.attach_feed()
        self.assertTrue(self.job.run(session_close(self.day) + timedelta(minutes=minutes)))

    def proofs(self):
        return dict(self.db.execute("SELECT name,value FROM metadata WHERE name GLOB 'late_print:*'"))

    def assert_gap(self):
        self.assertIn(self.key, self.job.gaps(self.db, self.day))
        self.assertFalse(self.proofs())
        self.assertEqual(screen_data.read_json(self.archive)[self.symbol]["volume"], self.volume - 1)

    def assert_confirmed(self, original):
        self.assertEqual(self.archive.read_bytes(), original)
        row = self.db.execute("SELECT seq,open,high,low,close,volume,source FROM bars WHERE day=? AND ticker=?",
                              (self.day, self.key)).fetchone()
        self.assertIsNotNone(row, self.requests)
        self.assertEqual(tuple(row[1:]), (*self.flat[1:], "tencent"))
        saved = self.proofs()
        self.assertEqual(list(saved), [f"late_print:{self.day}:{row[0]}"])
        proof = json.loads(next(iter(saved.values())))
        self.assertEqual((proof["seq"], proof["ticker"], proof["day"], proof["securityId"]),
                         (row[0], self.key, self.day, self.issue.sid))
        self.assertEqual((proof["initial"]["volume"], proof["confirmed"]["volume"], proof["nasdaq"]["volume"]),
                         (self.volume - 1, self.volume, self.volume))
        snap = Snapshot(self.job.path, data_dir=self.job.data_root)
        prices = json.loads(original)
        displayed = volume_review.confirmed_quotes(snap, self.day, prices)
        self.assertEqual(displayed[self.symbol], proof["confirmed"])
        self.assertEqual(prices[self.symbol], proof["initial"])
        self.assertFalse(self.db.execute("SELECT 1 FROM checked WHERE day=? AND ticker=?",
                                         (self.day, self.key)).fetchone())
        self.assertNotIn(self.key, self.job.status()["missingSymbols"])

    def test_first_partial_through_late_daily_mismatch_and_final_checkpoint(self):
        self.prepare(status=None)
        self.primary, self.regular = self.print_body(6), []
        self.checkpoint(30)
        self.checkpoint(120)
        original = self.archive.read_bytes()
        self.primary, self.regular = self.repeat, self.raw
        self.checkpoint(367)  # 03:07 UTC, day endpoint only
        self.assertEqual(self.requests, ["day"])
        self.assertEqual(self.db.execute("SELECT result FROM checked WHERE source='daily' AND ticker=?",
                                         (self.key,)).fetchone()[0], "mismatch")
        self.assert_gap()
        self.market_file()
        before = Snapshot(self.job.path, data_dir=self.job.data_root)
        self.job.prepare_closes = lambda: self.publish(7)
        self.checkpoint()
        self.assert_confirmed(original)
        self.assertEqual(volume_review.confirmed_quotes(before, self.day, json.loads(original)), json.loads(original))
        self.assertEqual(self.requests.count("raw"), 1)
        proof = self.proofs()
        self.checkpoint(990)
        self.assertFalse(self.requests)
        self.assertEqual(self.proofs(), proof)

    def test_empty_normal_day_can_recover_only_without_a_previous_daily_mismatch(self):
        for status in ("mismatch", "absent", "close_conflict"):
            with self.subTest(status=status):
                self.prepare(status=status)
                self.market_file()
                self.publish(7)
                original = self.archive.read_bytes()
                self.regular = []
                self.checkpoint()
                if status == "mismatch":
                    self.assert_gap()
                else:
                    self.assert_confirmed(original)

    def test_carried_price_keeps_its_hold_and_requires_the_original_flat_candle(self):
        for case in ("ambiguous", "nonflat", "match"):
            with self.subTest(case=case):
                self.prepare(carried=True)
                self.market_file()
                original = self.archive.read_bytes()
                if case == "ambiguous":
                    review = close_review.read(self.db, self.day)
                    review["cta"]["previous"][self.key]["volume"] = "6.500000"
                    close_review.save(self.db, self.day, review)
                elif case == "nonflat":
                    self.raw = [[self.day, 5.01, 5.01, 5.02, 5.01, 6]]
                self.checkpoint()
                self.assertNotIn("quote", self.requests)
                if case == "match":
                    self.assert_confirmed(original)
                else:
                    self.assert_gap()
                self.assertIn(self.key, close_review.prior_only(close_review.read(self.db, self.day)))

    def test_no_market_file_no_verified_batch_or_even_one_share_apart(self):
        for cause in ("market", "unverified", "one_share"):
            with self.subTest(cause=cause):
                self.prepare()
                if cause != "market":
                    self.market_file()
                self.publish(8 if cause == "one_share" else 7)
                if cause == "unverified":
                    path = self.job.path.parent / "market_caps/source.json"
                    screen_data.save_json(path, dict(screen_data.read_json(path), verified=False))
                self.checkpoint()
                self.assert_gap()

    def test_no_decrease_zero_or_retired_issue_can_supply_the_original(self):
        for original in (dict(volume=8), dict(volume=0), dict(securityId="retired")):
            with self.subTest(original=original):
                # A prior-price hold forbids regular live quotes. This way an
                # unrelated SID cannot simply trigger a valid primary day.
                self.prepare(carried=True)
                self.market_file()
                records = screen_data.read_json(self.archive)
                records[self.symbol].update(original)
                screen_data.save_json(self.archive, records)
                before = self.archive.read_bytes()
                self.checkpoint()
                self.assertEqual(self.archive.read_bytes(), before)
                self.assertFalse(self.proofs())
                self.assertIn(self.key, self.job.gaps(self.db, self.day))

    def test_rollover_does_not_use_the_previous_sessions_live_quote(self):
        self.prepare(carried=True)
        self.market_file()
        review = close_review.read(self.db, self.day)
        close_review.save(self.db, self.day, dict(review, step=3, market="ready"))
        self.attach_feed()
        self.job.finish_previous(self.day, session_close("2026-12-30") + timedelta(minutes=31))
        self.assertEqual(self.requests, [])
        self.assert_gap()

    def test_rejected_batch_or_repeated_quote_cannot_be_ignored(self):
        for change in ("issuer", "time", "price", "partial", "mixed", "other_day"):
            with self.subTest(change=change):
                self.prepare()
                self.market_file()
                self.publish(7)
                if change == "issuer":
                    self.primary = self.print_body(7, **{"46": "Other Corporation"})
                elif change == "time":
                    self.repeat = self.print_body(7, **{"30": self.day + " 16:00:00"})
                elif change == "price":
                    self.repeat = self.print_body(7, **{"3": "11.001"})
                elif change == "partial":
                    self.repeat = self.print_body(7, **{"5": "11"})
                elif change == "mixed":
                    self.primary += b"\n" + self.print_body(8)
                else:
                    self.primary = self.print_body(7, **{"30": "2026-12-29 16:00:01"})
                self.checkpoint()
                self.assert_gap()

    def test_neither_conflicting_day_nor_adjusted_series_can_confirm_a_candle(self):
        for change in ("nonflat", "duplicate", "raw_volume", "day_stamp", "raw_quote", "missing_raw"):
            with self.subTest(change=change):
                self.prepare(status="absent")
                self.market_file()
                self.publish(7)
                if change == "nonflat":
                    self.regular = [[self.day, 11, 11, 12, 11, 7]]
                elif change == "duplicate":
                    self.regular = [self.flat, self.flat]
                elif change == "raw_volume":
                    self.raw = [[self.day, 11, 11, 11, 11, 8]]
                elif change == "day_stamp":
                    self.qt_override[False] = {30: self.day + " 16:00:02"}
                elif change == "raw_quote":
                    self.qt_override[True] = {6: "8", 36: "8"}
                else:
                    self.raw = []
                self.checkpoint()
                self.assert_gap()

    def test_new_objection_while_fetching_raw_blocks_commit(self):
        def updated_receipt():
            stamp = (session_close(self.day) + timedelta(hours=2)).timestamp()
            with self.db:
                self.job._history_close(self.db, self.day, self.key, self.issue.sid, (11, 8), stamp)

        for update in (updated_receipt, lambda: self.publish(8, hour=23)):
            with self.subTest(update=update.__name__):
                self.prepare()
                self.market_file()
                self.publish(7)
                self.during_raw = update
                self.checkpoint()
                self.assertIn("raw", self.requests)
                self.assert_gap()

    def test_receipt_write_failure_rolls_back_bar_and_keeps_retry_evidence(self):
        self.prepare()
        self.market_file()
        self.publish(7)
        with self.db:
            self.db.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT ON metadata
                            WHEN NEW.name GLOB 'late_print:*' BEGIN
                            SELECT RAISE(ABORT, 'receipt unavailable'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "receipt unavailable"):
            self.checkpoint()
        self.assert_gap()
        self.assertEqual(self.db.execute("SELECT result FROM checked WHERE source='daily' AND ticker=?",
                                         (self.key,)).fetchone()[0], "mismatch")
