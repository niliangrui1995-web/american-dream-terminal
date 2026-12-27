"""Offline regression fixtures for market batch recovery and screening history."""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np

import corporate_actions
import daily_store as store
import market_cap as market
from price_basis import checked_plan
from screen_data import save_json
import test_market_cap as caps
import test_screen_data as events
import test_screener as screening


class RecoveryTests(unittest.TestCase):
    def test_older_source_no_longer_meets_quorum_after_late_stock_retries_once(self):
        fixture = caps.MarketCapTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.bars([("ABC", "2026-12-23", 10.25, 2500)])
        fixture.item("SECOND", "Other Inc. Common Stock")
        fixture.request.side_effect = [
            caps.feed(caps.quote(), asof=None),
            caps.feed(caps.quote(), caps.quote("SECOND", "Other Inc. Common Stock", cap=200), asof=None),
        ]
        with store.connect(fixture.snap.dbfile, write=True) as db:
            for symbol in ("ABC", "SECOND"):
                row = store.DailyBar("s:" + symbol, caps.DAY, 10.25, 10.3, 10.1, 10.25, 2500, "test")
                self.assertEqual(store.append(db, caps.DAY, [row], {row.ticker}), 1)
        with patch.object(market, "MIN_UNDATED_MATCHES", 1):
            fixture.snap.version = 1
            self.assertEqual(market.refresh(fixture.snap), 1)
            self.assertEqual(fixture.caps(), {"s:ABC": 45679})
            fixture.snap.version = 2
            fixture.now.return_value = caps.NOW + timedelta(minutes=35)
            market.refresh(fixture.snap)
            self.assertEqual(fixture.caps(), {"s:ABC": 45679, "s:SECOND": 200})
            market.refresh(fixture.snap)
            self.assertEqual(fixture.request.call_count, 2)

    def test_explicit_depositary_and_common_stock_are_different_instruments(self):
        ordinary = "QA Corp. - Common Stock"
        ads = "QA Corp. - American Depositary Shares"
        self.assertTrue(market._same_listing(ads, "QA Corp. - ADS"))
        for a, b in ((ordinary, ads), (ads, ordinary), (ordinary, "QA Corp. - ADR")):
            with self.subTest(local=a, vendor=b):
                self.assertFalse(market._same_listing(a, b))

    def test_bad_split_data_must_not_produce_a_clean_signal(self):
        for raw in ("0:1", "-2:1", "NaN:1"):
            with self.subTest(raw=raw), TemporaryDirectory() as folder:
                root = Path(folder)
                events.save_events(root, splits=[("ZZ", events.DAY, raw)])
                prices = np.array([30., 30., 30., 10.])
                try:
                    book = corporate_actions.Actions(root)
                    plan = checked_plan(book, "ZZ", events.DAYS, prices, prices, [100]*4, events.DAYS[-2])
                except ValueError:
                    continue
                self.assertTrue(any(d == events.DAY for d, _ in plan.issues))

    def screen(self, formula, history, require_all):
        case = screening.OfflineTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.strategy.write_text(formula,encoding="utf-8")
        save_json(case.root/"strategy.json", dict(history=history, requireAll=require_all))
        return case

    def test_reference_to_yesterdays_dynamic_cumulative_count_respects_review_hold(self):
        case = self.screen("X:=IF(C>127.85,1,0);Y:=REF(COUNT(C>0,X),1);Y>0;",279,True)
        (case.root/"sources/event_review.csv").write_text(
            "symbol,day,reason,severity\nZZXA,"+case.days[0]+",uncertain,review\n", encoding="utf-8")
        row = case.run_case()["rows"][0]
        self.assertEqual(row["symbol"], "ZZXA")
        self.assertEqual(row["status"], "review")
        self.assertTrue(row["cumulativeCount"])
        case.strategy.write_text("X:=IF(C>127.85,1,0);COUNT(C>0,X)>0;", encoding="utf-8")
        self.assertEqual(case.run_case()["rows"][0]["status"], "pass")


if __name__ == "__main__":
    unittest.main()
