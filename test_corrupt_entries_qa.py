"""Corruption handling for valid JSON with malformed but nonempty entries."""
import json
import unittest

import market_cap
from screen_data import save_json
import test_market_cap as fixtures


class CorruptEntryTests(unittest.TestCase):
    def test_structurally_damaged_publication_rebuilds_from_verified_local_source(self):
        f=fixtures.MarketCapTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        self.assertEqual(market_cap.refresh(f.snap),1)
        path=market_cap.cache_path(f.snap,fixtures.DAY)
        data=json.loads(path.read_bytes())
        sid,close,_=data["entries"]["s:ABC"]
        for entry in (None,[1],[sid,close,"45679"],[sid,close,-1]):
            with self.subTest(entry=entry):
                data["entries"]["s:ABC"]=entry
                save_json(path,data)
                self.assertEqual(f.caps(),{})
                self.assertEqual(market_cap.refresh(f.snap),1)
                self.assertEqual(f.caps(),{"s:ABC":45679})
                f.request.assert_called_once()


if __name__=="__main__":
    unittest.main()
