"""Screening, rank alignment, append-only data and stale-result protections."""
import csv
from datetime import datetime
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import numpy as np

import daily_store as store
from daily_update import sessions
from screen_data import save_json
from screen_service import ScreenService, capital_delay
import screener
from test_screen_data import feed_line, save_events
from verify_actions import write_csv
from verify_screen import verify


class RankingTests(unittest.TestCase):
    def test_only_recheck_active_issues_until_latest_session_grace_period_ends(self):
        day = "2025-07-03"
        report = dict(day=day, rows=[
            dict(symbol=s, last=day, volume=v, issues=[why]) for s,v,why in (
                ("A", 12, "两源成交量不符"), ("B", 24, "股本快照早于当日收盘"),
                ("C", 0, "缺当日流通股本"), ("D", 2400, "股类需复核"))])
        self.assertEqual(screener.quote_gaps(report, day), {"A", "B"})
        self.assertFalse(screener.quote_gaps(report, "2025-07-07"))
        close = datetime.fromisoformat(day+"T13:00:00-04:00").timestamp()
        self.assertEqual(capital_delay(report, 0, close-60), 0)
        self.assertEqual(capital_delay(report, 0, close+1800), 1800)
        self.assertEqual(capital_delay(report, 1, close+3600), 5400)
        self.assertEqual(capital_delay(report, 2, close+7200), 0)
        self.assertEqual(capital_delay(report, 0, close+86400), 0)

    def test_midrank_ties_nulls_and_single_sample(self):
        values = np.asarray([[1, 3, 2, 3], [np.nan, 4, np.nan, np.nan], [1, 2, 3, 4], [9, 9, 9, np.nan]])
        np.testing.assert_equal(screener.percentiles(values),
            [[0, 833, 333, 833], [-1, -1, -1, -1], [0, 333, 667, 1000], [500, 500, 500, -1]])

    def test_exchange_days_endpoint_gaps_and_unverified_break(self):
        prices = np.array([[2., 3., 1., 5.], [1., 1., 1., 2.], [2., 4., 9., np.nan], [1., 2., 3., 4.]])
        breaks = np.zeros(prices.shape, np.uint16)
        breaks[1:, 2] = 1
        np.testing.assert_equal(screener.strength(prices, breaks, 2), [
            [-1, -1, -1, -1], [-1, -1, -1, -1], [0, 1000, -1, -1], [0, 500, 1000, 500]])

    def test_unknown_price_or_date_does_not_enter_engine(self):
        for changes in (dict(v=[0, -5]), dict(o=[np.nan, 3]), dict(l=[1, 4]), dict(d=[1, 1])):
            x = dict(slot=[0, 0], d=[1, 2], l=[1, 1], o=[3, 3], h=[4, 4], c=[4, 4], v=[50, 52])
            x.update(changes)
            with self.assertRaises(ValueError):
                screener.validate_rows({k: np.array(v) for k, v in x.items()}, 1)
        with self.assertRaises(ValueError):
            screener.calendar_index(np.asarray([np.datetime64("2025-07-04").astype(int)]), "2025-07-07")

    def test_capital_does_not_replace_a_mismatched_market_observation(self):
        ref = dict(asof="2025-06-05", price=10, volume=4300, total=50000, shares=20000)
        self.assertEqual(screener.quality(ref, 10., 4300, ref["asof"]), "")
        self.assertTrue(screener.quality(ref, 10., 8000, ref["asof"]))
        self.assertTrue(screener.quality(ref, 11., 4300, ref["asof"]))
        self.assertTrue(screener.quality(ref, 10., 4300, "2025-06-06"))
        self.assertEqual(screener.quality(dict(ref, note="待核", shares=None),
                                           11., 4300, ref["asof"]), "股本快照与收盘价不符")


class OfflineTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "daily.sqlite3"
        self.src = self.root / "market.parquet"
        self.days = [s for s, _ in sessions("2024-02-01", 2025) if s >= "2024-02-01"][:280]
        self.day = self.days[-1]
        self.items = {}
        self.quotes = {}
        with duckdb.connect() as db, store.connect(self.db, write=True) as extra:
            db.execute("""CREATE TABLE samples (symbol VARCHAR,date_et DATE,open DOUBLE,high DOUBLE,
                          low DOUBLE,close DOUBLE,volume DOUBLE)""")
            rows = []
            for i, symbol in enumerate(("ZZXA", "ZZXB", "ZZXC", "ZZXD")):
                seq = self.days[0 if i < 3 else 50:]
                for j, day in enumerate(seq):
                    close = 100 + j * (i+1) / 10.
                    volume = 0 if i == 1 and j == 24 else 4000
                    if i == 2 and day == self.day:
                        bar = store.DailyBar("s:" + symbol, day, close, close+1, close-1, close, volume, "test")
                        store.append(extra, day, [bar], {bar.ticker})
                    else:
                        rows.append((symbol, day, close, close+1, close-1, close, volume))
                key = "s:" + symbol
                self.items[key] = dict(id=key, category="equity_candidate", name=symbol, symbol=symbol,
                                       first=seq[0], last=self.day, close=close, count=len(seq))
                self.quotes[symbol] = dict(asof=self.day, total=100000, shares=50000, price=close, volume=volume)
            db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?)", rows)
            db.execute("COPY samples TO ? (FORMAT PARQUET)", [str(self.src)])
        self.snapshot = SimpleNamespace(items=self.items, baseline={"s": self.day}, version=1, dbfile=self.db)
        save_events(self.root, cash=[("ZZXA", self.days[10], 2.)], end=self.day)
        self.strategy = self.root / "strategy.tdx"
        self.strategy.write_text("强度:=EXTDATA_USER(2,0)/10; 通过:=强度>=80; 通过 AND VOL<CAPITAL;", encoding="utf-8")
        save_json(self.root / "strategy.json", dict(history=279, requireAll=True, branches={"通过": ["强度"]}))
        save_json(self.root / "capital" / (self.day + ".json"), self.quotes)

    def run_case(self):
        return screener.execute(self.snapshot, root=self.root, source=self.src, online=False, progress=str)

    def test_turnover_uses_just_the_selected_day_and_exact_boundary(self):
        self.strategy.write_text("换手:=VOL / CAPITAL * 100; 换手 < 25;", encoding="utf-8")
        save_json(self.root / "strategy.json", dict(history=279, requireAll=True))
        self.quotes["ZZXA"]["shares"] = 16000
        self.quotes["ZZXC"]["shares"] = 16001
        save_json(self.root / "capital" / (self.day + ".json"), self.quotes)
        result = self.run_case()
        rows = {r["symbol"]: r for r in result["rows"]}
        self.assertEqual(result["history"]["priorFloats"], 0)
        self.assertEqual(rows["ZZXA"]["values"], [25., 0.])
        self.assertEqual(rows["ZZXC"]["status"], "pass")
        del self.quotes["ZZXC"]
        save_json(self.root / "capital" / (self.day + ".json"), self.quotes)
        later = next(r for r in self.run_case()["rows"] if r["symbol"]=="ZZXC")
        self.assertIsNone(later["turnover"])
        self.assertEqual(later["status"], "review")

    def test_next_close_saves_float_while_waiting_for_actions_then_reuses_it(self):
        self.strategy.write_text("换手:=VOL/CAPITAL*100; 换手<15;", encoding="utf-8")
        save_json(self.root / "strategy.json", dict(history=279, requireAll=True))
        previous = self.run_case()
        following = next(d for d, _ in sessions(self.day, 2025) if d > self.day)
        batch, bars = [], []
        for key, item in self.items.items():
            sym = item["symbol"]
            price = item["close"] / (2 if sym == "ZZXC" else 1)
            item.update(close=price, last=following, count=item["count"]+1)
            bars.append(store.DailyBar(key, following, price, price+1, price-1, price, 4000, "test"))
            if sym == "ZZXA":
                continue
            batch.append(feed_line(**{"3": price, "6": 4000, "36": 4000, "44": price/2,
                                      "45": price, "30": following+" 16:05:00"}).replace(b"ZZ", sym.encode()))
        with store.connect(self.db, write=True) as db:
            store.append(db, following, bars, set(self.items))
            self.snapshot.version = db.execute("SELECT max(seq) FROM bars").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "公司行动清单尚未覆盖"):
            screener.execute(self.snapshot, root=self.root, source=self.src, online=False, progress=str,
                             batches=[b"\n".join(batch)])
        self.assertEqual(json.loads((self.root/"latest.json").read_bytes()), previous)
        self.assertTrue(ScreenService(self.root).state(self.snapshot)["stale"])
        save_events(self.root, splits=[("ZZXC", following, "2:1")], end=following)
        current = self.run_case()
        self.assertEqual(current["day"], following)
        self.assertEqual(current["rows"][2]["shares"], 50000000)
        self.assertAlmostEqual(current["rows"][2]["turnover"], .008)
        self.assertEqual(current["rows"][2]["status"], "pass")
        self.assertEqual(screener.quote_gaps(current, following), {"ZZXA"})
        self.assertIsNone(current["rows"][0]["turnover"])
        self.assertEqual(current["rows"][0]["status"], "review")
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["checked"], 12)

    def test_dynamic_count_reaches_beyond_minimum_history(self):
        flag = self.root / "sources" / "event_review.csv"
        flag.write_text("symbol,day,reason,severity\nZZXA," + self.days[0] + ",旧日存疑,review\n",
                        encoding="utf-8")
        self.strategy.write_text("通过:=COUNT(C>0,HHVBARS(C,20))>0; 通过;", encoding="utf-8")
        save_json(self.root / "strategy.json", dict(history=279, requireAll=True))
        results = self.run_case()["rows"]
        self.assertTrue(results[0]["cumulativeCount"])
        self.assertIn("累计 COUNT", results[0]["issues"][0])
        self.assertEqual(results[0]["status"], "review")
        self.assertEqual(results[2]["status"], "pass")
        self.strategy.write_text("通过:=COUNT(C>0,10)>0; 通过;", encoding="utf-8")
        self.assertEqual(self.run_case()["rows"][0]["status"], "pass")

    def test_full_screen_and_reports(self):
        out = self.run_case()
        self.assertEqual(out["counts"], {"pass": 1, "fail": 1, "review": 2})
        self.assertEqual(out["rows"][2]["hits"], ["通过"])
        self.assertEqual(out["rows"][2]["turnover"], 8.)
        self.assertEqual(out["rows"][2]["rps250"], 100.)
        self.assertEqual(out["rows"][1]["status"], "review")
        self.assertIsNone(out["rows"][3]["rps250"])
        self.assertEqual(json.loads((self.root / "latest.json").read_bytes()), out)
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["checked"], 12)
        with (self.root / "selected.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual([r["代码"] for r in csv.DictReader(f)], ["ZZXC"])
        with (self.root / "review.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual([r["代码"] for r in csv.DictReader(f)], ["ZZXB", "ZZXD"])
        with duckdb.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM read_parquet(?)", [
                str(self.root / "rps.parquet")]).fetchone()[0], 1070)
        old = out["signature"]
        self.strategy.write_text("C<0;", encoding="utf-8")
        self.assertNotEqual(old, screener.fingerprint(self.snapshot, self.root, self.src))

    def test_hard_block_does_not_overwrite_raw_quote(self):
        write_csv(self.root / "sources/float_review.csv", "symbol day reason evidence",
                  [["ZZXC", self.day, "股类不符", "issuer"]])
        out = self.run_case()
        self.assertEqual(out["rows"][2]["issues"], ["股类不符"])
        self.assertEqual(out["rows"][2]["status"], "review")
        self.assertFalse(out["rows"][2]["hits"])
        self.assertIsNone(out["rows"][2]["turnover"])
        self.assertEqual(json.loads((self.root / "capital" / (self.day+".json")).read_bytes())["ZZXC"]["shares"], 50000)

    def test_hold_continues_only_for_matching_identity(self):
        write_csv(self.root / "sources/float_review.csv", "symbol name day until reason evidence",
                  [["ZZXA", "ZZXA", self.days[-2], "", "股类不符", "issuer"],
                   ["ZZXB", "former", self.days[-2], "", "股类不符", "issuer"],
                   ["ZZXC", "ZZXC", self.days[-2], self.days[-2], "待复核", "issuer"]])
        out = self.run_case()
        self.assertIn("股类不符", out["rows"][0]["issues"])
        self.assertFalse(any("股类不符" in row["issues"] or "待复核" in row["issues"]
                             for row in out["rows"][1:]))

    def test_cross_listed_receipt_needs_same_class_float(self):
        write_csv(self.root / "sources/adr_scope.csv", "symbol name scope", [["ZZXC", "ZZXC", "cross_listed"]])
        local = screener.verified_capital(self.root, self.day, {"ZZXC": self.items["s:ZZXC"]}, self.quotes,
                                         {"requireLocalFloat": True})
        self.assertIsNone(local["ZZXC"]["shares"])
        self.assertEqual(self.quotes["ZZXC"]["shares"], 50000)

    def test_stale_inputs_and_insufficient_coverage(self):
        book = self.root / "sources/events.json"
        old = json.loads(book.read_bytes())
        save_json(book, dict(old, through=self.days[-2]))
        with self.assertRaisesRegex(ValueError, "尚未覆盖"):
            self.run_case()
        save_json(book, old)
        self.items["s:ZZXA"]["count"] = 100
        with self.assertRaisesRegex(ValueError, "行情快照"):
            self.run_case()
        self.assertFalse((self.root / "selected.csv").exists())

    def test_background_single_worker_and_stale_signature(self):
        service = ScreenService(self.root)
        self.addCleanup(service.close)
        ready, release = threading.Event(), threading.Event()
        def worker(snap, **kwargs):
            ready.set()
            release.wait(5)
            return dict(signature=screener.fingerprint(snap, self.root), day=self.day, total=4, generated=1)
        with patch("screen_service.execute", side_effect=worker) as execute:
            self.assertTrue(service.request(self.snapshot))
            self.assertTrue(ready.wait(5))
            self.assertTrue(service.state(self.snapshot)["running"])
            self.assertFalse(service.request(self.snapshot, force=True))
            self.assertFalse(service.request(self.snapshot))
            release.set()
            service.thread.join(5)
            self.assertEqual(execute.call_count, 1)
            self.assertFalse(service.state(self.snapshot)["stale"])
            delayed = service.state(self.snapshot, "2025-12-31")
            self.assertTrue(delayed["waiting"] and delayed["stale"])
            self.assertFalse(service.request(self.snapshot))
            self.strategy.write_text("C<0;", encoding="utf-8")
            self.assertTrue(service.state(self.snapshot)["stale"])


if __name__ == "__main__":
    unittest.main()
