"""Historical observations survive a transfer or a stale auxiliary issuer link."""
from contextlib import closing, nullcontext
from dataclasses import replace
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import daily_sources as quotes
import daily_store as store
from listing_continuity import IPXX, LGCY
from listing_history import first_trade
import market_cap
import security_master as ids
from test_listing_continuity import BASE, MON, TUE, WED, record


DAY, NEXT = "2026-12-31", "2027-01-04"
OLD, NEW, STOCK = 1970622, 2128045, "s:IPXX"
TRANSFER = "s:LGCY"
ISSUER = "Inflection Point Mach X Bleichroeder Corp"
CLASS = ISSUER + " - Class A Ordinary Shares"
BEFORE = "Legacy Education Inc. Common Stock"
AFTER = "Legacy Education Inc. - Common Stock"


def edition(day):
    rows = {TRANSFER: record(TRANSFER, BEFORE if day < DAY else AFTER, "A" if day < DAY else "Q"),
            STOCK: record(STOCK, CLASS, "Q"),
            STOCK + "W": record(STOCK + "W", ISSUER + " - Warrant", "Q"),
            STOCK + "U": record(STOCK + "U", ISSUER + " - Units", "Q"),
            "s:USAR": record("s:USAR", "USA Rare Earth, Inc. - Common Stock", "Q")}
    refs = {("USAR", "Nasdaq"): OLD}
    if day >= TUE:
        refs.update({("IPXX", "Nasdaq"): OLD if day < DAY else NEW,
                     ("IPXXW", "Nasdaq"): NEW, ("IPXXU", "Nasdaq"): NEW})
    return rows, refs


class ListingTransfer(unittest.TestCase):
    def prepare(self, *, installed=True, legacy=True):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "updates/daily.sqlite3"
        with patch.object(ids, "first_trade", return_value="0001-01-01") if installed else nullcontext():
            for day in (BASE, MON, TUE, WED):
                self.old = ids.observe(self.path, day, *edition(day))
        if legacy:
            with patch.object(ids, "_review_continuity", return_value={}):
                held = ids.observe(self.path, DAY, *edition(DAY))
            self.assertEqual((held[STOCK].status, held[TRANSFER].status), (ids.CIK_CHANGE, ids.DIFFERENT))
        else:
            ids.observe(self.path, DAY, *edition(DAY))

    def connect(self):
        return closing(sqlite3.connect(ids.path_for(self.path)))

    def evidence(self):
        with self.connect() as db:
            return (db.execute("SELECT * FROM firms ORDER BY ticker").fetchall(),
                    db.execute("SELECT * FROM editions ORDER BY day").fetchall(),
                    db.execute("""SELECT day,ticker,sid,observed_name,observed_category,observed_exchange,observed_cik
                                  FROM observations ORDER BY day,ticker""").fetchall())

    def test_migration_preserves_raw_observations_distinct_issues_and_replay(self):
        self.prepare()
        raw = self.evidence()
        expected = {DAY: (STOCK, TRANSFER)}
        self.assertEqual(ids.review_continuity(self.path, WED), {})
        self.assertEqual(ids.review_continuity(self.path, DAY), expected)
        self.assertEqual(self.evidence(), raw)
        self.assertEqual(ids.directory(self.path, WED, exact=True)[1], self.old)
        current = ids.directory(self.path, DAY, exact=True)[1]
        self.assertEqual(len({x.sid for x in current.values()}), 5)
        for key, item in current.items():
            self.assertEqual((item.status, item.start, item.sid), ("", "0001-01-01", self.old[key].sid))
        self.assertEqual(current[STOCK].cik, NEW)
        self.assertEqual(current["s:USAR"].cik, OLD)
        self.assertEqual(current[TRANSFER].cik, 1836754)
        self.assertEqual(current[TRANSFER].exchange_code, "Q")
        self.assertIsNone(self.old[TRANSFER].cik)
        self.assertEqual(ids.effective_start(STOCK, current), "2026-08-03")
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT ticker,effective,evidence FROM decisions ORDER BY ticker").fetchall(),
                             [(STOCK, "2026-12-22", IPXX.evidence), (TRANSFER, DAY, LGCY.evidence)])
        stamp = ids.stamp(self.path)
        self.assertEqual(ids.reviewed_continuity(self.path, DAY), expected)
        self.assertEqual(ids.review_continuity(self.path, DAY), {})
        self.assertEqual(ids.observe(self.path, DAY, *edition(DAY)), current)
        self.assertEqual(ids.stamp(self.path), stamp)

    def test_read_only_legacy_seed_with_no_decisions_is_upgraded_only_by_the_writer(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "updates/daily.sqlite3"
        first = ids.observe(self.path, BASE, *edition(BASE))
        with self.connect() as db, db:
            db.execute("DROP TABLE decisions")
        original = ids.path_for(self.path).read_bytes()
        self.assertEqual(ids.directory(self.path), (BASE, first))
        self.assertEqual(ids.reviewed_continuity(self.path, DAY), {})
        self.assertEqual(ids.review_continuity(self.path, DAY), {})
        self.assertEqual(ids.path_for(self.path).read_bytes(), original)
        for day in (MON, TUE, WED, DAY):
            ids.observe(self.path, day, *edition(day))
        self.assertEqual(ids.reviewed_continuity(self.path, DAY), {DAY: (STOCK, TRANSFER)})

    def test_live_review_and_a_later_hold_cannot_reassign_the_symbol(self):
        self.prepare(installed=False, legacy=False)
        current = ids.directory(self.path)[1]
        self.assertEqual(current[STOCK].start, "2026-08-03")
        self.assertEqual(current[STOCK].cik, NEW)
        self.assertEqual(current[TRANSFER].market_transfer, LGCY)
        rows, refs = edition(NEXT)
        refs["IPXX", "Nasdaq"] = OLD
        refs["LGCY", "Nasdaq"] = 123
        latest = ids.observe(self.path, NEXT, rows, refs)
        for key in (STOCK, TRANSFER):
            self.assertEqual(latest[key].status, ids.CIK_CHANGE)
            self.assertEqual(latest[key].sid, current[key].sid)
        self.assertFalse(ids.reviewed_continuity(self.path, NEXT))
        self.assertEqual(ids.directory(self.path, DAY, exact=True)[1], current)

    def test_future_same_issue_keeps_original_venue_for_historical_quotes(self):
        self.prepare(legacy=False)
        next_book = ids.observe(self.path, NEXT, *edition(NEXT))
        current = next_book[TRANSFER]
        self.assertEqual((current.cik, current.exchange_code, current.market_transfer), (1836754, "Q", LGCY))
        self.assertEqual(ids.reviewed_continuity(self.path, NEXT), {DAY: (STOCK, TRANSFER)})
        self.assertTrue(ids.same_market(self.old[TRANSFER], current, WED))
        for day, venue, name in ((WED, "AM", BEFORE), (DAY, "OQ", AFTER), (NEXT, "OQ", AFTER)):
            self.assertEqual(ids.listing_at(current, day).name, name)
            for suffix in ("AM", "OQ", "N"):
                self.assertEqual(quotes.quote_matches(current, day, TRANSFER, "LGCY", suffix, name), suffix == venue)
        for changes in (dict(sid="other"), dict(exchange_code="A"), dict(cik=123), dict(status=ids.RETURNED),
                        dict(name=BEFORE), dict(category="unit"), dict(market_transfer=None)):
            self.assertFalse(ids.same_market(self.old[TRANSFER], replace(current, **changes), WED), changes)

    def test_issuer_reuse_needs_each_independent_contemporaneous_record(self):
        self.prepare()
        for key, day, field, value in (
                (STOCK, BASE, "observed_cik", OLD), (STOCK, WED, "observed_cik", None),
                (STOCK, TUE, "observed_name", CLASS.replace("Class A", "Class B")),
                (STOCK, DAY, "observed_cik", OLD), (STOCK, DAY, "status", ids.RETURNED),
                (STOCK + "W", BASE, "observed_category", "unit"), (STOCK + "U", WED, "observed_cik", OLD),
                ("s:USAR", TUE, "observed_cik", NEW), ("s:USAR", BASE, "observed_exchange", "N"),
                ("s:USAR", DAY, "status", ids.ABSENT)):
            with self.subTest(key=key, day=day, field=field), self.connect() as db:
                db.execute(f"UPDATE observations SET {field}=? WHERE day=? AND ticker=?", (value, day, key))
                self.assertEqual(ids._review_continuity(db, DAY), {DAY: (TRANSFER,)})
        for key in (STOCK, TRANSFER):
            with self.subTest(missing=key), self.connect() as db:
                db.execute("DELETE FROM observations WHERE day=? AND ticker=?", (MON, key))
                self.assertEqual(ids._review_continuity(db, DAY), {DAY: (TRANSFER if key == STOCK else STOCK,)})
        with self.connect() as db:
            db.execute("UPDATE editions SET source='other' WHERE day=?", (TUE,))
            self.assertFalse(ids._review_continuity(db, DAY))

    def test_transfer_requires_matching_stock_and_venue_for_every_edition(self):
        self.prepare()
        for day, field, value in ((DAY, "observed_name", AFTER + " Class B"), (TUE, "observed_cik", 1),
                                  (WED, "observed_category", "other"), (MON, "observed_exchange", "Q"),
                                  (DAY, "observed_exchange", "A"), (DAY, "observed_cik", 1),
                                  (DAY, "status", ids.CIK_CHANGE), (DAY, "sid", "other")):
            with self.subTest(day=day, field=field), self.connect() as db:
                db.execute(f"UPDATE observations SET {field}=? WHERE day=? AND ticker=?", (value, day, TRANSFER))
                self.assertEqual(ids._review_continuity(db, DAY), {DAY: (STOCK,)})

    def test_explicit_review_is_preserved_and_never_replayed_as_a_new_decision(self):
        self.prepare()
        ids.resolve(self.path, TRANSFER, expected_id=self.old[TRANSFER].sid, expected_name=AFTER, effective=DAY,
                    new_issue=False, evidence="https://example.org/independent")
        self.assertEqual(ids.review_continuity(self.path, DAY), {DAY: (STOCK,)})
        self.assertEqual(ids.reviewed_continuity(self.path, DAY), {DAY: (STOCK,)})
        with self.connect() as db:
            self.assertEqual(db.execute("SELECT evidence FROM decisions WHERE ticker=?", (TRANSFER,)).fetchone(),
                             ("https://example.org/independent",))

    def test_boundaries_only_allow_the_new_issuer_and_distinguish_units(self):
        for symbol, day in (("IPXX", "2026-08-03"), ("IPXXW", "2026-08-03"), ("IPXXU", "2026-07-07")):
            self.assertEqual(first_trade(symbol), day)
            self.assertFalse(store.valid_identity("s:" + symbol, "2025-03-13"))
            self.assertTrue(store.valid_identity("s:" + symbol, day))
            self.assertEqual(store.valid_identity("s:" + symbol, "2026-07-07"), symbol == "IPXXU")
        self.assertTrue(store.valid_identity("s:USAR", "2025-03-14"))

    def test_related_instruments_and_other_share_classes_are_never_aliases(self):
        self.prepare(legacy=False)
        current = ids.directory(self.path)[1]
        for key, label in ((STOCK, ISSUER), (TRANSFER, "Legacy Education Inc.")):
            item = current[key]
            self.assertTrue(quotes.quote_matches(item, DAY, key, key[2:], "OQ", label, english=label))
            for other in (" Class B", " Class A-1", " Series A", " Warrants", " Units", " Rights", " Preferred"):
                with self.subTest(key=key, other=other):
                    self.assertFalse(quotes.quote_matches(item, DAY, key, key[2:], "OQ", "简称", english=label + other))
                    self.assertFalse(market_cap._same_listing(item.name, label + other))
