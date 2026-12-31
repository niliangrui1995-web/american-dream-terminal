"""Rebuild intermediate preview candles using synthetic daily databases only."""
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import duckdb

import close_review
import daily_store as store
from market_sessions import session_close
from market_snapshot import Snapshot
import preview_trail
from screen_data import save_json
import security_master as ids
from test_updates import fixture
import test_when_issued_history as wi


BASE, MIDDLE, END = "2026-12-29", "2026-12-30", "2026-12-31"
A, B, I = "s:AAPL", "s:ABR$D", "i:SPX"
BOOK = {A: dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
        B: dict(name="Example D", category="preferred", exchange_code="N")}


def latest(snap, day):
    result = {}
    with store.connect(snap.dbfile) as db:
        for key, *bar in db.execute("SELECT ticker,open,high,low,close,volume,source FROM bars WHERE day=?", (day,)):
            item = snap.items[key]
            result[key] = [item.get("securityId"), item["first"], item["count"] - 1, item["prev"], *bar]
    return result


class PreviewTrailTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.base = fixture(self.root)["s"][0]
        self.screen = self.root / "screening"
        self.path = self.root / "updates" / "daily.sqlite3"
        self.db = self.enterContext(store.connect(self.path, write=True))

    def add(self, day, keys, close, source="tencent_close"):
        bars = [store.DailyBar(key, day, close-1, close+1, close-2, close,
                               None if key == I else 500, "cboe" if key == I else source) for key in keys]
        self.assertEqual(store.append(self.db, day, bars, set(keys)), len(keys))

    def stage(self, day, keys, close):
        book = ids.observe(self.path, day, BOOK)
        self.add(day, keys, close)
        seq = self.db.execute("SELECT max(seq) FROM bars WHERE day=? AND ticker LIKE 's:%'", (day,)).fetchone()[0]
        review = dict(step=3, seq=seq or 0, identity=ids.stamp(self.path), checked=int(session_close(day).timestamp()) + 9*3600)
        close_review.save(self.db, day, review)
        return book

    def setup_chain(self, middle=(A, B, I)):
        self.stage(BASE, (A, B, I), 12)
        self.before = dict(asof=BASE, version=store.bar_versions(self.path)[0])
        self.book = self.stage(MIDDLE, middle, 13)
        self.stage(END, (A, B, I), 14)
        self.days = [BASE, MIDDLE, END]
        self.archive = self.screen / "closing_quotes" / (MIDDLE+".json")
        self.quote = dict(asof=MIDDLE, price=13, volume=500, time=MIDDLE+" 16:01:02",
                          source="tencent_us", securityId=self.book[B].sid)
        self.reload()

    def reload(self):
        self.snap = Snapshot(self.path, data_dir=self.root)
        self.rows = latest(self.snap, END)

    def build(self):
        return preview_trail.reconstruct(self.snap, self.before, self.days, self.rows, root=self.screen)

    def check(self, *wanted):
        original = deepcopy(self.rows)
        rows, trail = self.build()
        self.assertEqual(rows, {k: self.rows[k] for k in wanted})
        self.assertEqual(self.rows, original)
        self.assertEqual([p["day"] for p in trail], self.days[1:-1])
        for packet in trail:
            self.assertEqual(set(packet["rows"]), set(wanted))
        return trail

    def test_rebuilds_every_session_and_keeps_each_anchor(self):
        self.setup_chain()
        packets = self.check(A, B, I)
        self.assertEqual(packets[0]["rows"][A], [self.book[A].sid, "2026-12-24", 2, 12,
                                                  12, 14, 11, 13, 500, "tencent_close"])
        self.assertEqual(packets[0]["rows"][I], [None, "2026-12-24", 2, 12, 12, 14, 11, 13, None, "cboe"])
        self.days = ["2026-12-28", BASE, MIDDLE, END]
        self.before = dict(asof=self.days[0], version=0)
        # Earlier dates cannot borrow a later directory or a nonadjacent price.
        with self.assertRaises(ValueError):
            self.build()

    def test_parquet_anchor_positive_trade_and_multiple_days(self):
        # A positive close alone may be a zero-volume placeholder.
        with duckdb.connect() as db:
            db.execute("CREATE TABLE base AS SELECT * REPLACE(if(symbol='AAPL',0,volume) AS volume) "
                       "FROM read_parquet(?)", [str(self.base)])
            db.execute("COPY base TO ? (FORMAT PARQUET)", [str(self.base)])
        self.days = ["2026-12-24", "2026-12-28", BASE, MIDDLE, END]
        self.before = dict(asof=self.days[0], version=0)
        ids.observe(self.path, self.days[0], BOOK)
        for i, day in enumerate(self.days[1:], 11):
            self.stage(day, (A, B, I), i)
        self.reload()
        packets = self.check(B, I)
        for i, packet in enumerate(packets):
            self.assertEqual(packet["rows"][B][2:4], [1+i, 10+i])
            self.assertEqual(packet["rows"][I][2:4], [1+i, 10+i])

    def test_late_append_after_latest_needs_independent_confirmation(self):
        self.setup_chain((A, I))
        self.check(A, I)
        self.add(MIDDLE, (B,), 13, "market_history")
        self.reload()
        self.check(A, I)
        for fault in (dict(volume=501), dict(price=13.001), dict(securityId="retired"),
                      dict(asof=END), dict(time=MIDDLE+" 15:59:59")):
            save_json(self.archive, {"ABR$D": dict(self.quote, **fault)})
            with self.subTest(fault=fault):
                self.check(A, I)
        save_json(self.archive, {"ABR$D": self.quote})
        self.check(A, B, I)
        self.add("2026-12-28", (B,), 11)
        self.reload()
        self.check(A, I)

    def test_late_tencent_own_quote_alone_is_not_independent(self):
        self.setup_chain((A, I))
        self.add(MIDDLE, (B,), 13, "tencent")
        self.reload()
        save_json(self.archive, {"ABR$D": self.quote})
        self.check(A, I)
        folder = self.path.parent / "incoming"
        folder.mkdir()
        with duckdb.connect() as db:
            for high in (14.01, 14):
                db.execute("""COPY (SELECT 'ABR.D' AS symbol, DATE '2026-12-30' AS date,
                    'Stock' AS asset_type, 12 AS open, ? AS high, 11 AS low, 13 AS close, 500 AS volume)
                    TO ? (FORMAT PARQUET)""", [high, str(folder / (MIDDLE+".parquet"))])
                allowed = (A, B, I) if high == 14 else (A, I)
                self.check(*allowed)
        save_json(self.archive, {"ABR$D": dict(self.quote, volume=501)})
        self.check(A, I)

    def test_new_objection_or_broken_identity_withdraws_only_one_stock(self):
        self.setup_chain()
        review = close_review.read(self.db, MIDDLE)
        sid = self.book[B].sid
        for changes in (dict(conflicts={B: "成交量"}), dict(empty=[B]),
                        dict(zeroPending={B: dict(securityId=sid)}),
                        dict(cta=dict(day=MIDDLE, previous={B: dict(securityId=sid, previous=BASE)}))):
            close_review.save(self.db, MIDDLE, dict(review, **changes))
            with self.subTest(changes=changes):
                self.check(A, I)
        close_review.save(self.db, MIDDLE, review)
        for field, replacement in ((0, "old"), (1, BASE), (2, 77), (3, 12.99)):
            old = self.rows[B][field]
            self.rows[B][field] = replacement
            self.check(A, I)
            self.rows[B][field] = old
        lookup = ids.directory
        for day in (BASE, MIDDLE):
            def dated(path, d, *, changed_day=day, **kwargs):
                found, book = lookup(path, d, **kwargs)
                if d == changed_day:
                    book[B] = replace(book[B], sid=book[A].sid)
                return found, book
            with patch.object(ids, "directory", side_effect=dated):
                self.check(A, I)

    def test_archive_and_later_independent_dispute_are_vetoes_until_rechecked(self):
        self.setup_chain()
        save_json(self.archive, {"ABR$D": dict(self.quote, price=21)})
        self.check(A, I)
        save_json(self.archive, {"ABR$D": self.quote})
        entry = dict(securityId=self.book[B].sid, captured=1798700401, c=[13, 22])
        path = close_review.late_path(self.screen, MIDDLE)
        entries = {B: entry}
        save_json(path, dict(day=MIDDLE, entries=entries, digest=close_review.evidence_digest([MIDDLE, entries])))
        self.check(A, I)
        proof = close_review.evidence_digest([MIDDLE, B, entry])
        review = close_review.read(self.db, MIDDLE)
        receipt = dict(proof=proof, securityId=self.book[B].sid, captured=1798700405,
                       quote=close_review.evidence_digest([13, 500]))
        close_review.save(self.db, MIDDLE, dict(review, screenReceipts={B: receipt}))
        self.check(A, B, I)
        close_review.save(self.db, MIDDLE, {})
        with self.assertRaises(ValueError):
            self.build()

    def test_early_future_or_unbound_watermark_fails_closed(self):
        self.setup_chain()
        review = close_review.read(self.db, MIDDLE)
        start = int(session_close(MIDDLE).timestamp()) + 1800
        end = close_review.read(self.db, END)["checked"]
        for changes in (dict(checked=start-1), dict(checked=end+1), dict(checked=None), dict(step=0),
                        dict(seq=self.before["version"]), dict(seq=self.snap.version+1)):
            close_review.save(self.db, MIDDLE, dict(review, **changes))
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.build()
        for checked in (start, end):
            close_review.save(self.db, MIDDLE, dict(review, checked=checked))
            self.check(A, B, I)

    def test_bad_ticker_never_invalidates_healthy_rows(self):
        self.setup_chain()
        for value in (None, 2.55, "bad", True, [], {}):
            save_json(self.archive, {"ABR$D": dict(self.quote, volume=value)})
            self.check(A, I)
        save_json(self.archive, {})
        for value in ("bad", 0, 23.5):
            with self.db:
                self.db.execute("UPDATE bars SET volume=? WHERE day=? AND ticker=?", (value, MIDDLE, B))
            self.check(A, I)
        with self.db:
            self.db.execute("UPDATE bars SET volume=500,source='cboe' WHERE day=? AND ticker=?", (MIDDLE, B))
            self.db.execute("UPDATE bars SET source='cta_nyse' WHERE day=? AND ticker=?", (MIDDLE, I))
        self.check(A)

    def test_corrected_range_and_volume_reuse_the_frozen_projection(self):
        self.setup_chain()
        save_json(self.archive, {"ABR$D": self.quote})
        seq = self.db.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (MIDDLE, B)).fetchone()[0]
        fixed = [12, 16, 10, 13, 720]
        proof = dict(time=MIDDLE+" 16:02:02", exchange="N", source="marketparquet",
                     range=dict(version=1, seq=seq, ticker=B, day=MIDDLE, market="N",
                                securityId=self.book[B].sid, original=[12,14,11,13,500], late=fixed, reference=fixed))
        with self.db:
            self.db.execute("INSERT INTO volume_proofs VALUES(1,?,?,?,?,13,500,720,720,?,?)",
                            (seq, B, MIDDLE, self.book[B].sid, close_review.read(self.db, MIDDLE)["checked"],
                             json.dumps(proof)))
        old = self.check(A, B, I)[0]["rows"][B]
        self.assertEqual(old[4:9], [12, 14, 11, 13, 500])
        self.snap = self.snap.refreshed()
        confirmed = self.check(A, B, I)[0]["rows"][B]
        self.assertEqual(confirmed[4:9], fixed)
        self.assertEqual(json.loads(self.archive.read_bytes()), {"ABR$D": self.quote})
        # A second amendment is independent of the broken receipt below.
        a = dict(self.quote, securityId=self.book[A].sid)
        save_json(self.archive, {"AAPL": a, "ABR$D": self.quote})
        a_seq = self.db.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (MIDDLE, A)).fetchone()[0]
        with self.db:
            self.db.execute("INSERT INTO volume_proofs VALUES(2,?,?,?,?,13,500,710,710,?,?)",
                            (a_seq, A, MIDDLE, self.book[A].sid, close_review.read(self.db, MIDDLE)["checked"],
                             json.dumps({"ohlc": [12, 14, 11, 13], "time": MIDDLE+" 16:04:01"})))
        self.snap = self.snap.refreshed()
        # A malformed archived time must fail only the corrected key, even
        # if the older volume-only receipt otherwise projects successfully.
        with self.db:
            self.db.execute("UPDATE volume_proofs SET proof=? WHERE revision=1",
                            (json.dumps({"ohlc": fixed[:4]}),))
        self.assertEqual(self.check(A, I)[0]["rows"][A][8], 710)

    def test_when_issued_requires_prior_and_middle_session_proof(self):
        f = wi.WhenIssuedHistory()
        self.addCleanup(f.doCleanups)
        f.setUp()
        proofs = {k: dict(securityId=f.first[k].sid, symbol=wi.cta_review.WI[k][2],
                           line=12*n, nyseSHA256=str(n)*64) for n, k in enumerate(wi.EXPECTED, 1)}
        anchor = dict(day=BASE, sha256="a"*64, whenIssued=proofs, previous={})
        close_review.save(f.db, BASE, dict(step=4, cta=anchor))
        self.before = dict(asof=BASE, version=f.old.version)
        f.check(3, 2)
        f.job.review_day(f.db, MIDDLE, 3, close_review.read(f.db, MIDDLE),
                         int(f.plan(3).now.timestamp()), False, None, f.client)
        listed = {key: dict(name=x.name, category=x.category, exchange_code=x.exchange_code)
                  for key, x in f.first.items()}
        ids.observe(f.job.path, END, listed)
        final = [store.DailyBar(k, END, 13, 14, 10, 11, 33, "cta_nyse") for k in wi.EXPECTED]
        self.assertEqual(store.append(f.db, END, final, set(wi.EXPECTED)), 2)
        close_review.save(f.db, END, dict(step=3, checked=int(session_close(END).timestamp())+9*3600))
        self.snap = f.old.refreshed()
        self.days, self.screen, self.rows = [BASE, MIDDLE, END], f.home, latest(self.snap, END)
        self.check(*wi.EXPECTED)
        for day in (BASE, MIDDLE):
            original = close_review.read(f.db, day)
            changed = deepcopy(original)
            del changed["cta"]["whenIssued"][wi.KBR]
            close_review.save(f.db, day, changed)
            self.check(wi.TZIC)
            close_review.save(f.db, day, original)
