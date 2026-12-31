"""Operational failures, unknowns and verified no-trade sessions stay distinct."""
from datetime import timedelta
import gzip
import json
from threading import Event
from unittest.mock import Mock, patch
import unittest

import close_preview
import cloud_once
from daily_sources import Feeds, Unavailable
from daily_update import recheck_absences
import gap_reasons
from market_snapshot import Snapshot
import screen_data
import screener
import test_close_preview as previews
import test_daily_recovery as daily
import test_historical_daily as history
from test_screen_data import save_events
from test_updates import make_bar


class GapReasons(unittest.TestCase):
    def setUp(self):
        self.f = f = daily.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.snapshot = Snapshot(f.path, data_dir=f.root)
        self.root = f.root / "screening"

    def status(self):
        return cloud_once.closed_status(self.snapshot.refreshed(), self.f.now)

    def test_network_failure_is_not_a_zero_or_an_absence_and_the_next_checkpoint_clears_it(self):
        f = self.f
        f.feed.quotes = Mock(side_effect=Unavailable("429"))
        with self.assertLogs("daily", "WARNING"):
            p = f.plan()
            p.stocks(f.feed, f.day)
            p.finish()
        status = self.status()
        self.assertIn(f.key, status["gapReasons"]["unavailable"])
        self.assertFalse(status["emptySymbols"] or status["haltedSymbols"])
        self.assertNotIn((f.key, "quote"), f.plan().checked)
        # Another symbol now has data. The remaining absence is still unknown.
        f.feed.quotes = Mock(return_value=([make_bar(f.pref, f.day)], set()))
        p = f.plan(checkpoint=True)
        p.stocks(f.feed, f.day)
        self.assertIn(f.key, self.status()["gapReasons"]["unanswered"])
        self.assertNotIn(f.pref, self.status()["missingSymbols"])
        self.assertNotIn((f.key, "quote_problem"), f.plan().checked)
        # Even a week-long negative receipt cannot suppress the next checkpoint.
        p.record([f.key], "quote", "absent", 7 * 86400)
        self.assertNotIn(f.key, f.plan().want("quote"))
        f.feed.quotes.return_value = ([make_bar(f.key, f.day)], set())
        f.plan(checkpoint=True).stocks(f.feed, f.day)
        self.assertNotIn(f.key, self.status()["missingSymbols"])
        self.assertFalse(f.db.execute("SELECT 1 FROM checked WHERE ticker=?", (f.key,)).fetchall())

    def test_feed_rejection_cannot_become_seven_day_negative_cache(self):
        f = self.f
        feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(feed.close)
        for payload in (b"", b'{"code":-1,"data":{}}', b'{"code":0,"data":[]}', b'{}'):
            feed.get = Mock(return_value=(payload, {}))
            with self.assertRaises(Unavailable):
                feed.kline(f.key, f.day, "Q")
        feed.get = Mock(return_value=(b'{"code":0,"data":{}}', {}))
        self.assertEqual(feed.kline(f.key, f.day, "Q"), [])
        p = f.plan()
        p.record([f.key], "quote", "absent", 3600)
        f.feed.kline = Mock(side_effect=Unavailable("503"))
        with self.assertLogs("daily", "WARNING"):
            p.stock_history(f.feed, f.day)
        self.assertNotIn((f.key, "daily"), p.checked)
        self.assertIn(f.key, self.status()["gapReasons"]["unavailable"])
        f.feed.kline = Mock(return_value=[])
        f.plan(checkpoint=True).stock_history(f.feed, f.day)
        self.assertIn(f.key, self.status()["gapReasons"]["unanswered"])

    def test_an_isolated_error_keeps_its_timer_but_only_a_market_outage_sets_error(self):
        f = self.f
        p = f.plan(finalizing=True)
        p.save([make_bar(k, f.day) for k in p.missing if k != f.key])
        p.feed_problem([f.key], "daily", "failed")
        p.issues.add("个股日线")
        p.finish()
        report = self.status()
        self.assertEqual((report["phase"], report["error"]), ("partial", ""))
        self.assertEqual(report["missingSymbols"], [f.key])
        self.assertIn("待重试", report["message"])
        self.assertEqual(report["gapReasons"]["unavailable"], [f.key])
        self.assertEqual(report["retry"], f.stamp + 1800)
        p.issues.add("市场日文件")
        p.finish()
        self.assertEqual(self.status()["phase"], "error")
        self.assertIn("市场日文件", self.status()["error"])

    def test_historical_outage_stays_in_backlog_and_expires_without_erasing_evidence(self):
        h = history.HistoricalDaily()
        self.addCleanup(h.doCleanups)
        h.setUp()
        f = h.f
        with f.db:
            f.db.execute("DELETE FROM checked WHERE source IN ('daily','history')")
        h.activate()
        h.feed.get.return_value = b'{"code":-1,"data":{}}', {}
        with self.assertLogs("daily", "WARNING"):
            first = h.run_at(history.ROLL).status()
            last = h.run_at(history.ROLL + timedelta(days=29)).status()
        for report in (first, last):
            self.assertEqual(report["backlog"], 1)
            self.assertEqual(report["error"], "")
            self.assertNotEqual(report["phase"], "error")
        before = f.db.execute("SELECT checked FROM runs WHERE day=?", (f.day,)).fetchone()[0]
        calls = h.feed.get.call_count
        self.assertGreaterEqual(calls, 2)
        ended = h.run_at(history.ROLL + timedelta(days=32)).status()
        self.assertEqual(ended["backlog"], 0)
        self.assertEqual(h.feed.get.call_count, calls)
        self.assertEqual(f.db.execute("SELECT checked FROM runs WHERE day=?", (f.day,)).fetchone()[0], before)
        self.assertIn((f.key, "daily_problem"), f.plan().checked)
        self.assertIn(f.key, f.job.gaps(f.db, f.day))

    def test_bound_trade_reopens_a_zero_and_unanswered_symbols_keep_their_own_reason(self):
        f = self.f
        p = f.plan()
        p.record([f.key], "quote", "empty", 86400)
        p.record([f.pref], "quote", "absent", 86400)
        old = self.status()
        self.assertIn(f.key, old["emptySymbols"])
        f.write_close(securityId="another")
        self.assertEqual(recheck_absences(self.snapshot, old, self.root), old)
        f.write_close(time=f.day + " 10:00:00")
        self.assertEqual(recheck_absences(self.snapshot, old, self.root), old)
        f.write_close()
        fresh = recheck_absences(self.snapshot, old, self.root)
        self.assertIn(f.key, fresh["gapReasons"]["positive"])
        self.assertIn(f.pref, fresh["gapReasons"]["unanswered"])
        self.assertNotIn(f.key, fresh["emptySymbols"])
        self.assertIn(f.key, old["emptySymbols"])
        self.assertEqual(self.status()["gapReasons"], fresh["gapReasons"])
        # When there was no zero or halt, a newly archived close still matters.
        with f.db:
            f.db.execute("DELETE FROM checked WHERE ticker=?", (f.key,))
        f.write_close(volume=0)
        first = self.status()
        f.write_close()
        self.assertIn(f.key, recheck_absences(self.snapshot, first, self.root)["gapReasons"]["positive"])

    def test_partition_cannot_swap_a_conflict_for_a_print_or_guess_from_the_symbol(self):
        f = self.f
        f.write_close(price=.01)
        keys = {f.key, f.pref, "s:HELD", "s:BAD", "s:CTA", "s:CONFLICT", "i:INDEX", "s:UNKNOWN"}
        with f.db:
            f.db.executemany("INSERT INTO checked VALUES(?,?,?,?,0)", [
                (f.day, f.pref, "quote_problem", "blocked"),
                (f.day, "s:HELD", "quote", "absent"), (f.day, "s:BAD", "quote", "mismatch"),
                (f.day, "s:CONFLICT", "daily", "close_conflict"), (f.day, "s:UNKNOWN", "daily", "absent")])
        result = gap_reasons.classify(f.db, f.day, self.snapshot.issues, self.root, keys,
                                      ["s:HELD"], {"s:CTA"}, set())
        self.assertEqual(result, dict(positive=[f.key], unavailable=[f.pref], identity=["s:HELD"],
                                      prior=["s:CTA"], rejected=["s:BAD", "s:CONFLICT"],
                                      pending=["i:INDEX"], unanswered=["s:UNKNOWN"]))
        self.assertEqual(sorted(k for rows in result.values() for k in rows), sorted(keys))
        self.assertEqual(gap_reasons.refresh(result, keys, {"s:CTA", "s:HELD"}), result)
        legacy = gap_reasons.from_status(f.db, dict(day=f.day, missingSymbols=sorted(keys),
                    identityHolds=["s:HELD"], review=dict(priorCloseOnly=["s:CTA"])),
                    self.snapshot.issues, self.root, legacy=True)
        self.assertEqual(legacy["conflict"], ["s:CONFLICT"])
        self.assertEqual(legacy["invalid"], ["s:BAD"])
        bad = self.root / "closing_quotes" / (f.day + ".json")
        bad.write_text("!", encoding="utf-8")
        with self.assertLogs("daily", "WARNING"):
            self.assertFalse(gap_reasons.positive_prints(self.root, f.day, self.snapshot.issues, keys))

    def test_denial_does_not_prove_conflicting_trades_or_a_day_without_a_trade(self):
        f = self.f
        def reason():
            return gap_reasons.classify(f.db, f.day, self.snapshot.issues, self.root, {f.key}, [], set(), set())

        with f.db:
            f.db.executemany("INSERT INTO checked VALUES(?,?,?,?,0)", [
                (f.day, f.key, "daily", "close_conflict"), (f.day, f.key, "quote", "mismatch")])
        self.assertEqual(reason(), {"rejected": [f.key]})
        sid = self.snapshot.issues[f.key].sid
        def save(value):
            with f.db:
                f.db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,'history_close',?,0)",
                             (f.day, f.key, json.dumps(value)))
        stamp = int((f.close + timedelta(hours=1)).timestamp())
        for bad in ([sid, stamp, []], ["another", stamp, [11.09, 95]], [sid, stamp, [11, .01]],
                    [sid, stamp - 86400, [11, 95]], [sid, stamp, [True, 95]], [sid, 10**42, [11, 95]]):
            save(bad)
            self.assertEqual(reason(), {"rejected": [f.key]})
        save([sid, stamp, [11.09, 95]])
        self.assertEqual(reason(), {"positive": [f.key]})
        f.write_close(price=11.09, volume=89)
        self.assertEqual(reason(), {"conflict": [f.key]})
        save([sid, stamp, [11.09, 90]])
        self.assertEqual(reason(), {"positive": [f.key]})
        save([sid, stamp, [11.085, 90]])
        self.assertEqual(reason(), {"positive": [f.key]})
        save([sid, stamp, [11.08, 90]])
        self.assertEqual(reason(), {"conflict": [f.key]})
        f.write_close(volume=0)
        save([sid, stamp, [11.08, 1]])
        self.assertEqual(reason(), {"conflict": [f.key]})
        save(None)
        self.assertEqual(reason(), {"zero": [f.key]})
        self.assertEqual(f.plan().checked[(f.key, "daily")][0], "close_conflict")

    def test_archive_arrival_rechecks_both_sources_without_restarting_the_day(self):
        f = self.f
        p = f.plan()
        for source in ("daily", "quote"):
            p.record([f.key], source, "absent", 3600)
        f.job.remember_history_closes(f.db, f.day, {f.key: (11.09, 95)}, int(f.close.timestamp())+3600)
        p.record([f.key], "quote", "mismatch", 3600)
        p.record([f.key], "daily", "close_conflict", 3600)
        original = status = self.status()
        self.assertIn(f.key, status["gapReasons"]["positive"])
        for qty, reason in ((89, "conflict"), (94, "positive"), (95, "positive")):
            f.write_close(price=11.09, volume=qty)
            status = recheck_absences(self.snapshot, status, self.root)
            self.assertEqual(self.status()["gapReasons"], status["gapReasons"])
            self.assertIn(f.key, status["gapReasons"][reason])
            self.assertEqual(dict(original, gapReasons=status["gapReasons"]), status)

    def test_distinguishes_unsupported_code_invalid_and_actual_no_reply(self):
        f = self.f
        codes = ["s:XX.U", "s:XX.W", "s:NE.A", "s:TINY", "s:SMALL", "s:ZERO", "s:DENIED"]
        with f.db:
            f.db.executemany("INSERT INTO checked VALUES(?,?,?,?,0)", [
                (f.day, k, "daily", "absent") for k in codes[:-3]] + [
                (f.day, "s:SMALL", "daily", "invalid"), (f.day, "s:ZERO", "quote", "empty"),
                (f.day, "s:DENIED", "quote", "mismatch"), (f.day, "s:DENIED", "daily", "close_conflict")])
        start = f.db.total_changes
        result = gap_reasons.classify(f.db, f.day, self.snapshot.issues, self.root, set(codes), [], set(), set())
        self.assertEqual(result, dict(unsupported=sorted(codes[:3]), unanswered=["s:TINY"], invalid=["s:SMALL"],
                                      zero=["s:ZERO"], rejected=["s:DENIED"]))
        self.assertEqual(start, f.db.total_changes)
        self.assertEqual(gap_reasons.classify(f.db, f.day, self.snapshot.issues, self.root, set(codes), [],
                                              set(), set(codes)), {"conflict": sorted(codes)})

    def test_same_issue_trade_cannot_turn_into_a_confirmed_zero_after_the_source_rolls(self):
        f = self.f
        p = f.plan()
        p.record([f.key], "quote", "empty", 3600)
        first = self.status()
        self.assertIn(f.key, first["emptySymbols"])
        sid = self.snapshot.issues[f.key].sid
        stamp = int(f.close.timestamp()) + 3600
        for proof in (["old", stamp, [11.09, 95]], [sid, stamp - 86400, [11.09, 95]], [sid, stamp, [11.09, 95]]):
            with f.db:
                f.db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,'history_close',?,0)",
                             (f.day, f.key, json.dumps(proof)))
            cold = self.status()
            reopened = recheck_absences(self.snapshot, first, self.root)
            self.assertEqual(reopened["gapReasons"], cold["gapReasons"])
            self.assertEqual(reopened["emptySymbols"], cold["emptySymbols"])
            self.assertEqual(f.key in cold["emptySymbols"], proof[:2] != [sid, stamp])
        self.assertIn(f.key, cold["gapReasons"]["conflict"])
        self.assertIn(f.key, f.plan(checkpoint=True).want("quote"))
        self.assertIn(f.key, first["emptySymbols"])
        self.assertIn(f.key, f.job.gaps(f.db, f.day))
        self.assertEqual(reopened["checked"], first["checked"])


class PreviewIndependence(unittest.TestCase):
    def setUp(self):
        self.f = f = previews.ClosePreviewTests()
        self.addCleanup(f.doCleanups)
        f.setUp()

    def test_missing_optional_source_preserves_rows_and_diagnostics_only_for_the_new_packet(self):
        f = self.f
        f.status.update(gapReasons={"unanswered": ["s:GAP"]}, missingSymbols=["s:GAP"],
                        emptySymbols=["s:EMPTY"], haltedSymbols=["s:HALT"],
                        review={"priorCloseOnly": ["s:PRIOR"], "conflicts": ["s:BAD"]})
        with patch.object(close_preview.preview_nasdaq, "moves", side_effect=ValueError("source")), \
                self.assertLogs("daily", "WARNING"):
            summary, blob, _ = f.build()
        packet = json.loads(gzip.decompress(cloud_once.blocks.extract(blob, "bars")))
        self.assertEqual(summary["stocks"], 1)
        self.assertIn("s:ABC", packet["rows"])
        self.assertNotIn("moves", packet)
        self.assertEqual(packet["coverage"]["review"], f.status["review"])
        self.assertEqual(packet["coverage"]["gapReasons"], f.status["gapReasons"])
        legacy = close_preview.build(f.snapshot, f.status, f.pending, f.before, f.now, moves=False)[1]
        self.assertEqual(cloud_once._previous_packet(blob, True), legacy)

    def test_transient_source_failure_uses_a_reverified_pair_for_raw_display_only(self):
        f = self.f
        folder = save_events(f.root, [("OUT", f.base, "2:1")], [("OUT", f.base, .5)], end=f.base)
        manifest = screen_data.read_json(folder / "events.json")
        manifest["files"] = {key: f.base + "T21:40:00Z" for key in screen_data.EVENT_FILES}
        screen_data.save_json(folder / "events.json", manifest)
        for name in ("stocks", "Feeds", "stock_day", "sync_closing_quotes", "sync_events", "screening"):
            self.enterContext(patch.object(screener, name))
        self.enterContext(patch.object(screener.quote_identity, "migrate"))
        self.enterContext(patch.object(screener.market_cap, "screen_data_source", return_value=({}, f.day, "Nasdaq")))
        self.enterContext(patch.object(screener.screen_publication, "recover"))
        screener.stock_day.return_value = f.day
        screener.stocks.return_value = {}
        screener.sync_closing_quotes.return_value = f.pending.quotes
        screener.sync_events.side_effect = Unavailable("network")
        with self.assertLogs(level="WARNING"), self.assertRaises(screener.ActionsPending) as pending:
            screener.execute(f.snapshot, root=f.root, progress=lambda _: None)
        self.assertEqual(pending.exception.through, f.base)
        (folder / "stock_split_events.parquet").write_bytes(b"invalid")
        with self.assertLogs(level="WARNING"), self.assertRaisesRegex(ValueError, "清单不一致"):
            screener.execute(f.snapshot, root=f.root, progress=lambda _: None)
        screener.screening.assert_not_called()
