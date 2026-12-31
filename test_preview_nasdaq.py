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
