"""Historical directory fixtures, independent of mutable feeds and on-disk market data."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import duckdb

from corporate_actions import Actions
import daily_store as store
from market_snapshot import Snapshot
from price_basis import checked_rows
from read_daily import source_bars
from screen_data import stocks
import security_master as ids
from test_screen_data import save_events
from test_updates import fixture
from universe import security_class


BASE, MON, TUE, WED = "2026-12-24", "2026-12-28", "2026-12-29", "2026-12-30"
AWP, BEP, SLBT = "s:AWP", "s:BEP", "s:SLBT"
FUND = "abrdn Global Premier Properties Fund Common Shares of Beneficial Interest"
RENAMED = "Aberdeen World Property Fund Common Shares of Beneficial Interest"
CLASS_A = "Brookfield Renewable Partners Inc. Class A Subordinate Voting Shares"
SHARES = "SL Science Holding Limited - Ordinary Shares"
RECLASSIFIED = "SL Science Holding Limited - Class A Ordinary Shares"


def record(key, name, exchange):
    return dict(name=name, exchange_code=exchange, category=security_class(key[2:], name, "N"))


def edition(day):
    rows = {AWP: record(AWP, FUND if day < MON else RENAMED, "N"),
            BEP: record(BEP, CLASS_A, "N"),
            SLBT: record(SLBT, SHARES if day < TUE else RECLASSIFIED, "Q")}
    refs = {("AWP", "NYSE"): 1390195, ("SLBT", "Nasdaq"): 2070534,
            ("BEP", "NYSE"): 1533232 if day < TUE else 2154631}
    return rows, refs


class ListingContinuity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "updates/daily.sqlite3"
        self.path = ids.path_for(self.db)
        self.original = ids.observe(self.db, BASE, *edition(BASE))

    def legacy(self):
        # Reproduce the original writer: the exchange observations are already
        # stored, and same-day updates skip downloading a replacement directory.
        with patch.object(ids, "_review_continuity", return_value={}):
            for day in (MON, TUE):
                ids.observe(self.db, day, *edition(day))
        self.assertEqual({k: r.status for k, r in ids.directory(self.db)[1].items()},
                         {AWP: ids.DIFFERENT, BEP: ids.CIK_CHANGE, SLBT: ids.DIFFERENT})

    def query(self, sql, args=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(sql, args).fetchall()

    def raw(self):
        return [self.query("SELECT day,ticker,sid,observed_name,observed_exchange,observed_category,"
                           "observed_cik FROM observations ORDER BY day,ticker"),
                self.query("SELECT * FROM firms ORDER BY ticker"),
                self.query("SELECT * FROM editions ORDER BY day")]

    def test_already_quarantined_rows_keep_evidence_id_and_original_price_window(self):
        self.legacy()
        untouched = self.raw()
        self.assertEqual(ids.review_continuity(self.db, TUE), {MON: (AWP,), TUE: (AWP, BEP, SLBT)})
        self.assertEqual(untouched, self.raw())
        self.assertEqual(ids.directory(self.db, BASE, exact=True)[1], self.original)
        monday = ids.directory(self.db, MON, exact=True)[1]
        self.assertEqual((monday[AWP].name, monday[BEP].cik), (RENAMED, 1533232))
        tuesday = ids.directory(self.db, TUE, exact=True)[1]
        self.assertEqual((tuesday[BEP].name, tuesday[BEP].cik), (CLASS_A, 2154631))
        self.assertEqual(tuesday[SLBT].name, SHARES)
        for key, issue in tuesday.items():
            self.assertEqual((issue.sid, issue.start, issue.status),
                             (self.original[key].sid, self.original[key].start, ""))
        decisions = self.query("SELECT day,ticker,previous_id,new_id,effective,evidence FROM decisions")
        self.assertEqual(len(decisions), 4)
        for day, ticker, before, after, effective, source in decisions:
            self.assertEqual(before, after)
            self.assertEqual(effective, {AWP: MON, BEP: BASE, SLBT: WED}[ticker])
            self.assertTrue(source.startswith("https://"))
        stamp = ids.stamp(self.db)
        self.assertEqual(ids.review_continuity(self.db, TUE), {})
        self.assertEqual(ids.observe(self.db, TUE, *edition(TUE)), tuesday)
        self.assertEqual(ids.stamp(self.db), stamp)

    def test_live_directory_and_existing_directory_have_same_identity(self):
        for day in (MON, TUE, WED):
            book = ids.observe(self.db, day, *edition(day))
            self.assertEqual(book, ids.directory(self.db, day, exact=True)[1])
            self.assertEqual(book[AWP].name, RENAMED)
            self.assertEqual(book[SLBT].name, RECLASSIFIED if day == WED else SHARES)
            self.assertEqual(book[BEP].cik, 1533232 if day == MON else 2154631)
            for key, issue in book.items():
                self.assertFalse(issue.status)
                self.assertEqual(issue.sid, self.original[key].sid)
        self.assertEqual(ids.directory(self.db, TUE, exact=True)[1][SLBT].name, SHARES)
        later = ids.observe(self.db, "2026-12-31", edition(WED)[0])
        self.assertEqual(later[BEP].cik, 2154631)
        self.assertFalse(later[SLBT].status)

    def test_approved_conversion_uses_old_units_through_tuesday_and_only_one_split_on_wednesday(self):
        root = self.db.parent.parent
        fixture(root)
        self.legacy()
        report = "symbol,category,name,exchange_code\n" + "".join(
            f"{k[2:]},{issue.category},{issue.name},{issue.exchange_code}\n"
            for k, issue in self.original.items())
        (root / "reports/stocks.csv").write_text(report, encoding="utf-8")
        with duckdb.connect() as db:
            db.execute("""COPY (SELECT unnest(?) AS symbol, DATE '2026-12-24' date_et,
                          1.0::DOUBLE AS open, 1.1::DOUBLE AS high, .9::DOUBLE AS low,
                          1.0::DOUBLE AS close, 4000::DOUBLE AS volume, 'fixture' AS source,
                          'equity_candidate' AS asset_type, 'unknown' AS adjustment,
                          false AS zero_volume) TO ? (FORMAT PARQUET)""",
                       [[k[2:] for k in self.original], str(root / "美股日线.parquet")])

        def append(day, tickers):
            bars = []
            for key in tickers:
                price = 20. if key == SLBT and day == WED else 1.
                bars.append(store.DailyBar(key, day, price, price, price, price, 4000, "fixture"))
            with store.connect(self.db, write=True) as db:
                return store.append(db, day, bars, set(tickers), book=ids.directory(self.db, day, exact=True)[1])

        self.assertEqual(append(MON, self.original), 2)
        self.assertEqual(append(TUE, self.original), 0)
        stale = Snapshot(data_dir=root)
        self.assertTrue(stale.items[BEP]["identityIssue"])
        released = ids.review_continuity(self.db, TUE)
        for day, keys in released.items():
            self.assertEqual(append(day, keys), len(keys))
        latest = stale.refreshed()
        self.assertEqual(latest.items[BEP]["issuerCik"], 2154631)
        self.assertEqual(set(stocks(latest, root)), {"BEP", "SLBT"})
        for key in self.original:
            item = latest.items[key]
            self.assertEqual((item["first"], item["last"], item["count"], item["securityId"]),
                             (BASE, TUE, 3, self.original[key].sid))
        save_events(root, splits=[("SLBT", WED, "1:20")], end=WED)
        actions = Actions(root)

        def basis():
            _, rows = source_bars("SLBT", data_dir=root)
            return checked_rows(actions, "SLBT", [[str(x[1]), *x[2:7]] for x in rows], BASE)

        self.assertFalse(basis().events)
        ids.observe(self.db, WED, edition(WED)[0])
        self.assertEqual(append(WED, (SLBT,)), 1)
        self.assertEqual(basis().events, [[3, 20., .05, "split", WED, 20.]])
        self.assertFalse(basis().issues)
        after = latest.refreshed()
        self.assertEqual(after.items[SLBT]["name"], RECLASSIFIED)
        self.assertEqual(after.items[BEP]["issuerCik"], 2154631)

    def test_manual_review_has_priority_and_a_failed_transaction_leaves_no_partial_fixes(self):
        self.legacy()
        ids.resolve(self.db, AWP, expected_id=self.original[AWP].sid, expected_name=RENAMED,
                    new_issue=False, effective=MON, evidence="https://manual.invalid/fund")
        self.query("""CREATE TRIGGER interrupted BEFORE INSERT ON decisions WHEN NEW.ticker='s:SLBT'
                    BEGIN SELECT RAISE(ABORT, 'interrupt'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            ids.review_continuity(self.db, TUE)
        self.assertEqual(self.query("SELECT evidence FROM decisions"), [("https://manual.invalid/fund",)])
        self.assertEqual(ids.directory(self.db, TUE)[1][BEP].status, ids.CIK_CHANGE)
        self.query("DROP TRIGGER interrupted")
        self.assertEqual(ids.review_continuity(self.db, TUE), {TUE: (BEP, SLBT)})
        self.assertEqual(ids.directory(self.db, MON)[1][AWP].status, ids.DIFFERENT)

    def test_disagreement_on_a_single_date_keeps_entire_ticker_on_hold(self):
        self.legacy()
        self.query("UPDATE observations SET observed_cik=1 WHERE ticker=? AND day=?", (AWP, TUE))
        self.query("UPDATE observations SET observed_name=? WHERE ticker=? AND day=?",
                   ("Brookfield Renewable Partners L.P. Limited Partnership Units", BEP, BASE))
        self.query("UPDATE observations SET observed_name=replace(observed_name,'Class A','Class B') "
                   "WHERE ticker=? AND day=?", (SLBT, TUE))
        old = self.path.read_bytes()
        self.assertEqual(ids.review_continuity(self.db, TUE), {})
        self.assertEqual(old, self.path.read_bytes())

    def test_fails_closed_on_wrong_class_market_issuer_absence_or_prior_identifier(self):
        self.legacy()
        self.assertEqual(ids.review_continuity(self.db, MON), {})
        for column, value in (("observed_category", "preferred"), ("observed_exchange", "P"),
                              ("observed_cik", None), ("status", ids.RETURNED), ("sid", "unrelated")):
            with self.subTest(column=column):
                with closing(sqlite3.connect(self.path)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(f"UPDATE observations SET {column}=? WHERE day=?", (value, TUE))
                    self.assertEqual(ids._review_continuity(db, TUE), {})
                    self.assertFalse(db.execute("SELECT * FROM decisions").fetchall())
                    db.rollback()

    def test_does_not_authorize_an_unrelated_later_transition_or_a_different_issue(self):
        for day in (MON, TUE, WED):
            ids.observe(self.db, day, *edition(day))
        rows, refs = edition(WED)
        rows[SLBT] = record(SLBT, RECLASSIFIED.replace("Class A", "Class B"), "Q")
        rows[AWP] = record(AWP, FUND, "N")
        refs["BEP", "NYSE"] = 1533232
        book = ids.observe(self.db, "2026-12-31", rows, refs)
        self.assertEqual({k: r.status for k, r in book.items()},
                         {AWP: ids.DIFFERENT, BEP: ids.CIK_CHANGE, SLBT: ids.DIFFERENT})
        self.assertEqual(ids.directory(self.db)[1], book)
        self.assertEqual(ids.review_continuity(self.db, "2026-12-31"), {})
        with self.assertRaisesRegex(ValueError, "发行人或股类冲突"):
            ids.resolve(self.db, BEP, expected_id=self.original[BEP].sid, expected_name=CLASS_A,
                        new_issue=False, effective="2026-12-31", evidence="https://manual.invalid/conflict")

    def test_later_unrelated_transition_never_matches_by_ticker_and_cik(self):
        ids.observe(self.db, MON, *edition(BASE))
        ids.observe(self.db, TUE, *edition(BASE))
        changed = ids.observe(self.db, "2026-12-31", *edition(WED))
        self.assertTrue(all(x.status for x in changed.values()))
        self.assertEqual(self.query("SELECT * FROM decisions"), [])

    def test_same_day_issuer_counterevidence_cannot_clear_a_hold(self):
        self.legacy()
        rows, refs = edition(TUE)
        refs["BEP", "NYSE"] = 123
        with self.assertRaisesRegex(ValueError, "SEC"):
            ids.observe(self.db, TUE, rows, refs)
        self.assertEqual(self.query("SELECT * FROM decisions"), [])
        corrected = ids.observe(self.db, TUE, *edition(TUE))
        self.assertEqual(corrected[BEP].cik, 2154631)
        self.assertEqual(corrected[SLBT].name, SHARES)

    def test_replay_reads_exact_approved_days_after_interrupted_scheduler(self):
        self.legacy()
        self.assertEqual(ids.reviewed_continuity(self.db, TUE), {})
        expected = ids.review_continuity(self.db, TUE)
        self.assertEqual(ids.review_continuity(self.db, TUE), {})
        stamp = ids.stamp(self.db)
        self.assertEqual(ids.reviewed_continuity(self.db, BASE), {})
        self.assertEqual(ids.reviewed_continuity(self.db, MON), {MON: (AWP,)})
        self.assertEqual(ids.reviewed_continuity(self.db, TUE), expected)
        self.assertEqual(ids.stamp(self.db), stamp)
        ids.observe(self.db, WED, edition(WED)[0])
        self.assertEqual(ids.reviewed_continuity(self.db, WED), expected)
        self.query("UPDATE decisions SET evidence='https://manual.invalid/review' WHERE ticker=?", (AWP,))
        self.query("UPDATE observations SET observed_cik=1 WHERE ticker=? AND day=?", (BEP, MON))
        self.assertEqual(ids.reviewed_continuity(self.db, WED), {TUE: (SLBT,)})
        next_day = "2026-12-31"
        rows, refs = edition(WED)
        rows[SLBT] = record(SLBT, RECLASSIFIED.replace("Class A", "Class B"), "Q")
        ids.observe(self.db, next_day, rows, refs)
        self.assertEqual(ids.reviewed_continuity(self.db, next_day), {})

    def test_natural_confirmations_never_add_new_retries(self):
        for day in (MON, TUE, WED, "2026-12-31"):
            ids.observe(self.db, day, *edition(day))
        self.assertEqual(ids.reviewed_continuity(self.db, "2026-12-31"), {MON: (AWP,), TUE: (BEP, SLBT)})
        self.query("UPDATE decisions SET effective=? WHERE ticker=?", (TUE, SLBT))
        self.query("UPDATE decisions SET new_id='unrelated' WHERE ticker=?", (BEP,))
        self.assertEqual(ids.reviewed_continuity(self.db, "2026-12-31"), {MON: (AWP,)})
