"""Dated, synthetic action records over a frozen publication. No external feeds."""
from copy import deepcopy
from dataclasses import replace
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import close_preview
import close_review
import cloud_blocks
from corporate_actions import Actions
import daily_store as store
from listing_continuity import SLBT as notice
from market_sessions import session_close
from market_snapshot import Snapshot
import preview_adjustments as preview
import security_master as ids
from test_listing_continuity import BASE, MON, SLBT, TUE, WED, edition, record
from test_screen_data import save_events
from test_updates import fixture, utc


THU = "2026-12-31"
A, B = "s:QAX.A", "s:QAX.B"


class PendingAdjustments(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        db = self.root / "updates" / "daily.sqlite3"
        for day in (BASE, MON, TUE, WED, THU):
            directory, refs = edition(day)
            for key in (A, B):
                directory[key] = record(key, f"Fixture Class {key[-1]} Common Stock", "N")
            issues = ids.observe(db, day, directory, refs)
        self.days = [TUE, WED, THU]
        self.before = dict(asof=TUE, ledgerThrough=WED)
        self.snap = SimpleNamespace(asof=THU, directory_day=THU, dbfile=db, issues=issues,
                                    items={}, baseline={"s": BASE}, issue_stamp=ids.stamp(db))
        self.trail = [dict(day=WED, rows={})]
        self.rows = {}
        self.add(B, 10, 11, 12)
        self.add(A, 10, 20, 21)

    def add(self, key, base, mid, last):
        sid = self.snap.issues[key].sid
        self.snap.items[key] = dict(id=key, symbol=key[2:], first=BASE, last=THU, close=last, prev=mid, count=5)
        ids.identify(self.snap.items, self.snap.issues, day=THU)
        self.trail[0]["rows"][key] = [sid, BASE, 3, base, mid, mid, mid, mid, 20, "marketparquet"]
        self.rows[key] = [sid, BASE, 4, mid, last, last, last, last, 50, "tencent_close"]

    def pending(self, book=None):
        return preview.pending(self.snap, self.before, self.days, self.rows, self.trail, book)

    def book(self, splits=(), cash=()):
        save_events(self.root, splits=splits, cash=cash, end=TUE)
        return Actions(self.root)

    def test_known_events_only_even_if_the_publication_already_had_a_later_file(self):
        book = self.book([("QAX-A", WED, "1:2"), ("QAX-B", THU, "1:1")],
                         [("QAX-A", THU, .5), ("QAX-B", WED, .1), ("QAX-A", TUE, .4),
                          ("QAX-B", "2027-01-04", .1), ("QAX", THU, .1)])
        before = deepcopy((self.rows, self.trail, self.snap.items))
        answer = self.pending(book)
        self.assertEqual(list(answer), [A, B])
        self.assertEqual(answer, {A: [self.rows[A][0], [[WED, "split"], [THU, "cash"]]],
                                  B: [self.rows[B][0], [[WED, "cash"]]]})
        self.assertEqual((self.rows, self.trail, self.snap.items), before)
        self.assertFalse(self.pending())
        self.assertFalse(self.pending(self.book()))
        self.before["asof"] = WED
        self.assertFalse(self.pending(book))

    def test_bad_anchors_and_identity_never_suppress_another_class(self):
        book = self.book(cash=[("QAX-A", THU, .3), ("QAX-B", THU, .3)])
        for field, value in (("identityIssue", "hold"), ("securityId", "former"), ("category", "index"),
                             ("priorCloseDays", [TUE]), ("missingTradeDays", [WED])):
            with self.subTest(field=field), patch.dict(self.snap.items[A], {field: value}):
                self.assertEqual(list(self.pending(book)), [B])
        for group, index, value in ((self.rows, 0, "former"), (self.rows, 3, 21), (self.rows, 8, 0),
                                    (self.trail[0]["rows"], 0, "former"), (self.rows, 8, .25),
                                    (self.rows, 2, 3), (self.rows, 7, float("nan"))):
            row = list(group[A])
            row[index] = value
            with self.subTest(index=index, value=value), patch.dict(group, {A: row}):
                self.assertEqual(list(self.pending(book)), [B])
        with patch.dict(self.snap.issues, {"s:QAX-A": self.snap.issues[A]}):
            self.assertEqual(list(self.pending(book)), [B])
        del self.rows[A]
        self.assertEqual(list(self.pending(book)), [B])

    def test_hold_adjustment_and_anomalous_amounts_do_not_create_pending_events(self):
        book = self.book([("QAX-A", WED, "1:2")], [("QAX-B", THU, .2)])
        book.adjusted.add(("QAX-A", WED))
        self.assertEqual(list(self.pending(book)), [B])
        book.adjusted.clear()
        book.flags["QAX.A"].append(dict(day=WED, reason="conflict", severity="hold"))
        self.assertEqual(list(self.pending(book)), [B])
        book.flags.clear()
        self.add(A, 20, 20, 21)  # Already on the new basis, despite the event file.
        self.assertEqual(list(self.pending(book)), [B])
        self.add(A, 10, 20, 21)
        for value in (0, -1, 11, 100, float("nan"), float("inf"), "missing"):
            with self.subTest(value=value), patch.dict(book.cash["QAX-B"], {THU: value}):
                self.assertEqual(list(self.pending(book)), [A])
        book.uncertain_cash.add("QAX-B")
        self.assertEqual(list(self.pending(book)), [A])
        book.splits["QAX-A"][WED] = 1.
        self.assertFalse(self.pending(book))

    def test_only_resolved_ledger_entries_are_used(self):
        folder = save_events(self.root, splits=[("QAX-A", WED, "1:2")],
                             cash=[("QAX-B", THU, .5)], end=TUE)
        (folder / "cash_exclusions.csv").write_text(
            f"symbol,day,reason,evidence\nQAX.B,{THU},wrong class,fixture\n", encoding="utf-8")
        (folder / "event_corrections.csv").write_text(
            f"symbol,day,action,evidence\nQAX.A,{WED},remove,fixture\n", encoding="utf-8")
        self.assertFalse(self.pending(Actions(self.root)))

    def test_notice_requires_the_original_approved_issue_and_survives_missing_moves_or_bars(self):
        self.add(SLBT, .2, 4, 4.1)
        sid = self.rows[SLBT][0]
        expected = {SLBT: [sid, [[WED, "split"]]]}
        self.assertEqual(self.pending(), expected)
        self.assertEqual(self.pending(self.book()), expected)
        self.assertEqual(self.pending(self.book([("SLBT", WED, "1:20")])), expected)
        self.assertFalse(self.pending(self.book([("SLBT", WED, "1:2")])))
        with patch.object(ids, "reviewed_continuity", return_value={}):
            self.assertFalse(self.pending())
        with patch.dict(self.snap.issues, {SLBT: replace(self.snap.issues[SLBT], cik=123)}):
            self.assertFalse(self.pending())
        self.add(SLBT, 4, 4, 4.1)
        self.assertFalse(self.pending())
        del self.rows[SLBT], self.trail[0]["rows"][SLBT]
        self.snap.items[SLBT].update(last=TUE, count=3, close=.2)
        self.assertEqual(self.pending(), expected)
        self.snap.trades = {SLBT: [(TUE, 4., 4.), (WED, 4., 4.)]}
        self.assertFalse(self.pending())
        self.snap.trades.clear()
        with patch.dict(self.snap.items[SLBT], {"securityId": "reused"}):
            self.assertFalse(self.pending())
        self.assertFalse(preview.pending(self.snap, {"asof": WED}, [WED, THU], self.rows, []))

    def test_single_session_snapshot_uses_effective_names_and_typed_issuer(self):
        home = self.root / "market"
        fixture(home)
        path = home / "updates/daily.sqlite3"
        for day in (BASE, MON, TUE, WED):
            ids.observe(path, day, *edition(day))
        self.assertEqual(edition(TUE)[0][SLBT]["name"], notice.after)
        prior = ids.directory(path, TUE, exact=True)[1][SLBT]
        self.assertEqual(prior.name, notice.before)
        now = utc("2026-12-31T06:00")
        with store.connect(path, write=True) as db:
            for day, close in ((TUE, .25), (WED, 5.1)):
                bar = store.DailyBar(SLBT, day, *([close] * 4), 123, "marketparquet")
                self.assertEqual(store.append(db, day, [bar], {SLBT}), 1)
            close_review.save(db, WED, dict(identity=ids.stamp(path), step=3, seq=2,
                                            checked=int(now.timestamp()), market="ready"))
        snapshot = Snapshot(path, data_dir=home)
        item = snapshot.items[SLBT]
        self.assertEqual(item["name"], notice.after)
        self.assertIs(type(item["issuerCik"]), int)
        self.assertEqual((item["securityId"], item["issuerCik"]), (prior.sid, notice.cik))
        times = close_review.timetable(session_close(WED), utc("2026-12-31T14:30"))
        before = dict(asof=TUE, version=1, identity="base", source="a" * 40, layout=2,
                      update=dict(deadlines=[[WED, times[0]]]))
        pending = SimpleNamespace(day=WED, through=TUE, quotes={})
        status = dict(day=WED, step=3, stages=[])
        _, payload, _ = close_preview.build(snapshot, status, pending, before, now, book=self.book())
        packet = json.loads(gzip.decompress(cloud_blocks.extract(payload, "bars")))
        self.assertEqual(packet["pendingAdjustments"], {SLBT: [prior.sid, [[WED, "split"]]]})
        self.assertEqual(packet["rows"][SLBT][3:8], [.25, 5.1, 5.1, 5.1, 5.1])
        for field in ("moves", "preciseMoves", "sourceMoves"):
            self.assertNotIn(SLBT, packet.get(field, {}))
