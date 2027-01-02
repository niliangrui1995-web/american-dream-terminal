"""Offline end-to-end regressions for the identity and timing of close evidence."""
from datetime import timedelta
from dataclasses import replace
import hashlib
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_review
from daily_sources import Feeds
import daily_store as store
from daily_update import DailyUpdater
import market_cap
from market_snapshot import Snapshot
import point_in_time
import screen_data
import screen_inputs
import security_master as identities
import session_evidence
from test_support import start_case
import test_close_review as close_cases
import test_session_evidence as gap_cases
from test_market_cap import feed as nasdaq, quote
from test_updates import BASE, NEXT, utc
from test_volume_review import observation
import zero_review


class EvidenceCases(unittest.TestCase):
    def test_small_print_cannot_fit_inside_the_no_trade_tolerance(self):
        for local, other, conflict in ((0, 0, False), (0, 1, True), (0, 50, True), (50, 0, True),
                                       (1, 101, False), (1, 102, True), (10000, 10300, False),
                                       (10000, 10301, True)):
            with self.subTest(local=local, other=other):
                bar = (10, 10, 10, 10, local)
                ref = SimpleNamespace(open=10, high=10, low=10, close=10, volume=other)
                expected = ["v"] if conflict else []
                self.assertEqual(close_review.differing_fields(bar, ref), expected)
                self.assertEqual(close_review.nasdaq_fields(10, local, (10, other)), expected)
                print_ = dict(price=10, volume=other, asof=BASE)
                self.assertEqual(screen_inputs.quote_conflicts(print_, 10, local, BASE),
                                 screen_inputs.FIELDS["v"] if conflict else 0)

    def receive(self, case, raw):
        feed = Feeds(threading.Event(), case.root)
        self.addCleanup(feed.close)
        feed.stocks = Mock(return_value=[])
        feed.get = Mock(return_value=(raw, {}))
        case.new_plan().stocks(feed, NEXT)
        pool = screen_data.stocks(case.snap, case.root)
        return screen_data.sync_closing_quotes(case.root, NEXT, pool, None, str, feed.closing_batches)

    def test_wrong_exchange_or_issuer_is_neither_a_bar_nor_a_no_trade_receipt(self):
        for suffix, name in (("N", "Apple Inc."), ("OQ", "Different Issuer Inc."),
                             ("OQ", "Apple Inc. Class B")):
            for volume in (113, 0):
                with self.subTest(suffix=suffix, name=name, volume=volume):
                    f = start_case(self, gap_cases.GapTests())
                    data = {"1": name, "2": "AAPL." + suffix}
                    if not volume:
                        data.update({"5": 0, "33": 0, "34": 0})
                    records = self.receive(f, observation(volume, **data))
                    self.assertFalse(store.read_rows(f.key, path=f.path))
                    self.assertNotIn("AAPL", records)
                    self.assertFalse(f.db.execute("SELECT 1 FROM checked WHERE ticker=? AND result='empty'",
                                                  (f.key,)).fetchone())
                    self.assertEqual(f.db.execute(
                        "SELECT result FROM checked WHERE day=? AND ticker=? AND source='quote'",
                        (NEXT, f.key)).fetchone()[0], "mismatch")
                    self.assertEqual(point_in_time.check_membership(
                        f.snap, NEXT, screen_data.stocks(f.snap, f.root), preview=True), 1)

    def test_matching_positive_and_zero_prints_and_invalid_recheck(self):
        for volume in (113, 0):
            f = start_case(self, gap_cases.GapTests())
            data = {"1": "Apple Inc."}
            if not volume:
                data.update({"5": 0, "33": 0, "34": 0})
            records = self.receive(f, observation(volume, **data))
            self.assertEqual(records["AAPL"]["securityId"], f.book[f.key].sid)
            self.assertEqual(records["AAPL"]["volume"], volume)
            self.assertEqual(len(store.read_rows(f.key, path=f.path)), int(bool(volume)))
            pool = screen_data.stocks(f.snap, f.root)
            if not volume:
                self.assertEqual(point_in_time.check_membership(f.snap, NEXT, pool), 0)
            f.feed.get.return_value = observation(800, **{"2": "AAPL.N", "30": NEXT + " 16:31:00"}), {}
            self.assertEqual(screen_data.sync_closing_quotes(
                f.root, NEXT, pool, f.feed, str, recheck={"AAPL"}), records)
            f.feed.get.assert_called_once()

    def test_explicit_nonstock_type_is_neither_a_trade_nor_a_no_trade_receipt(self):
        for volume in (113, 0):
            with self.subTest(volume=volume):
                f = start_case(self, gap_cases.GapTests())
                data = {"1": "Apple Inc.", "56": "ETF"}
                if not volume:
                    data.update({"5": 0, "33": 0, "34": 0})
                self.assertFalse(self.receive(f, observation(volume, **data)))
                self.assertFalse(store.read_rows(f.key, path=f.path))
                self.assertEqual(f.db.execute(
                    "SELECT result FROM checked WHERE day=? AND ticker=? AND source='quote'",
                    (NEXT, f.key)).fetchone()[0], "mismatch")

    def test_ineligible_issue_or_invalid_exchange_cannot_receive_a_closing_print(self):
        f = start_case(self, gap_cases.GapTests())
        original = f.snap.items[f.key]
        for change in (dict(identityIssue="待核"), dict(issueStart="2026-12-29"),
                       dict(exchange="unknown"), dict(id="s:OTHER")):
            with self.subTest(change=change):
                names = {"AAPL": dict(original, **change)}
                self.assertNotIn("AAPL", screen_data.sync_closing_quotes(
                    f.root, NEXT, names, None, str, [observation(113, **{"1": "Apple Inc."})]))

    def test_vendor_collision_outside_pool_and_reissued_sid_cannot_bind(self):
        f = start_case(self, gap_cases.GapTests())
        raw = observation(113, **{"1": "Apple Inc."})
        pool = screen_data.stocks(f.snap, f.root)
        f.snap.issues[f.key] = replace(f.book[f.key], sid="retired")
        self.assertNotIn("AAPL", screen_data.sync_closing_quotes(
            f.root, NEXT, pool, None, str, [raw], snapshot=f.snap))
        f.snap.issues[f.key] = f.book[f.key]
        f.snap.issues["s:OTHER"] = f.book[f.key]
        with patch.object(screen_data, "qq_code", return_value="AAPL"):
            self.assertNotIn("AAPL", screen_data.sync_closing_quotes(
                f.root, NEXT, pool, None, str, [raw], snapshot=f.snap))
        f.snap.directory_day = BASE
        self.assertNotIn("AAPL", screen_data.sync_closing_quotes(
            f.root, NEXT, pool, None, str, [raw], snapshot=f.snap))

    def test_disputed_empty_is_a_gap_until_recovered_even_after_restart(self):
        f = start_case(self, gap_cases.GapTests())
        p = f.new_plan()
        p.record([f.key], "quote", "empty", 10000)
        f.prices.return_value = {f.key: (11., 113)}
        f.feed.cache = f.root
        f.feed.kline.return_value = []
        stamp = int(gap_cases.NOW.timestamp())
        review = {"step": 4, "market": "ready", "empty": [f.key]}
        self.assertEqual(zero_review.reconcile(f.owner, f.db, NEXT, review, f.feed, stamp), 0)
        f.owner.review_day(f.db, NEXT, 4, review, stamp, False, p, f.feed)
        persisted = close_review.read(f.db, NEXT)
        self.assertIn(f.key, persisted["zeroPending"])
        self.assertNotIn(f.key, persisted["empty"])
        pool = screen_data.stocks(f.snap, f.root)
        self.assertEqual(point_in_time.check_membership(f.snap, NEXT, pool, preview=True), 1)
        with self.assertRaisesRegex(ValueError, "暂停发布"):
            point_in_time.check_membership(f.snap, NEXT, pool)
        f.owner.report(f.db, NEXT, utc("2026-12-29T21:30"), gap_cases.NOW, 1,
                       review=persisted, schedule={NEXT: None})
        self.assertIn(f.key, f.owner.status()["missingSymbols"])
        f.feed.kline.return_value = [f.bar]
        f.prices.return_value = {}
        self.assertEqual(zero_review.reconcile(f.owner, f.db, NEXT, persisted, f.feed, stamp + 3700), 1)
        self.assertNotIn(f.key, close_review.conflicts(close_review.read(f.db, NEXT)))
        snapshot = f.snap.refreshed()
        self.assertEqual(point_in_time.check_membership(
            snapshot, NEXT, screen_data.stocks(snapshot, f.root)), 0)

    def test_conflicting_halt_and_ipo_receipts_only_hold_members_of_the_pool(self):
        f = start_case(self, gap_cases.GapTests())
        session_evidence.reconcile(f.plan, f.feed)
        self.assertIn(f.key, session_evidence.confirmed(f.db, NEXT, f.book))
        close_review.save(f.db, NEXT, {"zeroPending": {f.key: {"securityId": f.book[f.key].sid}}})
        self.assertEqual(point_in_time.check_membership(
            f.snap, NEXT, screen_data.stocks(f.snap, f.root), preview=True), 1)
        f = start_case(self, close_cases.StagedScreen())
        f.snap.issues["s:IPO"] = SimpleNamespace(status="", sid="IPO", category="equity_candidate", name="New Corp")
        f.stage(4, market="ready", empty=["s:IPO"],
                zeroPending={"s:IPO": {"securityId": "IPO", "nasdaq": [11, 113]}})
        with store.connect(f.snap.dbfile, write=True) as db, db:
            db.execute("INSERT INTO checked VALUES(?,'s:IPO','quote','empty',1)", (f.day,))
        manifest = f.root / "sources/events.json"
        screen_data.save_json(manifest, dict(screen_data.read_json(manifest), finalCheck=f.day))
        self.assertEqual(point_in_time.membership_gaps(f.snap, f.day, screen_data.stocks(f.snap, f.root),
                                                        pending=["IPO"], root=f.root), ["IPO"])
        official = f.case.run_case()
        self.assertFalse(official["preliminary"])
        self.assertNotIn("IPO", {r["symbol"] for r in official["rows"]})
        self.assertTrue(point_in_time.archived(f.root, official))
        f.stage(4, market="ready", empty=["s:IPO"])
        self.assertFalse(f.case.run_case()["preliminary"])
        self.assertTrue((f.root / "selected.csv").exists())

    def staged_market(self):
        f = start_case(self, close_cases.StagedJob())
        with (f.folder / "reports/stocks.csv").open("a", encoding="utf-8") as stream:
            stream.write("BETA,equity_candidate,Beta Inc.,Q\n")
        names = {"s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
                 "s:BETA": dict(name="Beta Inc.", category="equity_candidate", exchange_code="Q"),
                 "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}
        base = f.snap.files["s"][0]
        f.feed.cache.mkdir(parents=True, exist_ok=True)
        with duckdb.connect() as db:
            db.execute("CREATE TABLE orig AS FROM read_parquet(?)", [str(base)])
            db.execute("""COPY (FROM orig UNION ALL SELECT * REPLACE ('BETA' AS symbol) FROM orig
                         WHERE symbol='AAPL') TO ? (FORMAT PARQUET)""", [str(base)])
            db.execute("""COPY (SELECT unnest(['AAPL','BETA','ABR.D']) AS symbol, ?::DATE AS date,
                       'Stock' AS asset_type, 10 AS open, 15 AS high, 9 AS low, 11 AS close, 12345 AS volume)
                       TO ? (FORMAT PARQUET)""", [NEXT, str(f.feed.cache / (NEXT + ".parquet"))])
        identities.observe(f.path, BASE, names)
        f.feed.listings = lambda: (NEXT, names)
        f.snap = Snapshot(f.path, data_dir=f.folder)
        f.job = DailyUpdater(f.snap, f.refresh, feeds=lambda *_: f.feed, after_close=f.notification,
                             prepare_closes=lambda: market_cap.refresh(f.snap, checkpoint=f.job.checkpoint))
        return f

    @staticmethod
    def payload(price="$12", volume="12345"):
        return nasdaq(quote("AAPL", "Apple Inc.", price=price, volume=volume),
                      quote("BETA", "Beta Inc.", price="$11", volume="12345"), asof=NEXT)

    def test_first_pass_at_final_uses_fresh_evidence_and_repeating_it_is_idempotent(self):
        f = self.staged_market()
        with patch.object(market_cap, "_now", return_value=f.final), \
                patch.object(market_cap, "_download", return_value=self.payload(volume="98765")) as fetch:
            f.job.run(f.final)
            review = close_review.current(f.snap, NEXT)
            self.assertEqual(review["compared"], 2)
            self.assertEqual(review["comparison"], "compared")
            self.assertEqual(set(review["conflicts"]), {"s:AAPL"})
            self.assertEqual(review["conflictFields"]["s:AAPL"], ["c", "v"])
            self.assertEqual(review["conflictIds"]["s:AAPL"], f.snap.issues["s:AAPL"].sid)
            f.job.run(f.final + timedelta(minutes=10), force=True)
            self.assertEqual(close_review.current(f.snap, NEXT), review)
            fetch.assert_called_once()

    def test_failed_overnight_request_leaves_one_independent_final_opportunity(self):
        f = self.staged_market()
        with patch.object(market_cap, "_now", return_value=f.night) as now, \
                patch.object(market_cap, "_download", side_effect=[TimeoutError("offline"), self.payload()]) as fetch:
            with self.assertLogs("market_cap", level="WARNING"):
                f.job.run(f.night)
            before = close_review.current(f.snap, NEXT)
            self.assertEqual(before["comparison"], "unavailable")
            now.return_value = f.final
            f.job.run(f.final)
            f.job.run(f.final + timedelta(minutes=30), force=True)
            after = close_review.current(f.snap, NEXT)
            self.assertEqual(before["seq"], after["seq"])
            self.assertIn("s:AAPL", after["conflicts"])
            self.assertTrue(screen_data.read_json(f.path.parent / "market_caps/attempt.json")["final"])
            self.assertEqual(fetch.call_count, 2)

    def test_rollover_of_vendor_cache_cannot_clear_an_unresolved_conflict(self):
        f = self.staged_market()
        with patch.object(market_cap, "_now", return_value=f.final), \
                patch.object(market_cap, "_download", return_value=self.payload()):
            f.job.run(f.final)
        f.job.prepare_closes = None
        screen_data.save_json(f.path.parent / "market_caps/source.json", dict(day="2026-12-29"))
        f.job.run(f.final + timedelta(minutes=10), force=True)
        self.assertIn("s:AAPL", close_review.current(f.snap, NEXT)["conflicts"])

    def rewrite_reference(self, f, query):
        file = f.feed.cache / (NEXT + ".parquet")
        with duckdb.connect() as db:
            db.execute("CREATE TABLE original AS FROM read_parquet(?)", [str(file)])
            db.execute(f"COPY ({query}) TO ? (FORMAT PARQUET)", [str(file)])

    def test_partial_market_file_keeps_a_nasdaq_dispute_before_and_after_cache_rollover(self):
        for rollover in (False, True):
            with self.subTest(rollover=rollover):
                f = self.staged_market()
                with patch.object(market_cap, "_now", return_value=f.final), \
                        patch.object(market_cap, "_download", return_value=self.payload()):
                    f.job.run(f.final)
                f.job.prepare_closes = None
                self.rewrite_reference(f, "FROM original WHERE symbol!='AAPL'")
                path = f.path.parent / "market_caps/source.json"
                if rollover:
                    screen_data.save_json(path, dict(day="2026-12-29"))
                f.job.run(f.final + timedelta(minutes=10), force=True)
                review = close_review.current(f.snap, NEXT)
                self.assertEqual(review["conflictFields"], {"s:AAPL": ["c"]})
                self.assertEqual(review["nasdaqDisputes"]["s:AAPL"], [12, 12345])
                # After rollover only the disputed Nasdaq observation remains.
                self.assertEqual(review["compared"], 1 if rollover else 2)
                raw = self.payload("$11")
                captured = f.final + timedelta(minutes=20)
                screen_data.save_json(path, dict(day=NEXT, captured=captured.isoformat(), verified=True,
                                      payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest()))
                f.job.run(captured, force=True)
                self.assertFalse(close_review.current(f.snap, NEXT)["conflicts"])

    def test_close_and_volume_cannot_resolve_an_absent_high_price_reference(self):
        f = self.staged_market()
        with patch.object(market_cap, "_now", return_value=f.final), \
                patch.object(market_cap, "_download", return_value=self.payload()):
            f.job.run(f.final)
        f.job.prepare_closes = None
        file = f.feed.cache / (NEXT + ".parquet")
        clean = file.read_bytes()
        self.rewrite_reference(f, "SELECT * REPLACE(IF(symbol='AAPL', 20, high) AS high) FROM original")
        f.job.run(f.final + timedelta(minutes=5), force=True)
        self.assertEqual(close_review.current(f.snap, NEXT)["conflictFields"], {"s:AAPL": ["h", "c"]})
        self.rewrite_reference(f, "FROM original WHERE symbol!='AAPL'")
        raw = self.payload("$11")
        captured = f.final + timedelta(minutes=10)
        screen_data.save_json(f.path.parent / "market_caps/source.json", dict(day=NEXT, captured=captured.isoformat(),
                              verified=True, payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest()))
        f.job.run(captured, force=True)
        after = close_review.current(f.snap, NEXT)
        self.assertEqual(after["conflictFields"], {"s:AAPL": ["h"]})
        self.assertFalse(after["nasdaqDisputes"])
        file.write_bytes(clean)
        f.job.run(f.final + timedelta(minutes=20), force=True)
        self.assertFalse(close_review.current(f.snap, NEXT)["conflicts"])

    def test_primary_evidence_changed_without_a_new_local_bar(self):
        f = self.staged_market()
        f.job.prepare_closes = None
        f.job.run(f.final)
        initial = close_review.current(f.snap, NEXT)
        file = f.feed.cache / (NEXT + ".parquet")
        with duckdb.connect() as db:
            db.execute("CREATE TABLE original AS FROM read_parquet(?)", [str(file)])
            db.execute("UPDATE original SET high=20 WHERE symbol='AAPL'")
            db.execute("COPY original TO ? (FORMAT PARQUET)", [str(file)])
        f.job.run(f.final + timedelta(minutes=10), force=True)
        current = close_review.current(f.snap, NEXT)
        self.assertEqual(current["seq"], initial["seq"])
        self.assertNotEqual(current["evidence"], initial["evidence"])
        self.assertEqual(current["conflictFields"], {"s:AAPL": ["h"]})

    def test_secondary_batch_appears_or_changes_without_a_new_local_bar(self):
        f = self.staged_market()
        f.job.prepare_closes = lambda: None
        f.job.run(f.final)
        initial = close_review.current(f.snap, NEXT)
        self.assertEqual(initial["compared"], 0)
        self.assertEqual(initial["comparison"], "unavailable")
        # A changed quote at the very same capture time cannot withdraw
        # an objection. The second new value is strictly newer evidence.
        for i, (price, offset, disputed) in enumerate((
                ("$12", 0, True), ("$11", 0, True), ("$11", 1, False))):
            raw = self.payload(price)
            screen_data.save_json(f.path.parent / "market_caps/source.json", dict(day=NEXT,
                captured=(f.final + timedelta(minutes=offset)).isoformat(), verified=True, payload=raw.decode(),
                sha256=hashlib.sha256(raw).hexdigest()))
            f.job.run(f.final + timedelta(minutes=10 + i), force=True)
            review = close_review.current(f.snap, NEXT)
            self.assertEqual(review["seq"], initial["seq"])
            self.assertEqual(review["compared"], 2)
            self.assertEqual("s:AAPL" in review["conflicts"], disputed)
            if disputed:
                self.assertEqual(review["nasdaqDisputes"]["s:AAPL"], [12, 12345])


if __name__ == "__main__":
    unittest.main()
