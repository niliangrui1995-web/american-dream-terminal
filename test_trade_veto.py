"""A positive share field can veto a zero, never create a trade by itself."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_review
import daily_store as store
from daily_update import recheck_absences
import gap_reasons
import point_in_time
import screen_data
import session_evidence
from test_support import start_case
import test_close_sequence as sequence
from test_close_sequence import quote
import test_empty_rollover as rollover
import test_session_evidence as halts
from test_updates import BASE, NEXT, make_bar


def partial(**changes):
    fields = quote(partial=True, price="", volume=113).split(b"~")
    for key, value in changes.items():
        fields[int(key)] = value
    return b"~".join(fields)


class TradeVeto(unittest.TestCase):
    def test_partial_quantity_cannot_certify_zero_in_either_order(self):
        case = start_case(self, sequence.PrimarySequence())
        f = case.f
        zero = quote(partial=True, volume=0)
        for row in (partial(), partial(**{"3": b"null"}), partial(**{"6": b""}),
                    partial(**{"36": b"0"}), b"~".join(partial().split(b"~")[:36])):
            for lines in ((row, zero), (zero, row)):
                with self.subTest(row=row[:40], zero_first=lines[0] == zero):
                    plan, feed, archived = case.receive(*lines, quote(other=True))
                    self.assertEqual(feed.rejected_quotes, {f.key})
                    self.assertEqual(plan.checked[f.key, "quote"][0], "mismatch")
                    self.assertIsNone(archived)
                    self.assertFalse(screen_data.parse_closing_quotes(
                        b"\n".join(lines), NEXT, {"AAPL": f.key}))
        self.assertEqual(len(store.read_rows(f.pref, path=f.path)), 1)
        self.assertFalse(store.read_rows(f.key, path=f.path))

    def test_recheck_reopens_a_dated_zero_and_a_newer_real_bar_can_resolve_it(self):
        case = start_case(self, sequence.PrimarySequence())
        f = case.f
        f.write_close(volume=0)
        plan, feed, archived = case.receive(partial())
        self.assertEqual(feed.rejected_quotes, {f.key})
        self.assertEqual(plan.checked[f.key, "quote"][0], "mismatch")
        self.assertEqual(archived["volume"], 0)
        self.assertFalse(store.read_rows(f.key, path=f.path))
        plan, _, actual = case.receive(quote(at="16:00:04"))
        self.assertNotIn(f.key, plan.missing)
        self.assertEqual(actual["volume"], 12345)

    def test_a_later_zero_cannot_replace_an_archived_positive_in_either_route(self):
        case = start_case(self, sequence.PrimarySequence())
        f = case.f
        f.write_close()
        zero = quote(partial=True, volume=0, at="16:00:04")
        plan, _, original = case.receive(zero)
        self.assertEqual(plan.checked[f.key, "quote"][0], "mismatch")
        self.assertEqual(original["volume"], 12345)
        names = {"AAPL": dict(id=f.key, name="Apple Inc.", category="equity_candidate",
                              exchange_code="Q", securityId=case.sid)}
        feed = Mock()
        feed.get.return_value = zero, {}
        saved = screen_data.sync_closing_quotes(f.root / "screening", NEXT, names, feed, str, recheck={"AAPL"})
        feed.get.assert_called_once()
        self.assertEqual(saved["AAPL"], original)

    def test_same_day_objection_survives_the_live_feed_rolling_forward(self):
        case = start_case(self, rollover.EmptyRollover())
        body = b"\n".join((quote(partial=True, volume=0), partial())).replace(NEXT.encode(), rollover.DAY.encode())
        state = case.run_at("13:30", body=body)
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], [case.f.key]))
        state = case.run_at("18:30", day=rollover.TOMORROW, at="13:30:01")
        case.feed.get.assert_called_once()
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], [case.f.key]))
        self.assertFalse(store.read_rows(case.f.key, path=case.f.path))

    def test_former_zero_reopens_and_retries_until_an_actual_bar_arrives(self):
        case = start_case(self, rollover.EmptyRollover())
        f = case.f
        state = case.run_at("13:30", body=partial().replace(NEXT.encode(), rollover.DAY.encode()))
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], [f.key]))
        state = case.run_at("18:30", partial=True, volume=0)
        case.feed.get.assert_called_once()
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], [f.key]))
        state = case.run_at("19:30", at="16:02:00")
        self.assertEqual((state["emptySymbols"], state["missingSymbols"]), ([], []))
        self.assertEqual(store.read_rows(f.key, path=f.path)[0][-2:], (12345, "tencent_close"))
        self.assertFalse(f.db.execute("SELECT 1 FROM checked WHERE day=? AND ticker=?",
                                      (rollover.DAY, f.key)).fetchone())

    def test_unrelated_evidence_preserves_real_zeros_and_complete_trades(self):
        case = start_case(self, sequence.PrimarySequence())
        f = case.f
        zero = quote(partial=True, volume=0, price="")
        f.write_close(securityId="retired")
        plan, _, _ = case.receive(zero, partial().replace(NEXT.encode(), BASE.encode()),
                                  partial(**{"30": (NEXT+" 15:59:59").encode()}))
        self.assertEqual(plan.checked[f.key, "quote"][0], "empty")
        f.now += timedelta(hours=7)
        plan, _, record = case.receive(partial(), quote(volume=113))
        self.assertNotIn(f.key, plan.missing)
        self.assertEqual((record["price"], record["volume"]), (11, 113))

    def test_a_replayed_zero_cannot_erase_a_same_issue_objection_after_restart(self):
        zero = quote(partial=True, volume=0)
        for first in ((partial(),), (zero, partial()), (partial(**{"6": b""}),)):
            with self.subTest(first=first):
                case = start_case(self, sequence.PrimarySequence())
                f = case.f
                plan, _, saved = case.receive(*first)
                self.assertIn(f.key, plan.missing)
                self.assertIsNone(saved)
                for replay in (zero, quote(partial=True, volume=0, at="16:01:00")):
                    plan, _, saved = case.receive(replay)
                    self.assertEqual(plan.checked[f.key, "quote"][0], "mismatch")
                    self.assertNotIn(f.key, session_evidence.no_trade(f.db, NEXT, f.job.identities)[0])
                    self.assertIsNone(saved)
                    self.assertFalse(store.read_rows(f.key, path=f.path))
                plan, _, _ = case.receive(quote(at="16:02:00"))
                self.assertNotIn(f.key, plan.missing)
                self.assertFalse(f.db.execute("SELECT 1 FROM checked WHERE day=? AND ticker=?",
                                              (NEXT, f.key)).fetchone())

    def test_old_issue_other_session_or_unrelated_mismatch_does_not_veto_zero(self):
        case = start_case(self, sequence.PrimarySequence())
        f = case.f
        plan, _, _ = case.receive(partial().replace(b"AAPL.OQ", b"AAPL.N"))
        self.assertEqual(plan.checked[f.key, "quote"][0], "mismatch")
        self.assertNotIn((f.key, "quote_positive"), plan.checked)
        with f.db:
            f.db.executemany("INSERT INTO checked VALUES(?,?,'quote_positive',?,0)",
                             [(NEXT, f.key, "retired"), (BASE, f.key, case.sid), (NEXT, f.pref, case.sid)])
        plan, _, _ = case.receive(quote(partial=True, volume=0))
        self.assertEqual(plan.checked[f.key, "quote"][0], "empty")
        self.assertEqual(session_evidence.no_trade(f.db, NEXT, f.job.identities)[0], {f.key})

    def test_partial_quantity_vetoes_promotion_of_a_halt_and_preserves_the_gap(self):
        case = start_case(self, sequence.PrimarySequence())
        f = case.f
        f.now = halts.NOW
        plan, feed, _ = case.receive(partial(), quote(other=True))
        feed.kline = Mock(return_value=[])
        plan.stock_history(feed, NEXT)
        feed.halt_feed = Mock(return_value=halts.rss())
        book = f.job.identities
        snap = SimpleNamespace(directory_day=NEXT, dbfile=f.path, issues=book)
        pool = {"AAPL": dict(id=f.key, securityId=case.sid, last=BASE)}
        plan.references = [replace(make_bar(f.pref, NEXT), source="marketparquet")]
        with patch.object(session_evidence.clock, "time", return_value=f.now.timestamp()):
            f.job.review_day(f.db, NEXT, 4, {}, int(f.now.timestamp()), True, plan, feed, live=True)
        self.assertNotIn(f.key, close_review.read(f.db, NEXT)["empty"])
        self.assertNotIn(f.key, plan.halted)
        self.assertNotIn(f.key, session_evidence.confirmed(f.db, NEXT, book))
        self.assertEqual(session_evidence.no_trade(f.db, NEXT, book), (set(), set()))
        self.assertEqual(point_in_time.check_membership(snap, NEXT, pool, preview=True), 1)
        self.assertFalse(store.read_rows(f.key, path=f.path))

    def test_archived_halt_needs_the_same_day_and_issue_to_be_challenged(self):
        f = start_case(self, halts.GapTests())
        session_evidence.reconcile(f.plan, f.feed)
        day, key, book = NEXT, f.key, f.book
        sid = book[key].sid
        for received, subject in ((BASE, sid), (day, "retired"), (day, sid)):
            with f.db:
                f.db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,'quote_positive',?,0)",
                             (received, key, subject))
            expected = set() if (received, subject) == (day, sid) else {key}
            self.assertEqual(session_evidence.no_trade(f.db, day, book)[1], expected)
        self.assertTrue(f.new_plan().priority_gap(key))
        old = dict(day=day, phase="current", emptySymbols=[], haltedSymbols=[key], missingSymbols=[],
                   missing=0, gapReasons={})
        fresh = recheck_absences(SimpleNamespace(directory_day=day, dbfile=f.path, issues=book), old, f.root)
        self.assertEqual((fresh["missingSymbols"], fresh["haltedSymbols"]), ([key], []))
        self.assertEqual(fresh["gapReasons"], {"invalid": [key]})
        reasons = gap_reasons.classify(f.db, day, book, f.root, {key}, [], set(), set(),
                                       prints={key: {"volume": 0}})
        self.assertEqual(reasons, {"invalid": [key]})
        session_evidence.reconcile(f.new_plan(), f.feed)
        self.assertNotIn(key, session_evidence.confirmed(f.db, day, book))
