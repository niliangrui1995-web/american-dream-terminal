"""Screening, rank alignment, append-only data and stale-result protections."""
import csv
from datetime import datetime, timedelta
import hashlib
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
import market_cap
import screen_inputs
from point_in_time import sid_of
from daily_update import sessions
from screen_data import save_json
from screen_service import ScreenService, quote_delay
import screener
import screen_pool
from test_screen_data import feed_line, save_events
from test_market_cap import feed, quote
from verify_screen import verify


class RankingTests(unittest.TestCase):
    def test_latest_strength_matches_full_history_including_gaps_and_ties(self):
        rng = np.random.default_rng(428)
        for window in (50, 120, 250):
            for rows in (0, 1, window, window + 1, 420):
                for columns in (1, 7):
                    prices = rng.uniform(1, 20, (rows, columns))
                    breaks = np.zeros_like(prices, dtype=np.int32)
                    if columns > 1:
                        prices[:, 1] = prices[:, 0]
                        prices[-1:, 2] = np.nan
                        breaks[-1:, 3] = 1
                    expected = screener.strength(prices, breaks, window)[-1:]
                    result = screener.strength(prices, breaks, window, latest_only=True)
                    np.testing.assert_array_equal(result, expected, strict=True)

    def test_only_recheck_active_issues_until_latest_session_grace_period_ends(self):
        day = "2025-07-03"
        report = dict(day=day, rows=[
            dict(symbol=s, last=day, volume=v, issues=[why]) for s,v,why in (
                ("A", 12, "两源成交量不符"), ("B", 24, "两源收盘价不符"),
                ("C", 0, "两源成交量不符"), ("D", 2400, "股类需复核"))])
        self.assertEqual(screener.quote_gaps(report, day), {"A", "B"})
        self.assertFalse(screener.quote_gaps(report, "2025-07-07"))
        close = datetime.fromisoformat(day+"T13:00:00-04:00").timestamp()
        self.assertEqual(quote_delay(report, 0, close-60), 0)
        self.assertEqual(quote_delay(report, 0, close+1800), 1800)
        self.assertEqual(quote_delay(report, 1, close+3600), 5400)
        self.assertEqual(quote_delay(report, 2, close+7200), 0)
        self.assertEqual(quote_delay(report, 0, close+86400), 0)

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

    def test_only_matching_date_cross_checks_market_observations(self):
        ref = dict(asof="2025-06-05", price=10, volume=4300)
        self.assertEqual(screener.quality(ref, 10., 4300, ref["asof"]), "")
        self.assertTrue(screener.quality(ref, 10., 8000, ref["asof"]))
        self.assertTrue(screener.quality(ref, 11., 4300, ref["asof"]))
        self.assertFalse(screener.quality(ref, 1., 4300, "2025-06-06"))
        self.assertFalse(screener.quality(None, 1., 4300, ref["asof"]))
        self.assertFalse(screener.quality(dict(ref, time="2025-06-05 15:58:00"), 11., 4300, ref["asof"]))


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
                # D is a seasoned issue with no observation at the 250-day endpoint.
                seq = self.days if i < 3 else [self.days[0], *self.days[51:]]
                for j, day in enumerate(seq):
                    close = 100 + j * (i+1) / 10.
                    volume = 0 if i == 1 and j == 24 else 4000
                    if i == 2 and day == self.day:
                        bar = store.DailyBar("s:" + symbol, day, close, close+1, close-1, close, volume, "test")
                        store.append(extra, day, [bar], {bar.ticker})
                    else:
                        rows.append((symbol, day, close, close+1, close-1, close, volume))
                key = "s:" + symbol
                self.items[key] = dict(id=key, category="equity_candidate", name=symbol, symbol=symbol, exchange="Nasdaq",
                                       first=seq[0], last=self.day, close=close, count=len(seq))
                self.quotes[symbol] = dict(asof=self.day, price=close, volume=volume)
            db.executemany("INSERT INTO samples VALUES (?,?,?,?,?,?,?)", rows)
            db.execute("COPY (SELECT *, 'ayush' AS source FROM samples) TO ? (FORMAT PARQUET)", [str(self.src)])
        self.snapshot = SimpleNamespace(items=self.items, baseline={"s": self.day}, version=1, dbfile=self.db,
                                        files={"s": (self.src, None)}, issue_stamp=0)
        for item in self.items.values():
            item["securityId"] = sid_of(item)
            self.quotes[item["symbol"]]["securityId"] = item["securityId"]
        self.save_caps(self.day)
        save_events(self.root, cash=[("ZZXA", self.days[10], 2.)], end=self.day)
        self.strategy = self.root / "strategy.tdx"
        self.strategy.write_text("强度:=EXTDATA_USER(2,0)/10; 通过:=强度>=80; 通过 AND VOL>0;", encoding="utf-8")
        save_json(self.root / "strategy.json", dict(history=279, requireAll=True, branches={"通过": ["强度"]}))
        save_json(self.root / "closing_quotes" / (self.day + ".json"), self.quotes)

    def save_caps(self, day, amount=10_000_000_000, *, volumes=None, amounts=None):
        payload = feed(*(quote(item["symbol"], item["name"], price=f"${item['close']}",
                               volume=str((volumes or {}).get(key, 4000)), cap=str((amounts or {}).get(key, amount)))
                         for key, item in self.items.items()), asof=day)
        captured = (market_cap.session_close(day) + timedelta(minutes=31)).isoformat()
        path = market_cap.cache_path(self.snapshot, day)
        validated = market_cap._validate(self.snapshot, day, payload, captured=captured)
        market_cap._save_source(self.snapshot, dict(day=day, captured=captured, verified=True,
                                sha256=hashlib.sha256(payload).hexdigest(), payload=payload.decode()), validated)
        save_json(path, validated)

    def run_case(self):
        return screener.execute(self.snapshot, root=self.root, source=self.src, online=False, progress=str)

    def test_us_depositary_exclusion_changes_the_rank_denominator_and_exports(self):
        baseline = self.run_case()
        self.assertEqual(baseline["rows"][2]["status"], "pass")
        self.items["s:ZZXC"]["name"] = "Issuer - American Depositary Shares"
        self.save_caps(self.day)
        result = self.run_case()
        self.assertNotIn("ZZXC", [r["symbol"] for r in result["rows"]])
        self.assertTrue(result["meta"]["excludeUSDepositary"])
        self.assertEqual(result["samples"], {n: count - 1 for n, count in baseline["samples"].items()})
        self.assertEqual(result["rows"][1]["rps250"], 100.)
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["symbols"], 3)
        self.assertIn("s:ZZXC", market_cap.screen_data_source(self.snapshot, self.day)[0])

    def test_nasdaq_precision_applies_to_volume_rule_not_raw_storage(self):
        key = "s:ZZXA"
        self.save_caps(self.day, volumes={key: 4023})
        path = market_cap.cache_path(self.snapshot, self.day)
        data = json.loads(path.read_bytes())
        self.strategy.write_text("强度:=VOL; 通过:=强度=4023; 通过;", encoding="utf-8")
        row = self.run_case()["rows"][0]
        self.assertEqual((row["volume"], row["status"]), (4023, "pass"))
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["selected"], 1)
        data["volumes"][key][1] += 1
        save_json(path, data)
        result = self.run_case()
        self.assertEqual(result["rows"], [])
        self.assertIn("等待当日市值核验", result["waitingFor"])
        self.assertNotIn(key, market_cap.base_volumes(self.snapshot))

    def test_cap_floor_precedes_returns_formulas_and_exports(self):
        original = self.run_case()
        self.assertEqual(original["meta"]["minMarketCap"], 5_000_000_000)
        self.assertIs(original["meta"]["capUniverse"], True)
        self.assertEqual(original["rows"][2]["status"], "pass")
        service = ScreenService(self.root)
        self.addCleanup(service.close)
        self.assertFalse(service.state(self.snapshot)["stale"])
        self.save_caps(self.day, 5_000_000_000, amounts={"s:ZZXC": 4_999_999_999, "s:ZZXD": ""})
        self.assertTrue(service.state(self.snapshot)["stale"])
        with patch.object(screener, "evaluate", wraps=screener.evaluate) as evaluate:
            reduced = self.run_case()
        self.assertEqual(evaluate.call_args.args[1]["C"].shape[0], 2)
        self.assertEqual([r["symbol"] for r in reduced["rows"]], ["ZZXA", "ZZXB"])
        self.assertEqual((reduced["total"], reduced["covered"]), (2, 2))
        self.assertEqual(reduced["samples"], {"50": 2, "120": 2, "250": 2})
        self.assertEqual([r["rps250"] for r in reduced["rows"]], [0., 100.])
        self.assertEqual(reduced["rows"][1]["values"][0], 100.)
        self.assertEqual(original["rows"][1]["rps250"], 50.)
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["symbols"], 2)
        with (self.root / "preview/screen.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual([r["代码"] for r in csv.DictReader(f)], ["ZZXA", "ZZXB"])
        with duckdb.connect() as db:
            self.assertEqual(db.execute("SELECT DISTINCT symbol FROM read_parquet(?) ORDER BY symbol",
                [str(self.root / "preview/rps.parquet")]).fetchall(), [("ZZXA",), ("ZZXB",)])
        self.save_caps(self.day, 5_000_000_001)
        self.assertEqual(self.run_case()["rows"][2]["hits"], ["通过"])

    def test_missing_batch_runs_no_formulas_and_is_distinct_from_an_empty_pool(self):
        market_cap.cache_path(self.snapshot, self.day).unlink()
        with patch.object(screener, "evaluate", side_effect=AssertionError("no candidates")), \
             patch.object(screener, "strength", side_effect=AssertionError("no sample")):
            for pending in (True, False):
                if not pending:
                    self.save_caps(self.day, 4_999_999_999)
                result = self.run_case()
                self.assertEqual((result["rows"], result["total"], result["counts"]), ([], 0, {}))
                self.assertEqual("等待当日市值核验" in result["waitingFor"], pending)
                self.assertEqual(result["samples"], {"50": 0, "120": 0, "250": 0})
                self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["symbols"], 0)

    def test_single_large_stock_gets_no_rps(self):
        self.save_caps(self.day, 4_999_999_999, amounts={"s:ZZXC": 5_000_000_000})
        result = self.run_case()
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["rows"][0]["symbol"], "ZZXC")
        self.assertIsNone(result["rows"][0]["rps250"])
        self.assertEqual(result["samples"], {"50": 0, "120": 0, "250": 0})
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["symbols"], 1)

    def test_full_calendar_year_includes_anniversary_but_never_a_predecessors_history(self):
        amount = 5_000_000_000
        for first, day, expected in [
                ("2025-12-31", "2026-12-30", False), ("2025-12-31", "2026-12-31", True),
                ("2023-03-01", "2024-02-29", False), ("2024-02-29", "2025-02-27", False),
                ("2024-02-29", "2025-02-28", True), ("0001-01-01", "2026-12-31", False),
                ("", "2026-12-31", False), ("2024-14-01", "2026-12-31", False)]:
            with self.subTest(first=first, day=day):
                self.assertEqual(screen_pool.eligible(dict(first=first), amount, day), expected)
        item = dict(first="2021-01-04", issueStart="2025-10-09")
        self.assertFalse(screen_pool.eligible(item, amount, "2026-10-08"))
        self.assertTrue(screen_pool.eligible(item, amount, "2026-10-09"))
        self.assertFalse(screen_pool.eligible(item, amount-1, "2026-10-09"))
        self.items["s:ZZXC"]["issueStart"] = self.days[-240]
        self.save_caps(self.day)
        with patch.object(screener, "evaluate", wraps=screener.evaluate) as evaluate:
            result = self.run_case()
        self.assertEqual(evaluate.call_args.args[1]["C"].shape[0], 3)
        self.assertEqual(result["meta"]["minListingYears"], 1)
        self.assertEqual([r["symbol"] for r in result["rows"]], ["ZZXA", "ZZXB", "ZZXD"])
        self.assertEqual(result["samples"], {"50": 3, "120": 3, "250": 2})
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["symbols"], 3)

    def test_alternate_and_non_rps_rules_run_only_inside_same_cap_universe(self):
        from test_strategy_modes import FORMULA
        self.strategy.write_text(FORMULA, encoding="utf-8")
        save_json(self.root / "strategy.json", {})
        self.save_caps(self.day, 1, amounts={"s:ZZXA": 5_000_000_000, "s:ZZXD": 8_000_000_000})
        with patch.object(screener, "evaluate", wraps=screener.evaluate) as evaluate:
            result = self.run_case()
        self.assertEqual([call.args[1]["C"].shape[0] for call in evaluate.call_args_list], [2, 2])
        self.assertEqual(result["total"], 2)
        self.assertEqual(sum(result["comparison"]["counts"].values()), 2)
        self.assertTrue(result["comparison"]["meta"]["capUniverse"])
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["symbols"], 2)
        result["comparison"]["changes"]["ZZXC"] = {}
        with self.assertRaisesRegex(ValueError, "对照模式包含池外证券"):
            verify(self.snapshot, root=self.root, source=self.src, report=result)

    def test_price_only_strategy_needs_no_side_files(self):
        (self.root/"closing_quotes"/(self.day+".json")).unlink()
        self.strategy.write_text("通过:=C>MA(C,20); 通过;", encoding="utf-8")
        save_json(self.root/"strategy.json", dict(history=279, requireAll=True))
        result = self.run_case()
        self.assertEqual(result["counts"], {"pass": 2, "review": 2})
        self.assertEqual(result["history"]["priorDays"], 0)
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["selected"], 2)

    def test_zero_volume_is_not_a_traded_session_for_minimum_history(self):
        self.strategy.write_text("C>0;", encoding="utf-8")
        save_json(self.root / "strategy.json", dict(history=280, requireAll=False))
        row = self.run_case()["rows"][1]
        self.assertEqual((row["bars"], row["tradedBars"], row["status"]), (280, 279, "review"))
        self.assertIn("有效成交历史不足 280 根", row["issues"])
        save_json(self.root / "strategy.json", dict(history=279, requireAll=False))
        self.assertEqual(self.run_case()["rows"][1]["status"], "pass")

    def test_rule_fingerprint_matches_contents_not_checkout_time(self):
        import os
        sign = lambda: screener.fingerprint(self.snapshot, self.root, self.src)
        before = sign()
        stamp = self.strategy.stat().st_mtime_ns
        os.utime(self.strategy, ns=(stamp, stamp + 10**10))
        self.assertEqual(sign(), before)
        self.strategy.write_bytes(self.strategy.read_bytes().replace(b">=80", b">=90"))
        os.utime(self.strategy, ns=(stamp, stamp))
        self.assertNotEqual(sign(), before)

    def test_source_fingerprint_reuses_only_verified_digests(self):
        import os
        import time

        code = self.root / "market_symbols.py"
        code.write_bytes(b"code = 1")
        stamp = code.stat().st_mtime_ns
        sign = lambda: screener.fingerprint(self.snapshot, self.root, self.src)
        # Advance the clock past the conservative one-second cache cutoff.
        with patch.object(screen_inputs, "__file__", str(self.root / "screen_inputs.py")), \
                patch.object(store, "file_hash", wraps=store.file_hash) as digest, \
                patch.object(time, "time_ns", return_value=time.time_ns() + 10**10):
            before = sign()
            self.assertIn(code, [call.args[0] for call in digest.call_args_list])
            self.assertNotIn(self.strategy, [call.args[0] for call in digest.call_args_list])
            self.assertEqual(sign(), before)
            other = code.with_suffix(".new")
            other.write_bytes(b"code = 2")
            os.utime(other, ns=(stamp, stamp))
            other.replace(code)
            self.assertNotEqual(sign(), before)

    def test_next_close_saves_prices_while_waiting_for_actions_then_reuses_them(self):
        self.strategy.write_text("通过:=VOL>0; 通过;", encoding="utf-8")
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
            batch.append(feed_line(**{"3": price, "6": 4000, "36": 4000,
                                      "30": following+" 16:05:00"}).replace(b"ZZ", sym.encode()))
        with store.connect(self.db, write=True) as db:
            store.append(db, following, bars, set(self.items))
            self.snapshot.version = db.execute("SELECT max(seq) FROM bars").fetchone()[0]
        with self.assertRaisesRegex(ValueError, "公司行动清单尚未覆盖"):
            screener.execute(self.snapshot, root=self.root, source=self.src, online=False, progress=str,
                             batches=[b"\n".join(batch)])
        self.assertEqual(json.loads((self.root/"latest.json").read_bytes()), previous)
        self.assertTrue(ScreenService(self.root).state(self.snapshot)["stale"])
        save_events(self.root, splits=[("ZZXC", following, "2:1")], end=following)
        self.save_caps(following)
        current = self.run_case()
        self.assertEqual(current["day"], following)
        evidence = json.loads((self.root/"closing_quotes"/(following+".json")).read_bytes())
        self.assertEqual(set(evidence), {"ZZXB","ZZXC","ZZXD"})
        self.assertEqual(evidence["ZZXC"]["price"], self.items["s:ZZXC"]["close"])
        self.assertEqual(current["rows"][2]["status"], "pass")
        self.assertFalse(screener.quote_gaps(current, following))
        self.assertEqual(current["rows"][0]["status"], "pass")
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
        self.assertEqual(out["rows"][2]["rps250"], 100.)
        self.assertEqual(out["rows"][1]["status"], "review")
        self.assertIsNone(out["rows"][3]["rps250"])
        self.assertEqual(json.loads((self.root / "latest.json").read_bytes()), out)
        self.assertTrue(out["preliminary"])
        self.assertIn("等待开盘前终核", out["waitingFor"])
        self.assertFalse((self.root / "point_in_time.sqlite3").exists())
        self.assertFalse((self.root / "selected.csv").exists())
        preview = self.root / "preview"
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["checked"], 12)
        with (preview / "selected.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual([r["代码"] for r in csv.DictReader(f)], ["ZZXC"])
        with (preview / "review.csv").open(encoding="utf-8-sig") as f:
            self.assertEqual([r["代码"] for r in csv.DictReader(f)], ["ZZXB", "ZZXD"])
        with duckdb.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM read_parquet(?)", [
                str(preview / "rps.parquet")]).fetchone()[0], 1070)
        old = out["signature"]
        self.strategy.write_text("C<0;", encoding="utf-8")
        self.assertNotEqual(old, screener.fingerprint(self.snapshot, self.root, self.src))

    def test_valid_json_with_changed_screen_values_is_not_served(self):
        out = self.run_case()
        service = ScreenService(self.root)
        self.addCleanup(service.close)
        self.assertTrue(service.state(self.snapshot)["ready"])
        out["rows"][2]["marketCap"] += 1
        save_json(self.root / "latest.json", out)
        self.assertFalse(service.state(self.snapshot)["ready"])
        self.assertIsNone(service.result)

    def test_different_close_stays_out_of_rank_and_selection(self):
        self.quotes["ZZXC"]["price"] *= .1
        save_json(self.root/"closing_quotes"/(self.day+".json"), self.quotes)
        out = self.run_case()
        self.assertEqual(out["rows"][2]["issues"], ["两源收盘价不符"])
        self.assertEqual(out["rows"][2]["status"], "review")
        self.assertIsNone(out["rows"][2]["rps50"])
        self.assertFalse(out["rows"][2]["hits"])
        self.assertEqual(verify(self.snapshot, root=self.root, source=self.src)["checked"], 12)

    def test_former_issue_quote_does_not_match_a_reused_code(self):
        self.quotes["ZZXC"]["securityId"] = "former"
        save_json(self.root/"closing_quotes"/(self.day+".json"), self.quotes)
        row = self.run_case()["rows"][2]
        self.assertIn("身份不一致", row["identityIssue"])
        self.assertEqual(row["status"], "review")
        self.assertIsNone(row["rps120"])

    def test_old_quote_without_a_dated_directory_does_not_inherit_a_current_id(self):
        del self.quotes["ZZXC"]["securityId"]
        save_json(self.root/"closing_quotes"/(self.day+".json"), self.quotes)
        row = self.run_case()["rows"][2]
        self.assertEqual(row["status"], "review")
        self.assertIn("身份不一致", row["identityIssue"])
        self.assertIsNone(row["rps250"])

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
            return dict(signature=screener.fingerprint(snap, self.root, self.src), day=self.day, total=4, generated=1)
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
