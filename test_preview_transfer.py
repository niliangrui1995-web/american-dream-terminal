"""A confirmed exchange transfer preserves the issue and each day's quoting venue."""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
import sqlite3
import unittest
from unittest.mock import patch

import duckdb

import close_preview
import close_review
from corporate_actions import Actions
import daily_store as store
from market_sessions import DELAY, session_close
import preview_nasdaq
import preview_notes
import preview_recheck
import preview_trail
from screen_data import save_json
import screener
import security_master as ids
from test_preview_rebuild import packet
import test_preview_trail as trail


KEY, BASE, PRIOR, DAY = "s:LGCY", trail.BASE, trail.MIDDLE, trail.END
OLD = "Legacy Education Inc. Common Stock"
NEW = "Legacy Education Inc. - Common Stock"
CIK = 1836754


class TransferPreview(unittest.TestCase):
    def prepare(self, *, previous=True, today=True, chain=False, registered=False, manual=False):
        self.f = f = trail.PreviewTrailTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        old = dict(name=OLD, category="equity_candidate", exchange_code="A")
        # The historical exchange directory has the exact stock and venue.
        # The auxiliary SEC list need not have provided a CIK on those days.
        refs = {("LGCY", "NYSE American"): CIK, ("LGCY", "Nasdaq"): CIK} if registered else {}
        if manual:
            refs.update({("AAPL", "Nasdaq"): 320193, ("AAPL", "NYSE"): 320193})
        with patch.dict(trail.BOOK, {KEY: old}):
            for day in ("2026-12-24", "2026-12-28", BASE, PRIOR):
                self.prior = ids.observe(f.path, day, trail.BOOK, refs)
            self.sid = self.prior[KEY].sid
            f.add(BASE, (trail.A, trail.I, KEY), 9.)
            base_version = store.bar_versions(f.path)[0]
            f.stage(PRIOR, (trail.A, trail.I, KEY) if previous else (trail.A, trail.I), 10.)
        dates = (PRIOR, DAY) if chain else (DAY,)
        deadlines = [[d, int((session_close(d) + DELAY).timestamp())] for d in dates]
        self.before = dict(asof=BASE if chain else PRIOR, layout=2, source="a" * 40, identity="frozen",
                           version=base_version if chain else store.bar_versions(f.path)[0],
                           update=dict(deadlines=deadlines))
        latest = {KEY: dict(old, name=NEW, exchange_code="Q")}
        if manual:
            latest[trail.A] = dict(trail.BOOK[trail.A], exchange_code="N")
        with patch.dict(trail.BOOK, latest):
            ids.observe(f.path, DAY, trail.BOOK, refs)
            if manual:
                ids.resolve(f.path, trail.A, expected_id=self.prior[trail.A].sid, new_issue=False,
                            expected_name=latest[trail.A]["name"], effective=DAY,
                            evidence="https://example.org/manual-transfer")
            f.stage(DAY, (trail.A, trail.I, KEY) if today else (trail.A, trail.I), 10.2)
        f.reload()
        issue = f.snap.issues[KEY]
        self.assertEqual((issue.sid, issue.status, issue.exchange_code, issue.cik), (self.sid, "", "Q", CIK))
        self.book = Actions(f.screen)
        self.book.through = PRIOR
        self.status = dict(day=DAY, step=3, stages=[])
        self.now = session_close(DAY) + timedelta(hours=10)

    def build(self, quotes=None):
        pending = screener.ActionsPending(DAY, PRIOR, quotes or {})
        _, payload, _ = close_preview.build(self.f.snap, self.status, pending, self.before, self.now, book=self.book)
        return packet(payload)

    def test_continuous_bar_and_its_known_action_survive_the_transfer(self):
        self.prepare(registered=True)
        clean = self.build()
        self.assertEqual(clean["rows"][KEY][0], self.sid)
        self.assertEqual(clean["sourceMoves"][KEY], [self.sid, PRIOR, 10., DAY, 10.2])
        self.assertNotIn(KEY, clean.get("pendingAdjustments", {}))
        self.book.cash["LGCY"][DAY] = .1
        flagged = self.build()
        self.assertEqual(flagged["rows"], clean["rows"])
        self.assertEqual(flagged["pendingAdjustments"][KEY], [self.sid, [[DAY, "cash"]]])

    def test_separately_reviewed_transfer_preserves_the_same_issue(self):
        self.prepare(chain=True, manual=True)
        self.book.cash["AAPL"][DAY] = .1
        body, sid = self.build(), self.prior[trail.A].sid
        self.assertEqual(self.f.snap.issues[trail.A].exchange_code, "N")
        self.assertEqual(body["rows"][trail.A][0], sid)
        self.assertEqual(body["trail"][0]["rows"][trail.A][0], sid)
        self.assertEqual(body["sourceMoves"][trail.A], [sid, PRIOR, 10., DAY, 10.2])
        self.assertEqual(body["pendingAdjustments"][trail.A], [sid, [[DAY, "cash"]]])
        self.assertIn(KEY, body["rows"])

    def test_lost_decision_cannot_join_adjacent_closes_or_support_an_action(self):
        self.prepare(registered=True)
        self.book.cash["LGCY"][DAY] = .1
        quote = dict(name=OLD, lastsale="$10.20", netchange="0.2", pctchange="2%", volume="500")
        batch = preview_nasdaq.Batch({KEY: quote}, int(self.now.timestamp()), {}, None)
        self.enterContext(patch.object(preview_nasdaq, "read_batch", return_value=batch))
        clean = self.build()
        self.assertIn(KEY, clean["moves"])
        self.assertIn(KEY, clean["pendingAdjustments"])
        f = self.f
        with closing(sqlite3.connect(ids.path_for(f.path))) as db, db:
            self.assertEqual(db.execute("DELETE FROM decisions WHERE ticker=?", (KEY,)).rowcount, 1)
        # Simulate a new close review after the directory lost the decision.
        f.reload()
        review = close_review.read(f.db, DAY)
        close_review.save(f.db, DAY, dict(review, identity=f.snap.issue_stamp))
        body = self.build()
        for field in ("rows", "sourceMoves", "moves", "preciseMoves", "priceMoves",
                      "pendingAdjustments", "isolatedCloses"):
            self.assertNotIn(KEY, body.get(field, {}))
        self.assertEqual(body["rows"], {k: clean["rows"][k] for k in (trail.A, trail.I)})
        self.assertEqual(body["sourceMoves"][trail.A], clean["sourceMoves"][trail.A])

    def test_historical_venue_checked_at_the_anchor_and_each_intermediate_session(self):
        self.prepare(chain=True)
        f, directory = self.f, ids.directory
        for bad_day in (BASE, PRIOR):
            for venue in ("Q", "N", ""):
                def changed(path, day, *, exact):
                    dated, book = directory(path, day, exact=exact)
                    if day == bad_day:
                        book[KEY] = replace(book[KEY], exchange_code=venue)
                    return dated, book

                with self.subTest(day=bad_day, venue=venue), patch.object(ids, "directory", side_effect=changed):
                    # Rebuild directly so an invalid intermediate day must be
                    # rejected even if the supplied final row was preapproved.
                    rows, packets = preview_trail.reconstruct(f.snap, self.before, [BASE, PRIOR, DAY],
                                                              f.rows, root=f.screen)
                    self.assertEqual(set(rows), {trail.A, trail.I})
                    self.assertEqual(set(packets[0]["rows"]), set(rows))
                    body = self.build()
                    self.assertEqual(body["rows"], rows)
                    self.assertNotIn(KEY, body.get("isolatedCloses", {}))
                    self.assertEqual(set(body["sourceMoves"]), {trail.A})

    def test_matching_empty_or_unknown_markets_do_not_establish_continuity(self):
        self.prepare()
        for venue in ("", "?"):
            changed = replace(self.prior[trail.A], exchange_code=venue)
            with (self.subTest(venue=venue), patch.dict(self.f.snap.issues, {trail.A: changed}),
                  patch.object(ids, "directory", return_value=(PRIOR, {**self.prior, trail.A: changed}))):
                body = self.build()
                self.assertEqual(set(body["rows"]), {KEY, trail.I})
                self.assertEqual(set(body["sourceMoves"]), {KEY})

    def test_transfer_cannot_fall_back_to_the_original_market_on_bad_current_data(self):
        self.prepare()
        issues = self.f.snap.issues
        current = issues[KEY]
        # Even if the display and the corrupted directory both say A, the
        # confirmed transfer requires Q. A stale label alone is also a conflict.
        for venue in ("A", "Q"):
            with (self.subTest(venue=venue), patch.dict(issues, {KEY: replace(current, exchange_code=venue)}),
                  patch.dict(self.f.snap.items[KEY], exchange="NYSE American")):
                body = self.build()
                self.assertEqual(set(body["rows"]), {trail.A, trail.I})
                self.assertEqual(set(body["sourceMoves"]), {trail.A})
                self.assertNotIn(KEY, body.get("isolatedCloses", {}))

    def test_multiday_preview_compares_the_last_two_closes_across_the_transfer(self):
        self.prepare(chain=True)
        self.assertIsNone(self.prior[KEY].cik)
        quote = dict(name=OLD, lastsale="$10.20", netchange="0.2", pctchange="2%", volume="500")
        batch = preview_nasdaq.Batch({KEY: quote}, int(self.now.timestamp()), {}, None)
        self.enterContext(patch.object(preview_nasdaq, "read_batch", return_value=batch))
        body = self.build()
        self.assertEqual(body["trail"][0]["rows"][KEY][3:8], [9., 9., 11., 8., 10.])
        self.assertEqual(body["moves"][KEY], [self.sid, 10., 10., 10.2, .2, 2., 1])
        self.assertNotIn(KEY, body.get("pendingAdjustments", {}))
        self.assertNotIn(KEY, body["sourceMoves"])
        # A provider using the older frozen close must not override the
        # immediate predecessor. Keep the local prices and unaffected peers.
        quote.update(netchange="1.2", pctchange="13.333%")
        disputed = self.build()
        self.assertEqual(disputed["rows"], body["rows"])
        self.assertEqual(disputed["sourceMoves"], body["sourceMoves"])
        for group in ("moves", "priceMoves", "preciseMoves"):
            self.assertNotIn(KEY, disputed.get(group, {}))

    def test_missing_latest_trade_keeps_only_a_supported_earlier_cash_event(self):
        self.prepare(chain=True, today=False)
        self.status.update(missingSymbols=[KEY], gapReasons={"pending": [KEY]})
        clean = self.build()
        self.assertNotIn(KEY, clean.get("pendingAdjustments", {}))
        self.book.cash["LGCY"].update({PRIOR: .1, DAY: .2})
        flagged = self.build()
        self.assertEqual(flagged["pendingAdjustments"][KEY], [self.sid, [[PRIOR, "cash"]]])
        self.assertEqual(flagged["sessionNotes"][KEY], [self.sid, "missing"])
        self.assertEqual(flagged["rows"], clean["rows"])
        self.assertNotIn(KEY, flagged["trail"][0]["rows"])
        for group in ("rows", "sourceMoves", "isolatedCloses", "moves"):
            self.assertNotIn(KEY, flagged.get(group, {}))

    def test_no_previous_bar_supplies_only_todays_independent_close(self):
        self.prepare(previous=False, chain=True)
        body = self.build()
        self.assertEqual(body["isolatedCloses"][KEY], [self.sid, DAY, 10.2, "tencent_close"])
        for field in ("rows", "moves", "sourceMoves", "priceMoves", "pendingAdjustments", "sessionNotes"):
            self.assertNotIn(KEY, body.get(field, {}))
        with patch.dict(self.f.snap.items[KEY], exchange="NYSE American"):
            self.assertNotIn(KEY, self.build().get("isolatedCloses", {}))

    def test_joint_prints_after_transfer_require_the_same_class_and_number(self):
        self.prepare(chain=True, today=False)
        self.status.update(missingSymbols=[KEY], gapReasons={"positive": [KEY]})
        quotes = {"LGCY": dict(asof=DAY, price=10.2, volume=500, securityId=self.sid,
                              time=DAY + " 16:00:01", source="tencent_us")}
        save_json(self.f.screen / "closing_quotes" / (DAY + ".json"), quotes)
        stamp = int(self.now.timestamp())
        with self.f.db as db:
            db.execute("INSERT INTO checked VALUES(?,?,?,?,0)",
                       (DAY, KEY, "history_close", json.dumps([self.sid, stamp, [10.2, 500]])))
        quote = dict(name=OLD, lastsale="$10.20", volume="500")
        batch = preview_nasdaq.Batch({KEY: quote}, stamp, {}, None)
        self.enterContext(patch.object(preview_nasdaq, "read_batch", return_value=batch))
        body = self.build(quotes)
        self.assertEqual(body["isolatedCloses"][KEY], [self.sid, DAY, 10.2, "paired_close"])
        self.assertEqual(body["coverage"]["missingSymbols"], [KEY])
        for field in ("rows", "sourceMoves", "moves", "sessionNotes", "pendingAdjustments"):
            self.assertNotIn(KEY, body.get(field, {}))
        for changes in (dict(name=OLD + " Class B"), dict(lastsale="$10.21")):
            with self.subTest(changes=changes), patch.dict(quote, changes):
                stale = self.build(quotes)
                self.assertNotIn(KEY, stale.get("isolatedCloses", {}))
                self.assertEqual(stale["sessionNotes"][KEY], [self.sid, "missing"])
                self.assertEqual(stale["rows"], body["rows"])

    def test_missing_session_can_show_status_across_all_dated_editions(self):
        self.prepare(today=False)
        self.status.update(missingSymbols=[KEY], gapReasons={"pending": [KEY]})
        self.assertEqual(self.build()["sessionNotes"][KEY], [self.sid, "missing"])
        coverage = dict(haltedSymbols=[KEY])
        days = [BASE, PRIOR, DAY]
        self.assertEqual(preview_notes.collect(self.f.snap, days, {}, coverage), {KEY: [self.sid, "halted"]})
        directory = ids.directory
        for changes in (dict(sid="other"), dict(status=ids.DIFFERENT), dict(exchange_code="N"),
                        dict(category="preferred"), dict(name=OLD + " Class B"), dict(cik=CIK + 1)):
            def changed(path, day, *, exact, fields=changes):
                dated, book = directory(path, day, exact=exact)
                if day == BASE:
                    book[KEY] = replace(book[KEY], **fields)
                return dated, book

            with self.subTest(change=changes), patch.object(ids, "directory", side_effect=changed):
                self.assertFalse(preview_notes.collect(self.f.snap, days, {}, coverage))

    def test_previous_price_probe_requires_the_original_dated_issue(self):
        self.prepare()
        f = self.f
        folder = f.path.parent / "incoming"
        folder.mkdir(exist_ok=True)
        with duckdb.connect() as db:
            for day, symbol in ((PRIOR, "OTHER"), (DAY, "LGCY")):
                db.execute("""COPY (SELECT ? AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                          10.2::DOUBLE AS open, 10.2::DOUBLE AS high, 10.2::DOUBLE AS low,
                          10.2::DOUBLE AS close, 500::BIGINT AS volume) TO ? (FORMAT PARQUET)""",
                           [symbol, day, str(folder / (day + ".parquet"))])
        stamp = int(self.now.timestamp())
        quote = dict(name=OLD, lastsale="$10.20", netchange="0.205", pctchange="2.051%", volume="500")
        batch = preview_nasdaq.Batch({KEY: quote}, stamp, {}, None)
        self.enterContext(patch.object(preview_nasdaq, "read_batch", return_value=batch))
        review = close_review.read(f.db, DAY)

        def targets():
            return preview_recheck._targets(f.db, f.snap, PRIOR, DAY, review, folder, stamp)

        self.assertEqual(targets(), {KEY: (self.sid, Decimal("9.995"))})
        old = self.prior[KEY]
        for changes in (dict(sid="other"), dict(exchange_code="N"), dict(exchange_code="Q"),
                        dict(cik=CIK + 1), dict(status=ids.ABSENT), dict(name=OLD + " Class B")):
            with self.subTest(change=changes), patch.object(
                    ids, "directory", return_value=(PRIOR, {KEY: replace(old, **changes)})):
                self.assertFalse(targets())
