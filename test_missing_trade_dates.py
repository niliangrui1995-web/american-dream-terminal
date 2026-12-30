"""Positive dated prints are not source bars, nor evidence of a previous sale."""
from collections import OrderedDict
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import close_review
import daily_store as store
from market_snapshot import Snapshot
from price_basis import QuoteBasis
from read_daily import bars
import security_master as ids
from test_screen_data import save_events
from test_updates import fixture


BASE, MON, TUE, WED, THU = ("2026-12-" + d for d in ("24", "28", "29", "30", "31"))
KEY = "s:TCBS"


class MissingTradeDates(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fixture(self.root)
        self.path = self.root / "updates/daily.sqlite3"
        self.home = self.root / "screening"
        self.folder = self.home / "closing_quotes"
        self.folder.mkdir(parents=True)
        self.db = self.enterContext(store.connect(self.path, write=True))
        self.listings = {
            KEY: dict(name="Texas Community Bancshares, Inc. - Common Stock",
                      category="equity_candidate", exchange_code="Q"),
            "s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
            "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}
        for day in (MON, TUE, WED):
            self.book = ids.observe(self.path, day, self.listings)
        self.sid = self.book[KEY].sid
        self.append(MON, 18.21)
        self.append(TUE, 12, "s:AAPL")
        self.append(WED, 18.25)

    def append(self, day, c, key=KEY):
        row = store.DailyBar(key, day, c, c, c, c, 1207, "tencent")
        self.assertEqual(store.append(self.db, day, [row], {key}), 1)

    def archive(self, day=TUE, **overrides):
        row = dict(time=day+" 16:00:01", asof=day, price=18.21, volume=878, source="tencent_us",
                   securityId=self.sid)
        row.update(overrides)
        path = self.folder / (day + ".json")
        path.write_text(json.dumps({KEY[2:]: row}), encoding="utf8")
        return path

    def dates(self, *, book=None, through=WED, version=None):
        return close_review.missing_trade_dates(
            self.path, self.home, book or self.book, BASE, through, {}, version=version)

    def test_second_pass_over_a_year_does_not_reload_every_archive(self):
        files = [self.folder / str(i) / (TUE + ".json") for i in range(257)]
        payload = json.dumps({"TCBS": dict(time=TUE+" 16:00:00", asof=TUE, price=18.21,
                              volume=878, source="tencent_us", securityId=self.sid)}).encode()
        digest = hashlib.sha256(payload).hexdigest()
        with patch.object(close_review, "_print_cache", OrderedDict()), patch.object(
                Path, "read_bytes", return_value=payload) as read:
            for _ in range(2):
                for archive in files:
                    self.assertEqual(close_review._missing_prints(archive, digest, "[]"), ((KEY, self.sid),))
            self.assertEqual(read.call_count, len(files))
            self.assertEqual(close_review._missing_prints(files[0], digest, '["TCBS"]'), ())
            self.assertEqual(read.call_count, len(files) + 1)

    def test_same_sequence_rechecks_quote_and_protects_historical_snapshot(self):
        old = Snapshot(self.path, data_dir=self.root)
        self.assertEqual(old.missing_trade_dates, {})
        path = self.archive()
        observed = old.refreshed()
        self.assertEqual(observed.version, old.version)
        self.assertEqual(observed.missing_trade_dates, {KEY: [TUE]})
        self.assertTrue(observed.prior_revision)
        self.assertIs(observed.refreshed(), observed)
        self.assertNotIn("missingTradeDays", old.items[KEY])
        self.assertNotIn("priorCloseDays", observed.items[KEY])
        self.assertEqual(observed.items[KEY]["missingTradeDays"], [TUE])
        self.assertEqual(json.loads(observed.catalog[0])["priorRevision"], observed.prior_revision)
        before = path.stat()
        self.archive(securityId="0"*len(self.sid))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(before.st_size, path.stat().st_size)
        corrected = observed.refreshed()
        self.assertEqual(corrected.missing_trade_dates, {})
        self.assertEqual(corrected.prior_revision, "")
        self.assertNotIn("missingTradeDays", corrected.items[KEY])
        self.assertEqual(observed.items[KEY]["missingTradeDays"], [TUE])

    def test_restored_coverage_at_same_sequence_reloads_traded_closes(self):
        self.archive()
        save_events(self.home, end=THU)
        old = Snapshot(self.path, data_dir=self.root)
        basis = QuoteBasis(self.home)
        self.assertIsNone(basis.quotes(old)["quotes"][KEY][2])
        # Emulate restoring another database with the same maximum sequence.
        with self.db:
            self.db.execute("""UPDATE bars SET ticker=?,open=18.22,high=18.22,low=18.22,close=18.22
                               WHERE day=? AND ticker='s:AAPL'""", (KEY, TUE))
        fresh = old.refreshed()
        self.assertEqual(fresh.version, old.version)
        self.assertEqual(fresh.missing_trade_dates, {})
        self.assertEqual(fresh.items[KEY]["count"], 3)
        self.assertEqual(len(json.loads(fresh.bars(KEY)[0])["rows"]), 3)
        self.assertEqual(basis.quotes(fresh)["quotes"][KEY][2], 18.22)
        self.assertEqual(old.items[KEY]["count"], 2)

    def test_only_the_verified_issue_and_actual_historical_session(self):
        self.archive()
        self.assertEqual(self.dates(), {KEY: [TUE]})
        for change in (dict(ticker="s:X"), dict(start=WED), dict(exchange_code="N"), dict(sid="other")):
            with self.subTest(change=change):
                self.assertEqual(self.dates(book={KEY: replace(self.book[KEY], **change)}), {})
        self.assertEqual(self.dates(through=TUE), {})
        self.archive(BASE)
        self.archive(WED)
        self.archive(THU)
        self.archive("2026-12-25")
        self.assertEqual(self.dates(), {KEY: [TUE]})
        for fields in (dict(volume=0), dict(volume=True), dict(price=0), dict(source="unknown"),
                       dict(asof=MON), dict(securityId=None), dict(time=TUE+" 15:59:59"),
                       dict(time=MON+" 16:00:01")):
            with self.subTest(fields=fields):
                self.archive(**fields)
                self.assertEqual(self.dates(), {})
        self.archive()
        with closing(sqlite3.connect(ids.path_for(self.path))) as company, company:
            company.execute("UPDATE observations SET status='held' WHERE day=? AND ticker=?", (TUE, KEY))
        self.assertEqual(self.dates(), {})

    def test_no_bar_cannot_become_a_source_or_a_comparative_price(self):
        save_events(self.home, end=THU)
        self.archive()
        basis = QuoteBasis(self.home)
        snap = Snapshot(self.path, data_dir=self.root)
        self.assertEqual(snap.items[KEY]["count"], 2)
        self.assertEqual([r[0] for r in json.loads(snap.bars(KEY)[0])["rows"]], [MON, WED])
        pair = basis.quotes(snap)["quotes"][KEY]
        self.assertEqual(pair[:4], [WED, 18.25, None, None])
        self.assertNotIn("CTA", pair[-1])
        self.assertEqual(basis.ledger(snap, KEY)["pair"], pair)
        self.assertEqual(basis.ledger(snap, KEY)["missingTradeDays"], [TUE])
        ids.observe(self.path, THU, self.listings)
        self.append(THU, 18.30)
        later = snap.refreshed()
        self.assertEqual(basis.quotes(later)["quotes"][KEY][:4], [THU, 18.30, 18.25, 18.25])
        self.assertEqual(later.items[KEY]["missingTradeDays"], [TUE])
        self.append(TUE, 18.21)
        filled = later.refreshed()
        self.assertEqual(filled.missing_trade_dates, {})
        self.assertNotIn("missingTradeDays", filled.items[KEY])
        self.assertEqual(self.dates(version=snap.version), {KEY: [TUE]})
        self.assertEqual(basis.quotes(snap)["quotes"][KEY], pair)
        self.assertEqual(filled.items[KEY]["count"], 4)

    def test_cta_supersedes_the_generic_warning_without_double_counting(self):
        self.archive()
        first = Snapshot(self.path, data_dir=self.root)
        self.assertEqual(first.missing_trade_dates, {KEY: [TUE]})
        # Synthetic receipt exercises the distinction without inferring the
        # tape type or a previous-sale date from Tencent's closing quote.
        proof = dict(securityId=self.sid, previous=MON)
        close_review.save(self.db, TUE, dict(cta=dict(day=TUE, previous={KEY: proof})))
        second = first.refreshed()
        self.assertEqual(second.prior_dates, {KEY: [TUE]})
        self.assertNotEqual(first.prior_revision, second.prior_revision)
        self.assertNotIn("missingTradeDays", second.items[KEY])
        self.assertEqual(second.missing_trade_dates, {})
        self.assertEqual(second.items[KEY]["priorCloseDays"], [TUE])
        close_review.save(self.db, TUE, {})
        self.assertEqual(second.refreshed().prior_revision, first.prior_revision)

    def test_adjusted_export_blocks_the_stale_dividend_reference(self):
        self.archive()
        save_events(self.home, cash=[(KEY[2:], WED, .5)], end=THU)

        def read(mode):
            columns, rows = bars(KEY[2:], data_dir=self.root, dbfile=self.path, basis=mode)
            return [dict(zip(columns, r, strict=True)) for r in rows]

        self.assertEqual(len(read("source")), 2)
        for mode in ("backward", "forward"):
            adjusted = read(mode)
            self.assertEqual([r["close"] for r in adjusted], [18.25])
            self.assertIn("缺失", adjusted[0]["review_notes"])
            self.assertNotIn("CTA", adjusted[0]["review_notes"])
        self.append(TUE, 18.21)
        resolved = read("forward")
        self.assertEqual(len(resolved), 3)
        self.assertAlmostEqual(resolved[1]["close"], 17.71)
        self.assertEqual(resolved[-1]["review_notes"], "")

    def test_backfill_during_export_cannot_clear_an_earlier_frames_gap(self):
        self.archive()
        save_events(self.home, cash=[(KEY[2:], WED, .5)], end=THU)
        read = close_review.missing_trade_dates

        def race(*args, **kwargs):
            self.append(TUE, 18.21)
            return read(*args, **kwargs)

        with patch.object(close_review, "missing_trade_dates", side_effect=race):
            _, rows = bars(KEY[2:], dbfile=self.path, data_dir=self.root, basis="forward")
        self.assertEqual(len(rows), 1)
        _, latest = bars(KEY[2:], dbfile=self.path, data_dir=self.root, basis="forward")
        self.assertEqual(len(latest), 3)
