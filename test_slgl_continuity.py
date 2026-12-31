"""A directory can announce the Sol-Gel rename one evening before it trades."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import daily_sources as sources
import daily_store as store
import market_cap
import security_master as ids
from test_listing_continuity import BASE, MON, TUE, WED, edition, record


KEY, CIK = "s:SLGL", 1684693
THU, LATER = "2026-12-31", "2027-01-04"
OLD = "Sol-Gel Technologies Ltd. - Ordinary Shares"
NEW = "Sol-Gel Therapeutics Ltd. - Ordinary Shares"


def observe(path, day, name=OLD, *, cik=CIK, venue="Q", **fields):
    row = dict(record(KEY, name, venue), **fields)
    refs = {("SLGL", ids.EXCHANGES[venue]): cik} if cik else {}
    return ids.observe(path, day, {KEY: row}, refs)[KEY]


def query(path, sql):
    with closing(sqlite3.connect(ids.path_for(path))) as db:
        return db.execute(sql).fetchall()


class SolGelContinuity(unittest.TestCase):
    def database(self, days=(BASE, MON, TUE)):
        path = Path(self.enterContext(TemporaryDirectory())) / "updates/daily.sqlite3"
        for day in days:
            observe(path, day)
        return path

    def test_either_first_edition_keeps_the_original_id_and_effective_trading_date(self):
        for label, first in ((OLD, THU), (NEW, WED)):
            with self.subTest(first=first):
                path = self.database()
                origin = ids.directory(path)[1][KEY]
                wednesday = observe(path, WED, label)
                with self.assertRaisesRegex(ValueError, "同日目录"):
                    observe(path, WED, NEW if label == OLD else OLD)
                self.assertEqual(observe(path, WED, label), wednesday)
                effective = observe(path, THU, NEW)
                with store.connect(path, write=True) as db:
                    for day, issue, name in ((WED, wednesday, OLD), (THU, effective, NEW)):
                        book = ids.directory(path, day, exact=True)[1]
                        self.assertEqual(book[KEY], issue)
                        self.assertEqual((issue.name, issue.status, issue.cik, issue.sid, issue.start),
                                         (name, "", CIK, origin.sid, origin.start))
                        bar = store.DailyBar(KEY, day, 10, 12, 9, 11, 123, "marketparquet")
                        self.assertEqual(store.append(db, day, [bar], {KEY}, book=book), 1)
                self.assertEqual([r[0] for r in store.read_rows(KEY, path=path)], [WED, THU])
                self.assertEqual(query(path, "SELECT day,observed_name FROM observations ORDER BY day")[-2:],
                                 [(WED, label), (THU, NEW)])
                self.assertEqual(query(path, "SELECT day,previous_id,new_id,effective FROM decisions"),
                                 [(first, origin.sid, origin.sid, THU)])
                self.assertEqual(ids.reviewed_continuity(path, THU), {first: (KEY,)})

    def test_renaming_the_issuer_does_not_authorize_another_share_class(self):
        path = self.database()
        for day, name in ((WED, OLD), (THU, NEW)):
            issue = observe(path, day, NEW)
            company = name.partition(" - ")[0]
            self.assertTrue(sources.quote_matches(issue, day, KEY, "SLGL", "OQ", company))
            self.assertTrue(market_cap._same_listing(name, company + " Ordinary Shares"))
            for kind in ("Class A", "Class B", "Series 1", "Warrants"):
                with self.subTest(day=day, kind=kind):
                    label = f"{company} {kind} Ordinary Shares"
                    self.assertFalse(sources.quote_matches(issue, day, KEY, "SLGL", "OQ",
                                                           "公司简称", english=label))
                    self.assertFalse(market_cap._same_listing(name, label))

    def test_recover_only_the_dates_actually_held_before_upgrade(self):
        for held in ((WED,), (THU,), (WED, THU)):
            with self.subTest(held=held):
                path = self.database()
                with patch.object(ids, "_review_continuity", return_value={}):
                    if WED not in held:
                        observe(path, WED)
                    for day in held:
                        self.assertEqual(observe(path, day, NEW).status, ids.DIFFERENT)
                expected = {d: (KEY,) for d in held}
                self.assertEqual(ids.review_continuity(path, held[-1]), expected)
                self.assertEqual(ids.review_continuity(path, held[-1]), {})
                self.assertEqual(ids.reviewed_continuity(path, WED), {WED: (KEY,)} if WED in held else {})
                if THU not in held:
                    self.assertFalse(observe(path, THU, NEW).status)
                self.assertEqual(ids.reviewed_continuity(path, THU), expected)
                self.assertEqual(ids.directory(path, WED, exact=True)[1][KEY].name, OLD)
                self.assertEqual(ids.directory(path, THU, exact=True)[1][KEY].name, NEW)

    def test_no_release_for_missing_or_different_issuer_market_or_shares(self):
        for fields in (dict(cik=None), dict(cik=CIK + 1), dict(venue="N"), dict(category="preferred"),
                       dict(name=NEW.replace("Ordinary", "Class A Ordinary"))):
            with self.subTest(fields=fields):
                path = self.database()
                observe(path, WED)
                self.assertTrue(observe(path, THU, **({"name": NEW} | fields)).status)
                self.assertFalse(query(path, "SELECT * FROM decisions"))
        path = self.database()
        self.assertTrue(observe(path, WED, NEW, cik=None).status)
        self.assertTrue(observe(path, THU, NEW).status)
        self.assertFalse(query(path, "SELECT * FROM decisions"))

    def test_no_approval_without_prior_evidence_or_outside_the_notice(self):
        path = self.database(())
        issue = ids.observe(path, WED, {KEY: record(KEY, NEW, "Q")}, {("SLGL", "Nasdaq"): CIK},
                            installed={KEY: record(KEY, OLD, "Q")})[KEY]
        self.assertEqual(issue.status, ids.DIFFERENT)
        self.assertFalse(query(path, "SELECT * FROM decisions"))
        for days, change in (((BASE, MON), TUE), ((BASE, MON, TUE, WED, THU), LATER)):
            path = self.database(days)
            self.assertTrue(observe(path, change, NEW).status)
            if change == TUE:
                self.assertTrue(observe(path, WED, NEW).status)
                self.assertTrue(observe(path, THU, NEW).status)
            self.assertFalse(query(path, "SELECT * FROM decisions"))
        path = self.database()
        observe(path, WED, NEW)
        observe(path, THU, NEW)
        self.assertEqual(observe(path, LATER, OLD).status, ids.DIFFERENT)
        self.assertFalse(ids.reviewed_continuity(path, LATER))

    def test_original_three_notices_do_not_gain_a_december_31_release(self):
        path = self.database(())
        with patch.object(ids, "_review_continuity", return_value={}):
            for day in (BASE, MON, TUE, WED, THU):
                ids.observe(path, day, *edition(day))
        self.assertTrue(all(item.status for item in ids.directory(path)[1].values()))
        self.assertEqual(ids.review_continuity(path, THU), {})
        self.assertFalse(query(path, "SELECT * FROM decisions"))
