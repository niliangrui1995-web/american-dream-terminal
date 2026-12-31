"""Offline checks of independently corroborated moves on a pending close."""
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import gzip
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_preview
import close_review
import cloud_blocks
import daily_store as store
import market_cap
from market_sessions import session_close
from market_snapshot import Snapshot
import preview_nasdaq
import screen_data
import security_master as ids
from test_listing_continuity import AWP, BASE, MON, SLBT, TUE, WED, edition, record
from test_market_cap import feed, quote
from test_updates import fixture, utc


DAY, PRIOR = WED, TUE
KEY, OTHER = "s:EX.A", "s:EXB"
NAME = "Example Inc. Class A Common Stock"
STAMP = "2026-12-31T03:00:00+00:00"


def tick(symbol="EX/A", name=NAME, **changes):
    row = dict(quote(symbol, name, "$10.25", "2500"), netchange="0.25", pctchange="2.50%")
    return dict(row, **changes)


class PreviewNasdaq(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        db = root / "updates/daily.sqlite3"
        self.path = db.parent / "market_caps/source.json"
        self.home = root / "screening"
        now = datetime.fromisoformat("2026-12-31T06:00:00+00:00")
        self.enterContext(patch.object(market_cap, "_now", return_value=now))
        for day in (BASE, MON, PRIOR, DAY):
            directory, refs = edition(day)
            directory[KEY] = record(KEY, NAME, "N")
            directory[OTHER] = record(OTHER, "Example B Inc. Common Stock", "Q")
            book = ids.observe(db, day, directory, refs)
        self.snap = SimpleNamespace(dbfile=db, files={"s": (root / "test.parquet", None)},
                                    asof=DAY, directory_day=DAY, issues=book, items={},
                                    version=12, volume_revision=5, issue_stamp=ids.stamp(db))
        self.review = dict(step=3, identity=self.snap.issue_stamp)
        self.rows = {}
        for key, prior, close, volume in ((KEY, 10, 10.25, 2500), (OTHER, 10, 10.25, 2500),
                                          (SLBT, .16, 3.36, 6506), (AWP, 10.43, 10.26, 242841)):
            self.rows[key] = [book[key].sid, BASE, 3, prior, close, close, close, close, volume, "tencent_close"]
            self.snap.items[key] = dict(id=key, symbol=key[2:], first=BASE, last=DAY, close=close, prev=prior)
        ids.identify(self.snap.items, book, day=DAY)

    def publish(self, *rows, asof=None, pending=False, **changes):
        raw = feed(*rows, asof=asof)
        saved = dict(day=DAY, captured=STAMP, verified=not pending, transport="worker",
                     payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest())
        if pending:
            saved.update(identityRevision=str(self.snap.issue_stamp), volumeRevision=5)
        path = self.path.with_name("pending-volume.json") if pending else self.path
        screen_data.save_json(path, dict(saved, **changes))

    def moves(self, **options):
        return preview_nasdaq.moves(self.snap, DAY, PRIOR, self.rows, self.review, **options)

    def test_verified_source_survives_later_bars_without_a_derived_cap_publication(self):
        self.publish(tick(volume="2501"), tick("EXB", self.snap.issues[OTHER].name, netchange="0.24"))
        prior = self.path.read_bytes()
        expected = {KEY: [self.rows[KEY][0], 10, 10, 10.25, .25, 2.5, 1]}
        self.assertEqual(self.moves(), expected)
        self.assertEqual(self.rows[KEY][8], 2500)
        self.assertEqual(self.path.read_bytes(), prior)
        self.publish(tick(), asof=DAY, identityRevision=str(self.snap.issue_stamp), volumeRevision=3)
        self.assertEqual(self.moves(), expected)
        self.rows[KEY][8] -= 2
        self.assertFalse(self.moves())

    def test_missing_pending_corrupt_wrong_session_or_mismatched_batch_never_grants_a_move(self):
        self.assertEqual(self.moves(), {})
        self.publish(tick(), pending=True)
        self.assertEqual(self.moves(), {})
        for edit in (dict(verified=False), dict(verified=1), dict(sha256="0" * 64), dict(day=PRIOR),
                     dict(asof=PRIOR), dict(identityRevision="old"), dict(volumeRevision=6), dict(transport="other"),
                     dict(captured=DAY + "T21:29:59+00:00"), dict(captured="2026-12-31T03:00:00"),
                     dict(captured="2026-12-31T07:00:00+00:00")):
            with self.subTest(edit=edit):
                self.publish(tick(), **edit)
                self.assertEqual(self.moves(), {})
        for raw in (b"{", b"[]", b"null", b'{"status":{"rCode":200},"data":{"rows":[null]}}',
                    feed(tick()).replace(b'"netchange":', b'"netchange":"2.25","netchange":')):
            self.publish(tick(), payload=raw.decode(), sha256=hashlib.sha256(raw).hexdigest())
            self.assertEqual(self.moves(), {})
        self.path.write_bytes(b"\xff")
        self.assertEqual(self.moves(), {})

    def test_bad_evidence_is_local_and_never_replaces_initial_quotes(self):
        sibling = tick("EXB", self.snap.issues[OTHER].name)
        for edit in (dict(name="Example Inc. Common Stock"), dict(name=NAME.replace("A ", "B ")),
                     dict(name="Unrelated Inc. Class A Common Stock"), dict(lastsale="$10.25001"),
                     dict(volume="2499"), dict(volume="2502"), dict(volume="2500.1"),
                     dict(netchange="0.2501"), dict(netchange="NaN"), dict(netchange=None),
                     dict(pctchange="2.501%"), dict(pctchange="2.50"), dict(pctchange="Infinity%")):
            with self.subTest(edit=edit):
                self.publish(tick(**edit), sibling)
                self.assertEqual(set(self.moves()), {OTHER})
        self.publish(tick(), tick("EX.A"), sibling)
        self.assertEqual(set(self.moves()), {OTHER})
        self.publish(tick(), sibling)
        self.rows[KEY][0] = "another-issuer"
        self.assertEqual(set(self.moves()), {OTHER})

    def test_exact_half_of_last_percentage_digit_and_flat_closes(self):
        self.rows[KEY][3] = 200
        self.rows[KEY][7] = 201.001
        self.publish(tick(lastsale="$201.001", netchange="1.001", pctchange="0.50%"))
        self.assertEqual(self.moves()[KEY][2:], [200, 201.001, 1.001, .5, 1])
        self.rows[KEY][7] = 201.0011
        self.publish(tick(lastsale="$201.0011", netchange="1.0011", pctchange="0.50%"))
        self.assertFalse(self.moves())
        self.rows[KEY][7] = 200
        self.publish(tick(lastsale="$200.00", netchange="0.00", pctchange="0.00%"))
        self.assertEqual(self.moves()[KEY][4:], [0, 0, 1])

    def test_pending_or_retained_contradictions_can_only_veto(self):
        self.publish(tick())
        self.publish(tick(volume="3600"), pending=True, captured="2026-12-31T03:00:01+00:00")
        self.assertFalse(self.moves())
        self.publish(tick(netchange="0.30"), pending=True)
        self.assertFalse(self.moves())
        self.publish(tick(volume="3600"), pending=True, captured="2026-12-31T02:59:59+00:00")
        self.assertIn(KEY, self.moves())
        captured = datetime.fromisoformat(STAMP).timestamp()
        entries = {KEY: dict(securityId=self.rows[KEY][0], captured=captured, c=[10.25, 10.27])}
        screen_data.save_json(close_review.late_path(self.home, DAY), dict(
            day=DAY, entries=entries, digest=close_review.evidence_digest([DAY, entries])))
        self.assertFalse(self.moves())

    def test_market_precision_requires_two_traded_days_and_exact_independent_amounts(self):
        self.snap.volume_revision = 0
        with store.connect(self.snap.dbfile, write=True) as db:
            self.assertEqual(store.append(db, PRIOR, [
                store.DailyBar(KEY, PRIOR, 10, 10, 10, 10, 850, "tencent_close")], {KEY}), 1)
        folder = self.snap.dbfile.parent / "incoming"
        folder.mkdir()
        self.review.update(market="ready")
        sibling = tick("EXB", self.snap.issues[OTHER].name)
        precise = tick(lastsale="$10.245", netchange="0.25", pctchange="2.501%")
        self.publish(precise, sibling)
        self.assertEqual(set(self.moves()), {OTHER})
        original = json.dumps(self.rows)

        def save(day, close, qty):
            with duckdb.connect() as con:
                con.execute("""COPY (SELECT 'EX.A' AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                             ? AS open, ? AS high, ? AS low, ? AS close, ? AS volume) TO ? (FORMAT PARQUET)""",
                            [day, *([close] * 4), qty, str(folder / (day + ".parquet"))])

        def extra():
            values = {}
            self.assertEqual(set(self.moves(precise=values)), {OTHER})
            return values

        save(PRIOR, 9.995, 850)
        self.assertFalse(extra())
        save(DAY, 10.245, 2499)
        expected = {KEY: [self.rows[KEY][0], 10, 9.995, 10.245, .25, 2.501, 1]}
        self.assertEqual(extra(), expected)
        with patch.dict(self.review, step=2):
            self.assertFalse(extra())
        with patch.dict(self.review, market="waiting"):
            self.assertFalse(extra())
        with patch.object(ids, "directory", return_value=(PRIOR, {KEY: replace(self.snap.issues[KEY], sid="old")})):
            self.assertFalse(extra())
        with patch.dict(self.rows, {KEY: [*self.rows[KEY][:-1], "marketparquet"]}):
            self.assertFalse(extra())
        for change in (dict(netchange=".25"), dict(netchange="0.251"), dict(volume="2501"),
                       dict(name="Another issuer"), dict(pctchange="2.500%")):
            self.publish(dict(precise, **change), sibling)
            self.assertFalse(extra())
        self.publish(precise, sibling)
        save(PRIOR, 9.995, 810)
        self.assertFalse(extra())
        save(PRIOR, 9.995, 850)
        save(DAY, 10.245, 0)
        self.assertFalse(extra())
        save(DAY, 10.245, 2500)
        self.assertEqual(extra(), expected)
        # Within half a cent of the local price but rounds to the wrong cent.
        save(DAY, 10.255, 2500)
        self.publish(dict(precise, lastsale="$10.255", netchange="0.26", pctchange="2.601%"), sibling)
        self.assertFalse(extra())
        self.publish(precise, sibling)
        save(DAY, 10.245, 2500)
        with store.connect(self.snap.dbfile, write=True) as db:
            close_review.save(db, PRIOR, dict(conflicts={KEY: "旧收盘待核"}))
        self.assertFalse(extra())
        with store.connect(self.snap.dbfile, write=True) as db:
            close_review.save(db, PRIOR, {})
        self.assertEqual(extra(), expected)
        self.publish(dict(precise, netchange="0.249"), pending=True, volumeRevision=0)
        self.assertFalse(extra())
        self.assertEqual(original, json.dumps(self.rows))

    def precision_packet(self, prior_volume=850):
        path = self.snap.dbfile
        fixture(path.parent.parent)
        now = utc("2026-12-31T06:00")
        self.checked = int(now.timestamp()) - 86400
        self.db = self.enterContext(store.connect(path, write=True))
        first = [store.DailyBar(k, PRIOR, *([r[3]] * 4), 850, "tencent_close") for k, r in self.rows.items()]
        latest = [store.DailyBar(k, DAY, *r[4:]) for k, r in self.rows.items()]
        self.assertEqual(store.append(self.db, PRIOR, first, set(self.rows)), 4)
        self.assertEqual(store.append(self.db, DAY, latest, set(self.rows)), 4)
        close_review.save(self.db, PRIOR, dict(step=4, seq=4, market="ready", checked=self.checked))
        close_review.save(self.db, DAY, dict(self.review, seq=8, market="ready", checked=int(now.timestamp())))
        self.snap = Snapshot(path, data_dir=path.parent.parent)
        prices = dict(lastsale="$10.245", netchange="0.25", pctchange="2.501%")
        self.publish(tick(**prices), tick("EXB", self.snap.issues[OTHER].name, **prices),
                     tick("AWP", self.snap.issues[AWP].name, lastsale="$10.26", volume="242842",
                          netchange="-0.17", pctchange="-1.63%"), volumeRevision=0)
        folder = path.parent / "incoming"
        folder.mkdir()
        with duckdb.connect() as con:
            for day, price, qty, other in ((PRIOR, 9.995, prior_volume, 850), (DAY, 10.245, 2500, 2500)):
                con.execute("""COPY (SELECT symbol, ?::DATE AS date, 'Stock' AS asset_type,
                             ? AS open, ? AS high, ? AS low, ? AS close, volume
                             FROM (VALUES ('EX.A', ?), ('EXB', ?)) t(symbol,volume)) TO ? (FORMAT PARQUET)""",
                            [day, *([price] * 4), qty, other, str(folder / (day + ".parquet"))])
        times = close_review.timetable(session_close(DAY), utc("2026-12-31T14:30"))
        self.before = dict(asof=PRIOR, version=4, identity="base", layout=2, source="a" * 40,
                           update=dict(deadlines=[[DAY, times[0]]], volumeRevision=0))
        pending = SimpleNamespace(day=DAY, through=PRIOR, quotes={})
        status = dict(day=DAY, step=3, stages=[])

        def exact():
            _, blob, _ = close_preview.build(self.snap, status, pending, self.before, now)
            packet = json.loads(gzip.decompress(cloud_blocks.extract(blob, "bars")))
            self.assertEqual(set(packet["rows"]), set(self.rows))
            self.assertEqual(set(packet["moves"]), {AWP})
            return set(packet.get("preciseMoves", {}))

        return exact

    def test_previous_late_evidence_applies_only_to_that_issue_until_acknowledged(self):
        exact = self.precision_packet()
        path = close_review.late_path(self.home, PRIOR)
        sid = self.rows[KEY][0]
        entry = dict(securityId=sid, captured=self.checked - 60, c=[10, 14])
        for evidence, expected in ((dict(entry, securityId="other"), {KEY, OTHER}),
                                   (None, {OTHER}), (entry, {OTHER})):
            entries = {KEY: evidence}
            screen_data.save_json(path, dict(day=PRIOR, entries=entries,
                                            digest=close_review.evidence_digest([PRIOR, entries])))
            with self.subTest(evidence=evidence):
                self.assertEqual(exact(), expected)
        receipt = dict(securityId=sid, captured=self.checked, quote=close_review.evidence_digest([9.995, 850]),
                       proof=close_review.evidence_digest([PRIOR, KEY, entry]))
        prior = close_review.read(self.db, PRIOR)
        close_review.save(self.db, PRIOR, dict(prior, screenReceipts={KEY: receipt},
                                              conflicts={KEY: "旧证券争议"}, conflictIds={KEY: "other"}))
        self.assertEqual(exact(), {KEY, OTHER})
        path.write_bytes(b"invalid")
        self.assertEqual(exact(), set())

    def test_precision_cannot_borrow_a_later_amendment_to_a_frozen_anchor(self):
        exact = self.precision_packet(999)
        self.assertEqual(exact(), {OTHER})
        seq = self.db.execute("SELECT seq FROM bars WHERE ticker=? AND day=?", (KEY, PRIOR)).fetchone()[0]
        with self.db:
            self.db.execute("INSERT INTO volume_proofs VALUES(1,?,?,?,?,10,850,999,999,?,?)",
                            (seq, KEY, PRIOR, self.rows[KEY][0], self.checked,
                             json.dumps(dict(ohlc=[9.995] * 4, time=PRIOR+" 16:04:01"))))
        self.snap = self.snap.refreshed()
        self.assertEqual(exact(), {OTHER})
        self.before["update"]["volumeRevision"] = 1
        self.assertEqual(exact(), {KEY, OTHER})
        self.before["volumeRevision"] = self.before["update"].pop("volumeRevision")
        self.assertEqual(exact(), {KEY, OTHER})
        for bad in (True, -1, 2):
            self.before["volumeRevision"] = bad
            self.assertEqual(exact(), set())

    def test_fund_move_requires_the_reviewed_rename_and_exact_security(self):
        issue = self.snap.issues[AWP]
        row = tick("AWP", issue.name, lastsale="$10.26", volume="242842", netchange="-0.17", pctchange="-1.63%")
        self.publish(row)
        self.assertEqual(self.moves(), {AWP: [issue.sid, 10.43, 10.43, 10.26, -.17, -1.63, 1]})
        with patch.object(ids, "reviewed_continuity", return_value={}):
            self.assertFalse(self.moves())
        for change in (dict(cik=None), dict(exchange_code="Q"), dict(name=issue.name + " II")):
            with patch.dict(self.snap.issues, {AWP: replace(issue, **change)}):
                self.assertFalse(self.moves())
        self.publish(dict(row, name=issue.name.replace("Fund", "Funds")))
        self.assertFalse(self.moves())

    def test_malformed_individual_late_receipt_is_not_a_batch_failure(self):
        self.publish(tick(), tick("EXB", self.snap.issues[OTHER].name))
        self.assertEqual(set(self.moves()), {KEY, OTHER})
        for receipt in (None, 1, {"securityId": self.rows[KEY][0], "captured": "bad"}):
            with patch.dict(self.review, screenReceipts={KEY: receipt}):
                self.assertEqual(set(self.moves()), {OTHER})
        malformed = {KEY: dict(securityId=self.rows[KEY][0], captured=[])}
        screen_data.save_json(close_review.late_path(self.home, DAY), dict(
            day=DAY, entries=malformed, digest=close_review.evidence_digest([DAY, malformed])))
        self.assertEqual(set(self.moves()), {OTHER})

    def test_split_is_never_inferred_or_replaced_by_a_one_times_return(self):
        row = tick("SLBT", self.snap.issues[SLBT].name, lastsale="$3.36", volume="6506",
                   netchange="0.162", pctchange="5.066%")
        self.publish(row)
        self.assertFalse(self.moves())
        split = Mock(return_value=20)
        self.assertEqual(self.moves(split=split), {SLBT: [self.rows[SLBT][0], .16, 3.198, 3.36, .162, 5.066, 20]})
        split.assert_called_once_with(self.snap, DAY, PRIOR, SLBT, self.rows[SLBT], self.review, Decimal("3.198"))
        self.publish(dict(row, netchange="3.20", pctchange="2000.00%"))
        self.assertFalse(self.moves())

    def test_preview_keeps_source_rows_when_split_evidence_or_the_whole_batch_is_missing(self):
        path = self.snap.dbfile
        fixture(path.parent.parent)
        first = [store.DailyBar(k, PRIOR, *([r[3]] * 4), 552234, "tencent_close") for k, r in self.rows.items()]
        latest = [store.DailyBar(k, DAY, *r[4:]) for k, r in self.rows.items()]
        now = utc("2026-12-31T06:00")
        with store.connect(path, write=True) as db:
            self.assertEqual(store.append(db, PRIOR, first, set(self.rows)), 4)
            self.assertEqual(store.append(db, DAY, latest, set(self.rows)), 4)
            close_review.save(db, DAY, dict(self.review, seq=8, checked=int(now.timestamp()), market="ready"))
        snap = Snapshot(path, data_dir=path.parent.parent)
        self.publish(tick(), tick("SLBT", snap.issues[SLBT].name, lastsale="$3.36", volume="6506",
                                  netchange="0.162", pctchange="5.066%"))
        times = close_review.timetable(session_close(DAY), utc("2026-12-31T14:30"))
        before = dict(asof=PRIOR, version=4, identity="base", layout=2, source="a" * 40,
                      update=dict(deadlines=[[DAY, times[0]]]))
        pending = SimpleNamespace(day=DAY, through=PRIOR, quotes={})

        def packet():
            status = dict(day=DAY, step=3, stages=[])
            _, blob, _ = close_preview.build(snap, status, pending, before, now)
            return json.loads(gzip.decompress(cloud_blocks.extract(blob, "bars")))

        original = packet()
        self.assertEqual(set(original["moves"]), {KEY})
        folder = path.parent / "incoming"
        folder.mkdir()
        with duckdb.connect() as con:
            for day, price, volume in ((PRIOR, .1599, 552234), (DAY, 3.36, 6506)):
                con.execute("""COPY (SELECT 'SLBT' AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                             ? AS open, ? AS high, ? AS low, ? AS close, ? AS volume) TO ? (FORMAT PARQUET)""",
                            [day, *([price] * 4), volume, str(folder / (day + ".parquet"))])
        confirmed = packet()
        self.assertEqual(confirmed["moves"][SLBT][1:], [.16, 3.198, 3.36, .162, 5.066, 20])
        self.assertEqual(confirmed["rows"], original["rows"])
        (folder / (PRIOR + ".parquet")).write_bytes(b"broken")
        self.assertEqual(packet(), original)
        self.path.write_bytes(b"{")
        original.pop("moves")
        self.assertEqual(packet(), original)
