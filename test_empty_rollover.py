"""The next session's live quote cannot disprove yesterday's dated zero print."""
import json
from threading import Event
import unittest
from unittest.mock import Mock

import close_review
from cloud_once import closed_status
from daily_sources import Feeds, parse_quotes
import daily_store as store
from daily_update import DailyUpdater, recheck_absences, remember
from market_sessions import session_close
from market_snapshot import Snapshot
import screen_data
import security_master as ids
import session_evidence
import terminal
from test_close_sequence import quote
import test_daily_recovery as recovery
from test_updates import BASE, NEXT, make_bar, utc


DAY = "2026-12-29"
TOMORROW = "2026-12-30"


class EmptyRollover(unittest.TestCase):
    def setUp(self):
        self.f = f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        names = {k: dict(name=v.name, category=v.category, exchange_code=v.exchange_code)
                 for k, v in f.job.identities.items()}
        self.book = ids.observe(f.path, DAY, names)
        remember(f.db, "directory_day", DAY)
        with f.db:
            f.db.executemany("INSERT INTO runs VALUES(?,1,0,NULL,'',0)", [(BASE,), (NEXT,), (DAY,)])
        close_review.save(f.db, DAY, {"step": 2, "market": "ready"})
        rest = f.job.gaps(f.db, DAY) - {f.key}
        store.append(f.db, DAY, [make_bar(k, DAY) for k in rest], rest, book=self.book)
        state = self.run_at("06:30", partial=True, volume=0)
        self.assertEqual((state["step"], state["emptySymbols"]), (3, [f.key]))
        self.assertEqual(session_evidence.empty_receipts(f.db, DAY), {f.key: self.book[f.key].sid})

    def run_at(self, clock, *, day=DAY, body=None, **fields):
        f = self.f
        feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(feed.close)
        if body is None:
            body = quote(**fields).replace(NEXT.encode(), day.encode())
        feed.get = Mock(return_value=(body, {}))
        feed.stocks = Mock(return_value=[])
        feed.kline = Mock(return_value=[])
        feed.history = Mock(return_value=[])
        feed.consolidated = feed.halt_feed = Mock(return_value=b"")
        job = DailyUpdater(Snapshot(f.path, data_dir=f.root), lambda: None, feeds=lambda *_: feed)
        self.assertTrue(job.run(utc(TOMORROW + "T" + clock)))
        self.feed = feed
        return job.status()

    def test_not_yet_due_at_final_then_next_session_print_is_not_a_revocation(self):
        f = self.f
        # Exercise a persisted timer straddling the final checkpoint.
        with f.db:
            f.db.execute("""UPDATE checked SET retry=? WHERE day=? AND ticker=?
                          AND source IN ('quote','quote_sid')""",
                         (int(utc(TOMORROW + "T14:30").timestamp()), DAY, f.key))
        self.assertEqual(self.run_at("13:30")["emptySymbols"], [f.key])
        self.feed.get.assert_not_called()
        self.check_rollover()

    def test_missed_morning_run_uses_the_original_six_hour_retry(self):
        self.check_rollover()

    def check_rollover(self):
        f = self.f
        state = self.run_at("18:30", day=TOMORROW, at="13:30:01")
        self.assertEqual((state["step"], state["missingSymbols"], state["emptySymbols"]), (4, [], [f.key]))
        self.assertEqual(close_review.read(f.db, DAY)["empty"], [f.key])
        self.assertEqual(session_evidence.empty_receipts(f.db, DAY), {f.key: self.book[f.key].sid})
        self.assertFalse(store.read_rows(f.key, path=f.path))
        self.feed.kline.assert_not_called()
        self.feed.history.assert_not_called()
        fresh = closed_status(Snapshot(f.path, data_dir=f.root), utc(TOMORROW + "T18:31"))
        self.assertEqual((fresh["emptySymbols"], fresh["missingSymbols"]), ([f.key], []))
        retry = dict(f.db.execute("SELECT source,retry FROM checked WHERE day=? AND ticker=?", (DAY, f.key)))
        self.assertEqual(retry["quote"], retry["quote_sid"])
        self.assertGreater(retry["quote"], state["checked"])

    def test_no_match_is_neither_a_revocation_nor_a_new_empty_receipt(self):
        state = self.run_at("13:30", body=b'v_pv_none_match=""')
        self.assertEqual(state["emptySymbols"], [self.f.key])
        self.assertEqual(self.run_at("18:30")["emptySymbols"], [self.f.key])
        self.feed.get.assert_not_called()

    def test_no_answer_cannot_hide_a_correction_at_the_next_checkpoint(self):
        f = self.f
        state = self.run_at("12:45", body=b'v_pv_none_match=""')
        self.feed.get.assert_called_once()
        self.assertEqual((state["step"], state["emptySymbols"]), (3, [f.key]))
        state = self.run_at("13:30", at="16:00:03")
        self.feed.get.assert_called_once()
        self.assertEqual((state["step"], state["emptySymbols"], state["missingSymbols"]), (4, [], []))
        self.assertEqual(store.read_rows(f.key, path=f.path)[0][-2:], (12345, "tencent_close"))

    def test_unknown_legacy_receipt_cannot_acquire_a_new_binding_after_rollover(self):
        f = self.f
        with f.db:
            f.db.execute("DELETE FROM checked WHERE source='quote_sid'")
        state = self.run_at("18:30", day=TOMORROW, at="13:30:01")
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], [f.key]))
        self.assertFalse(f.db.execute("SELECT 1 FROM checked WHERE source='quote_sid'").fetchall())

    def test_broken_pair_cannot_be_renewed_by_an_unrelated_date(self):
        f = self.f
        with f.db:
            f.db.execute("UPDATE checked SET retry=retry+1 WHERE source='quote_sid'")
        state = self.run_at("18:30", day=TOMORROW, at="13:30:01")
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], [f.key]))
        self.check_unbound_retry()

    def check_unbound_retry(self):
        f = self.f
        result = f.db.execute("SELECT result FROM checked WHERE day=? AND ticker=? AND source='quote'",
                              (DAY, f.key)).fetchone()
        self.assertEqual(result[0], "absent")
        self.feed.history.assert_called_once()

    def test_other_dates_cannot_hide_a_partial_or_invalid_response(self):
        mapping = {"AAPL": self.f.key, "ABR-D": self.f.pref}
        rolled = quote().replace(NEXT.encode(), TOMORROW.encode())
        for partial in (quote(partial=True), quote(partial=True, price=""),
                        quote().replace(b"USD", b"EUR"), b'v_usAAPL="200~short'):
            for lines in ((rolled, partial), (partial, rolled)):
                unanswered = set()
                bars, empty = parse_quotes(b"\n".join(lines), session_close(NEXT), mapping, unanswered=unanswered)
                self.assertEqual(unanswered, {self.f.pref})
                self.assertEqual((bars, empty), ([], set()))

    def test_same_day_disagreement_is_not_an_empty_and_stays_blocked_after_roll(self):
        f = self.f
        body = b"\n".join((quote(partial=True, volume=0), quote(partial=True))).replace(NEXT.encode(), DAY.encode())
        self.assertEqual(self.run_at("13:30", body=body)["missingSymbols"], [f.key])
        self.assertEqual(self.run_at("18:30", day=TOMORROW, at="13:30:01")["missingSymbols"], [f.key])
        result = f.db.execute("SELECT result FROM checked WHERE day=? AND ticker=? AND source='quote'",
                              (DAY, f.key)).fetchone()
        self.assertEqual(result[0], "mismatch")

    def test_late_print_can_also_veto_a_halt_without_changing_other_diagnostics(self):
        f = self.f
        snap = Snapshot(f.path, data_dir=f.root)
        root = f.root / "screening"
        state = dict(day=DAY, emptySymbols=[], haltedSymbols=[f.key], phase="error", missingSymbols=[f.pref],
                     identityHolds=[f.pref], review={"zeroPending": [f.pref]}, error="保留")
        screen_data.save_json(root / "closing_quotes" / (DAY + ".json"),
                              {"AAPL": dict(asof=DAY, time=DAY + " 16:00:02", source="tencent_us",
                                            price=11, volume=1, securityId=self.book[f.key].sid)})
        after = recheck_absences(snap, state, root)
        self.assertEqual((after["haltedSymbols"], after["missingSymbols"]), ([], sorted([f.key, f.pref])))
        self.assertEqual((after["phase"], after["error"]), ("error", "保留"))
        self.assertIn("其中 1 个证券身份待核实", after["message"])
        self.assertIn("零成交待核 1 个", after["message"])
        self.assertEqual(state["haltedSymbols"], [f.key])

    def test_local_status_handles_corrupt_then_recovered_archive_without_refreshing_the_feed(self):
        f = self.f
        snap = Snapshot(f.path, data_dir=f.root)
        state = closed_status(snap, utc(TOMORROW + "T13:30"))
        with terminal.LocalServer(0, snap) as server:
            server.updater = Mock()
            server.updater.status.return_value = state
            handler = object.__new__(terminal.Handler)
            handler.server = server
            handler.respond = Mock()
            path = server.screen.root / "closing_quotes" / (DAY + ".json")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"{")
            handler.api("/api/update/status", {})
            self.assertEqual(handler.respond.call_args.kwargs["status"], 503)
            self.assertIn("收盘凭据", json.loads(handler.respond.call_args.args[0])["error"])
            screen_data.save_json(path, {"AAPL": dict(asof=DAY, time=DAY + " 16:00:02", source="tencent_us",
                                                      price=11, volume=1, securityId=self.book[f.key].sid)})
            handler.api("/api/update/status", {})
            reply = json.loads(handler.respond.call_args.args[0])
            self.assertEqual((reply["emptySymbols"], reply["missingSymbols"]), ([], [f.key]))
            self.assertEqual(reply["checked"], state["checked"])
            self.assertEqual(state["emptySymbols"], [f.key])

    def test_same_session_positive_partial_reopens_the_gap(self):
        state = self.run_at("13:30", at="16:00:03", partial=True)
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], [self.f.key]))
        self.assertFalse(store.read_rows(self.f.key, path=self.f.path))

    def test_complete_same_session_correction_can_fill_the_gap(self):
        state = self.run_at("13:30", at="16:00:03")
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], []))
        self.assertEqual(store.read_rows(self.f.key, path=self.f.path),
                         [(DAY, 10, 12, 9, 11, 12345, "tencent_close")])

    def test_retired_issuer_cannot_keep_the_no_trade_status(self):
        f = self.f
        with f.db:
            f.db.execute("UPDATE checked SET result='retired' WHERE source='quote_sid'")
        state = self.run_at("18:30", day=TOMORROW, at="13:30:01")
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], [f.key]))
        self.check_unbound_retry()
