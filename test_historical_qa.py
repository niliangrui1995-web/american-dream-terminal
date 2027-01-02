"""Historical day must be verified against the original identities on that day."""
import csv
from datetime import date,datetime,timedelta
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from daily_update import sessions
import import_history as archive
import point_in_time as history
import security_master as ids


class HistoricalIssueTests(unittest.TestCase):
    day="2025-04-01"
    def setUp(self):
        t=TemporaryDirectory();self.addCleanup(t.cleanup)
        self.root=Path(t.name)
        self.db=self.root/"daily.db"
        self.rows={"s:QAA":dict(name="A Inc Common Stock",category="equity_candidate",exchange_code="Q"),
                   "s:QAB":dict(name="B Inc Common Stock",category="equity_candidate",exchange_code="Q"),
                   "s:QAC":dict(name="C Inc Common Stock",category="equity_candidate",exchange_code="Q")}

    def load(self, originals, *, available_at=None):
        source=self.root/"day.csv"; spec=self.root/"manifest.json"
        with source.open("w",encoding="utf-8",newline="") as stream:
            sink=csv.writer(stream);sink.writerow(archive.HEADINGS)
            for i,(k,old) in enumerate(originals.items()):
                sink.writerow([old.sid,k[2:],old.name,100+i*2,500,90,80,75,5_000_000_000,"2023-06-01"])
        start=(date.fromisoformat(self.day)-timedelta(days=440)).isoformat()
        days=[d for d,_ in sessions(start,2025) if d<=self.day]
        spec.write_text(json.dumps(dict(sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            count=len(originals),date_et=self.day,available_at=available_at or self.day+"T17:00:00-04:00",
            source_url="https://example.invalid/history",price_basis="forward_to_day",
            universe="us_equities_as_of",dates={str(n):days[-n-1] for n in history.PERIODS})),encoding="utf-8")
        return archive.load(self.root,source,spec,dbfile=self.db)

    def test_fractional_source_time_is_not_visible_at_the_start_of_its_second(self):
        original = ids.observe(self.db, self.day, self.rows)
        value = self.day + "T17:00:00.800-04:00"
        self.load(original, available_at=value)
        before = int(datetime.fromisoformat(value).timestamp())
        self.assertIsNone(history.replay(self.root, self.day, known_at=before))
        self.assertEqual(history.replay(self.root, self.day, known_at=before+1)["available"], before+1)

    def test_new_security_or_rename_after_the_cutoff_does_not_change_old_identity(self):
        original=ids.observe(self.db,self.day,self.rows)
        changed={**self.rows,"s:QAA":dict(self.rows["s:QAA"],name="New Inc Common Stock")}
        ids.observe(self.db,"2025-04-02",changed)
        ids.resolve(self.db,"s:QAA",expected_id=original["s:QAA"].sid,expected_name=changed["s:QAA"]["name"],
                    effective="2025-04-02",new_issue=True,evidence="https://example.invalid/change")
        self.assertTrue(self.load(original)["membershipVerified"])
        self.assertEqual(history.replay(self.root,self.day)["rows"][0]["sid"],original["s:QAA"].sid)

    def test_preissue_comparison_prices_invalid_even_when_current_name_matches(self):
        ids.observe(self.db,"2025-03-31",{k:v for k,v in self.rows.items() if k!="s:QAC"})
        original=ids.observe(self.db,self.day,self.rows)
        self.assertEqual(original["s:QAC"].start,self.day)
        with self.assertRaises(ValueError):
            self.load(original)

    def test_first_import_missing_a_confirmed_ordinary_common_stock_is_not_a_complete_universe(self):
        original=ids.observe(self.db,self.day,self.rows)
        original.pop("s:QAC")
        with self.assertRaises(ValueError):
            self.load(original)


if __name__=="__main__":
    unittest.main()
