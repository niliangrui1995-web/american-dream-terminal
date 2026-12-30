"""Synthetic event histories and dated liquidity snapshots, no internet access."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb
import numpy as np

from corporate_actions import Actions, Factors
import security_master as identities
from screen_data import EVENT_FILES, parse_closing_quotes, save_json, stock_listings, stocks, sync_closing_quotes, sync_events
from verify_actions import check_actions, events, implied_cash, write_csv


DAY = "2025-06-05"
DAYS = ["2025-06-02", "2025-06-03", "2025-06-04", DAY]


def feed_line(**overrides):
    fields = [""] * 57
    data = {0: 'v_usZZ="200', 2: "ZZ.OQ", 3: "10", 6: "250000", 30: DAY + " 16:05:00",
            35: "USD", 36: "250000", 56: "GP"}
    data.update({int(k): str(v) for k, v in overrides.items()})
    for k, v in data.items():
        fields[k] = v
    return "~".join(fields).encode()


def save_events(root, splits=(), cash=(), end=DAY):
    folder = root / "sources"
    folder.mkdir(exist_ok=True)
    hashes = {}
    with duckdb.connect() as con:
        for key, records, fields in zip(EVENT_FILES, (splits, cash),
                                         ("split_factor VARCHAR", "amount DOUBLE"), strict=True):
            con.execute(f"CREATE TABLE {key} (symbol VARCHAR, report_date VARCHAR, {fields})")
            if records:
                con.executemany(f"INSERT INTO {key} VALUES (?, ?, ?)", records)
            path = folder / (key + ".parquet")
            con.execute(f"COPY {key} TO ? (FORMAT PARQUET)", [str(path)])
            hashes[key] = hashlib.sha256(path.read_bytes()).hexdigest()
    save_json(folder / "events.json", {"through": end, "hashes": hashes})
    return folder


class ClosingQuoteTests(unittest.TestCase):
    def test_busy_reader_during_publish(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            target = root / "latest.json"
            save_json(target, {"value": 1})
            replace = Path.replace
            calls = []

            def busy(src, path):
                calls.append(path)
                if len(calls) == 1:
                    self.assertEqual(json.loads(target.read_bytes()), {"value": 1})
                    raise PermissionError("reader")
                return replace(src, path)

            with patch.object(Path, "replace", busy), patch("screen_data.time.sleep"):
                save_json(target, {"value": 2})
            self.assertEqual(calls, [target, target])
            self.assertEqual(json.loads(target.read_bytes()), {"value": 2})
            self.assertEqual(list(root.iterdir()), [target])

    def test_only_closing_price_volume_and_provenance_are_cached(self):
        def one(raw):
            return parse_closing_quotes(raw, DAY, {"ZZ": "ZZ"})
        self.assertEqual(one(feed_line()), {"ZZ": dict(asof=DAY, time=DAY+" 16:05:00",
                         price=10, volume=250000, source="tencent_us")})
        for key, value in ((0, 'v_usAA="x'), (2, "ZZ.HK"), (2, "YY.N"), (35, "CAD"),
                           (36, 1), (30, "2025-06-04 16:00:00"), (3, "nan"), (56, "ZS")):
            self.assertFalse(one(feed_line(**{str(key): value})))
        conflicting = feed_line() + b"\n" + feed_line(**{"3": 20})
        self.assertEqual(one(conflicting), {})

    def test_stock_pool_does_not_transfer_old_fund_exclusion(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            write_csv(root / "sources/funds.csv", "symbol name evidence",
                      [["AA", "Former", "SEC"], ["CC", "Credit", "SEC"]])
            snap = SimpleNamespace(items={key: dict(id=key, symbol=key[2:], category=category, name=label)
               for key, category, label in [("s:AA", "equity_candidate", "New Bank"),
                                            ("s:BB", "warrant", "Warrant"), ("s:CC", "other", "Credit"),
                                            ("i:AA", "index", "Benchmark"), ("s:DD", "other", "My Fund")]})
            self.assertEqual(list(stocks(snap, root)), ["AA"])

    def test_reuse_closing_quotes_and_dated_cache(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            feed = SimpleNamespace(get=lambda *a, **kw: self.fail("重复请求"))
            got = sync_closing_quotes(root, DAY, ["ZZ"], feed, str, [feed_line()])
            self.assertEqual(sync_closing_quotes(root, DAY, ["ZZ"], feed, str), got)
            self.assertFalse(sync_closing_quotes(root, "2025-06-06", ["ZZ"], None, str))

    def test_exclude_depositary_securities_by_issue_name_not_symbol_or_country(self):
        names = {"GMAB": "Genmab A/S - American Depositary Shares",
                 "ONC": "BeOne Medicines - American Depository Receipts",
                 "PSNY": "Issuer - Class A ADS", "API": "Issuer - ADSs, each representing one share",
                 "BUD": "Issuer Sponsored ADR (Belgium)", "XY": "Bank A.D.R.s",
                 "ADSE": "ADS-TEC ENERGY PLC - Ordinary Shares", "ADS": "Issuer Common Stock",
                 "ACN": "Accenture plc Class A Ordinary Shares (Ireland)"}
        with tempfile.TemporaryDirectory() as name:
            snapshot = SimpleNamespace(items={k: dict(id="s:"+k, symbol=k, name=n, category="equity_candidate")
                                             for k, n in names.items()})
            allowed = set(stocks(snapshot, Path(name)))
            self.assertEqual(allowed, {"ADSE", "ADS", "ACN"})
            listing = {item["id"]: item for item in snapshot.items.values()}
            identities.identify(listing, {})
            self.assertEqual({row["symbol"] for row in listing.values() if not row["depositary"]}, allowed)
            # A cached label from an earlier edition must not survive a verified name change.
            issue = identities.make_issue("s:ADSE", dict(name="Bank A.D.R.s", category="equity_candidate",
                                                         exchange_code="Q"))
            identities.identify(listing, {"s:ADSE": issue})
            self.assertTrue(listing["s:ADSE"]["depositary"])

    def test_verified_nyse_depositary_classes_stay_in_quote_checks_not_in_ranks(self):
        from point_in_time import unrepresented
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        label = "Embotelladora Andina S.A. Common Stock"
        meta = dict(name=label, category="equity_candidate", exchange_code="N")
        book = {"s:" + s: identities.make_issue("s:" + s, meta, 925261)
                for s in ("AKO.A", "AKO.B", "OTHER")}
        items = {k: dict(id=k, symbol=k[2:]) for k in book}
        snap = SimpleNamespace(items=items, issues=book, directory_day="2026-12-29")
        identities.identify(items, book, day=snap.directory_day)
        self.assertEqual(set(stock_listings(snap, root)), {"AKO.A", "AKO.B", "OTHER"})
        self.assertEqual(set(stocks(snap, root)), {"OTHER"})
        self.assertEqual({v["symbol"] for v in items.values() if v["depositary"]}, {"AKO.A", "AKO.B"})
        without_bars = SimpleNamespace(items={}, issues=book, directory_day=snap.directory_day)
        self.assertEqual(unrepresented(without_bars, root), ["OTHER"])
        # Existing editions and a different security must not inherit the correction.
        snap.directory_day = "2026-12-28"
        self.assertEqual(set(stocks(snap, root)), {"AKO.A", "AKO.B", "OTHER"})
        snap.directory_day = "2026-12-30"
        original = book["s:AKO.A"]
        for change in (dict(cik=None), dict(cik=925262), dict(sid="replacement"),
                       dict(status=identities.DIFFERENT), dict(exchange_code="Q"),
                       dict(name="Other Company Common Stock"), dict(start="2026-12-30"),
                       dict(ticker="s:AKO.B")):
            book["s:AKO.A"] = replace(original, **change)
            identities.identify(items, book, day=snap.directory_day)
            self.assertFalse(items["s:AKO.A"]["depositary"], change)
            self.assertIn("AKO.A", stocks(snap, root), change)
            self.assertNotIn("AKO.B", stocks(snap, root), change)

    def test_adr_and_unrepresented_closes_are_archived_outside_the_screen_pool(self):
        import screener
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        day = "2026-12-29"
        names = {"AKO.A": "Embotelladora Andina S.A. Common Stock",
                 "NEW.V": "New Company Common Stock When-Issued",
                 "HOLD": "Pending Company Common Stock"}
        book = {"s:" + code: identities.make_issue("s:" + code,
                dict(name=name, category="equity_candidate", exchange_code="N"),
                925261 if code == "AKO.A" else None) for code, name in names.items()}
        book["s:HOLD"] = replace(book["s:HOLD"], status=identities.DIFFERENT)
        items = {"s:AKO.A": dict(id="s:AKO.A", symbol="AKO.A")}
        identities.identify(items, book, day=day)
        snap = SimpleNamespace(items=items, issues=book, directory_day=day, dbfile=root / "test.sqlite3")
        batch = b"\n".join(feed_line(**{"0": 'v_us' + code + '="200', "1": name, "2": code + ".N",
                                       "30": day + " 16:00:01", "46": name}) for code, name in names.items())
        with patch.object(screener, "stock_day", return_value=day), \
                patch.object(screener, "sync_events"), patch.object(screener, "Actions") as ledger, \
                patch.object(screener, "screening") as rank:
            ledger.return_value.through = day
            screener.execute(snap, root=root, online=False, progress=str, batches=[batch])
        self.assertEqual(rank.call_args.args[1], {})
        saved = json.loads((root / "closing_quotes" / (day + ".json")).read_text(encoding="utf-8"))
        self.assertEqual(set(saved), {"AKO.A", "NEW.V"})
        for symbol, record in saved.items():
            self.assertEqual(record["securityId"], book["s:" + symbol].sid)
            self.assertEqual(record["volume"], 250000)

    def test_reject_intraday_snapshot_and_recognize_early_close(self):
        early = "2025-07-03"
        for day, stamp, ok in [(DAY, "13:01:00", False), (early, "12:59:59", False),
                               (early, "13:00:00", True)]:
            quote = feed_line(**{"30": day + " " + stamp})
            result = parse_closing_quotes(quote, day, {"ZZ": "ZZ"})
            self.assertEqual("ZZ" in result, ok)

    def test_recheck_only_the_inconsistent_symbol_and_ignore_delayed_preclose(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            requests = []
            def fetch(channel, url, **kwargs):
                requests.append(url)
                return feed_line(**{"30": DAY+" 16:25:00"}), {}
            feed = SimpleNamespace(get=fetch)
            closing = feed_line()+b"\n"+feed_line().replace(b"ZZ", b"YY")
            sync_closing_quotes(root, DAY, ["ZZ", "YY"], feed, str, [closing])
            early = feed_line(**{"30": DAY+" 15:58:00"}).replace(b"ZZ", b"YY")
            q = sync_closing_quotes(root, DAY, ["ZZ", "YY"], feed, str, [early], recheck={"ZZ"})
            self.assertEqual([q[s]["time"][-8:] for s in ("ZZ", "YY")], ["16:25:00", "16:05:00"])
            self.assertEqual(requests, ["https://qt.gtimg.cn/q=usZZ"])


class ActionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def factors(self, prices, baseline=DAY):
        return Actions(self.root).factors("ZZ", DAYS, np.array(prices), np.array(prices), baseline)

    def test_archived_and_live_split_dividend_order(self):
        save_events(self.root, [("ZZ", DAYS[2], "2:1")], [("ZZ", DAYS[1], 1.)])
        existing = self.factors([50., 49., 49., 52.])
        self.assertFalse(existing.issues)
        p, v = existing.arrays(4)
        np.testing.assert_allclose(p, [.98, 1., 1., 1.])
        np.testing.assert_equal(v, 1.)
        self.assertEqual(len(existing.events), 2)
        live = self.factors([100., 98., 49., 52.], DAYS[1])
        p, v = live.arrays(4)
        np.testing.assert_allclose(p, [.49, .5, 1., 1.])
        np.testing.assert_allclose(v, [2, 2, 1, 1])
        self.assertFalse(live.issues)

    def test_cash_and_previous_close_use_the_same_share_basis_at_each_cutoff(self):
        folder = save_events(self.root, [("ZZ", DAYS[2], "2:1")])
        write_csv(folder / "cash_confirmed.csv", "symbol day declared share_basis evidence",
                  [["ZZ", DAYS[1], 2, "after", "issuer"]])
        book = Actions(self.root)
        for n in (2, 3, 4):
            close = np.array([100., 98., 49., 49.])[:n]
            plan = book.factors("ZZ", DAYS[:n], close, close, DAYS[1])
            self.assertFalse(plan.issues)
            np.testing.assert_allclose(close * plan.arrays(n)[0], close[-1])
            self.assertEqual(next(e[-1] for e in plan.events if e[3] == "cash"), 2 if n == 2 else 1)

    def test_cash_subset_uses_actual_later_ratios_and_ignores_future_notices(self):
        folder = save_events(self.root, [("ZZ", DAY, "2:1"), ("ZZ", "2025-06-10", "1:5")])
        write_csv(folder / "split_overrides.csv", "symbol day price_ratio actual_ratio evidence",
                  [["ZZ", DAYS[2], 1.5, 3, "notice"]])
        write_csv(folder / "cash_confirmed.csv", "symbol day declared share_basis evidence",
                  [["ZZ", DAYS[1], 2, "after", "issuer"]])
        close = np.array([100., 98.])
        plan = Actions(self.root).factors("ZZ", DAYS[:2], close, close, DAYS[1])
        self.assertEqual(plan.events, [[1, .98, 1., "cash", DAYS[1], 2.]])

    def test_guard_unverified_events_and_checksum(self):
        folder = save_events(self.root, [], [("ZZ", DAYS[1], 0), ("ZZ", DAYS[2], 55.)])
        plan = self.factors([2., 10., 10., 12.])
        self.assertEqual(len(plan.issues), 3)
        self.assertFalse(plan.events)
        write_csv(folder / "approved_jumps.csv", "symbol day evidence", [["ZZ", DAYS[1], "issuer"]])
        self.assertEqual(len(self.factors([2., 10., 10., 12.]).issues), 2)
        (folder / (EVENT_FILES[0] + ".parquet")).write_bytes(b"broken")
        with self.assertRaises(ValueError):
            Actions(self.root)
        with self.assertRaises(ValueError):
            Factors([[0, 2, .5]], []).arrays(2)

    def test_bounded_segment_not_doubled_by_same_split(self):
        folder = save_events(self.root, [("ZZ", DAYS[3], "1:10")])
        cols = "symbol start_et end_et price_ratio volume_ratio evidence"
        row = ["ZZ", DAYS[1], DAYS[2], 10, .1, "issuer"]
        write_csv(folder / "price_segments.csv", cols, [row])
        plan = self.factors([11., 1., 1., 10.])
        self.assertFalse(plan.issues)
        p, v = plan.arrays(4)
        np.testing.assert_allclose(p, [1, 10, 10, 1])
        np.testing.assert_allclose(v, [1, .1, .1, 1])
        write_csv(folder / "price_segments.csv", cols, [row, row])
        with self.assertRaises(ValueError):
            Actions(self.root)

    def test_prior_issuer_cash_and_adapted_split_correction(self):
        folder = save_events(self.root, [("ZZ", DAY, "2:1")],
                             [("ZZ", DAYS[1], 6), ("XX", DAYS[1], .1), ("ZZ", DAYS[2], .35)])
        write_csv(folder / "event_aliases.csv", "symbol prior until evidence",
                  [["ZZ", "XX", DAYS[2], "exchange"]])
        write_csv(folder / "cash_overrides.csv", "symbol day amount original asof evidence",
                  [["ZZ", DAYS[1], .22, .1, DAYS[2], "ex-date"],
                   ["ZZ", DAYS[2], .21, .2, DAYS[2], "superseded"]])
        write_csv(folder / "review.csv", "symbol day reason severity first_safe_date",
                  [["ZZ", DAYS[1], "old segment", "hold", DAYS[2]],
                   ["ZZ", DAYS[3], "halt information", "warn", ""]])
        book = Actions(self.root)
        self.assertEqual(book.cash["ZZ"], {DAYS[1]: .11, DAYS[2]: .35})
        plan = self.factors([20., 20., 20., 20.])
        self.assertEqual(plan.usable_from, DAYS[2])
        self.assertEqual(len(plan.issues), 1)
        self.assertEqual(len(plan.response()["issues"]), 2)

    def test_split_override_and_superseded_event(self):
        folder = save_events(self.root, [("ZZ", DAYS[1], "1:20"), ("ZZ", DAYS[2], "1:20")])
        write_csv(folder / "event_corrections.csv", "symbol day action evidence",
                  [["ZZ", DAYS[1], "remove", "postponement"]])
        write_csv(folder / "split_overrides.csv", "symbol day price_ratio evidence",
                  [["ZZ", DAYS[2], 20, "notice"]])
        plan = self.factors([1., 1., 19., 18.])
        self.assertEqual(len(plan.events), 1)
        np.testing.assert_allclose(plan.arrays(4)[0], [20, 20, 1, 1])

    def test_inconsistent_or_duplicate_adjustments_fail_closed(self):
        folder = save_events(self.root)
        write_csv(folder / "event_corrections.csv", "symbol day action price_ratio evidence",
                  [["ZZ", DAYS[2], "replace", 2, "already adjusted"]])
        write_csv(folder / "split_overrides.csv", "symbol day price_ratio evidence",
                  [["ZZ", DAYS[2], 2, "manual adjustment"]])
        with self.assertRaisesRegex(ValueError, "订正重复或冲突"):
            Actions(self.root)
        (folder / "event_corrections.csv").unlink()
        write_csv(folder / "price_segments.csv", "symbol start_et end_et price_ratio volume_ratio evidence",
                  [["ZZ", DAYS[0], DAYS[1], 2, .5, "adjusted twice"]])
        with self.assertRaisesRegex(ValueError, "分段"):
            Actions(self.root)
        save_events(self.root, cash=[("ZZ", DAY, 2.), ("ZZ", DAY, 1.)])
        with self.assertRaisesRegex(ValueError, "行动重复"):
            Actions(self.root)

    def test_large_dividend_on_effective_split_day(self):
        folder = save_events(self.root, [], [("ZZ", DAYS[2], 27.)])
        write_csv(folder / "split_overrides.csv", "symbol day price_ratio evidence",
                  [["ZZ", DAYS[2], 2, "exchange"]])
        plan = self.factors([15., 15., 3., 4.])
        self.assertFalse(plan.issues)
        np.testing.assert_allclose(plan.arrays(4)[0], [.2, .2, 1, 1])
        np.testing.assert_allclose(plan.arrays(4)[1], [.5, .5, 1, 1])

    def test_issuer_cash_uses_actual_share_ratio_not_partial_price_correction(self):
        folder = save_events(self.root, [("ZZ", DAYS[3], "2:1")], [("ZZ", DAYS[2], 1)])
        write_csv(folder / "split_overrides.csv", "symbol day price_ratio actual_ratio evidence",
                  [["ZZ", DAYS[2], 1.5, 3, "notice"]])
        write_csv(folder / "cash_confirmed.csv", "symbol day declared share_basis evidence",
                  [["ZZ", DAYS[2], 2, "before", "issuer"]])
        plan = self.factors([10., 10., 12., 12.])
        np.testing.assert_allclose(plan.arrays(4)[0], [1.2, 1.2, 1, 1])
        self.assertEqual(Actions(self.root).cash["ZZ"][DAYS[2]], 3.)
        write_csv(folder / "cash_exclusions.csv", "symbol day reason evidence",
                  [["ZZ", DAYS[2], "conflict", "other"]])
        with self.assertRaises(ValueError):
            Actions(self.root)

    def test_same_day_split_cannot_be_overridden_by_vendor_adj_close_alone(self):
        folder = save_events(self.root, [("ZZ", DAYS[1], "1:2")], [("ZZ", DAYS[1], 4)])
        write_csv(self.root / "table.csv", "symbol source_symbol first_day last_day",
                  [["ZZ", "ZZ", DAYS[0], DAYS[3]]])
        quote = dict(meta=dict(symbol="ZZ", currency="USD", exchangeTimezoneName="America/New_York"),
                     timestamp=[1748871000, 1748957400],
                     events={"dividends": {"x": {"date": 1748957400, "amount": 2}},
                             "splits": {"x": {"date": 1748957400, "numerator": 1, "denominator": 2}}},
                     indicators={"quote": [{"close": [10., 10.]}],
                                 "adjclose": [{"adjclose": [8., 10.]}]})
        save_json(folder / "validation/ZZ.daily.json", quote)
        def check():
            return check_actions(self.root, self.root / "table.csv", start=DAYS[0], end=DAY, save=True)
        self.assertEqual(check()["same_day_split"], 1)
        self.assertEqual(Actions(self.root).cash["ZZ"][DAYS[1]], 4.)
        write_csv(folder / "cash_confirmed.csv", "symbol day declared share_basis evidence",
                  [["ZZ", DAYS[1], 2, "before", "issuer"]])
        self.assertEqual(check()["confirmed_cash"], 1)
        self.assertEqual(Actions(self.root).cash["ZZ"][DAYS[1]], 4.)

    def test_rebased_cash_is_bound_to_the_audited_source(self):
        folder = save_events(self.root, [], [("ZZ", DAYS[1], .4)])
        write_csv(self.root / "table.csv", "symbol source_symbol first_day last_day",
                  [["ZZ", "ZZ", DAYS[0], DAYS[3]]])
        quote = dict(meta=dict(symbol="ZZ", currency="USD", exchangeTimezoneName="America/New_York"),
                     events={"dividends": {"x": {"date": 1748957400, "amount": .401}}})
        write_csv(folder / "cash_rebased.csv", "symbol day reference amount evidence reason",
                  [["ZZ", DAYS[1], .401, .5, "issuer", "spin-off"]])
        path = folder / "validation/ZZ.actions.json"
        save_json(path, quote)
        def check():
            return check_actions(self.root, self.root / "table.csv", start=DAYS[0], end=DAY, save=True)
        self.assertEqual(check()["rebased_cash"], 1)
        self.assertEqual(Actions(self.root).cash["ZZ"][DAYS[1]], .5)
        quote["events"]["dividends"]["x"]["amount"] = .6
        save_json(path, quote)
        with self.assertRaisesRegex(ValueError, "股息基准已变化"):
            check()

    def test_ex_date_not_monthly_time_bucket(self):
        quote = dict(meta=dict(symbol="ZZ", currency="USD", exchangeTimezoneName="America/New_York"),
                     timestamp=[1748871000, 1748957400],
                     events={"dividends": {"bucket": {"date": 1748957400, "amount": .175}}},
                     indicators={"quote": [{"close": [10., 10.]}],
                                 "adjclose": [{"adjclose": [9.825, 10.]}]})
        self.assertEqual(events(quote, "ZZ", DAYS[0], DAY)[0], {DAYS[1]: .175})
        self.assertAlmostEqual(implied_cash(quote)[DAYS[1]], .175)
        with self.assertRaises(ValueError):
            events(quote, "YY", DAYS[0], DAY)

    def test_local_cache_skips_supplier(self):
        save_events(self.root)
        feed = SimpleNamespace(get=lambda *a, **kw: self.fail("重复请求"))
        self.assertEqual(sync_events(self.root, DAY, feed)["through"], DAY)

    def test_pair_with_bad_second_checksum_keeps_live_events(self):
        from daily_sources import Unavailable
        folder = save_events(self.root, [("ZZ", DAYS[1], "1:2")], end=DAYS[2])
        files = {"US/" + key + ".parquet": DAY for key in EVENT_FILES}
        good = b"PAR1incomingPAR1"
        spec = dict(files=files, hashes={file: hashlib.sha256(good).hexdigest() for file in files})
        def fake(label, url, **kwargs):
            if url.endswith("spec.json"):
                return json.dumps(spec).encode(), {}
            return (good if "split" in url else b"PAR1wrongPAR1"), {}
        original = (folder / "events.json").read_bytes()
        with self.assertRaises(Unavailable):
            sync_events(self.root, DAY, SimpleNamespace(get=fake))
        self.assertEqual(original, (folder / "events.json").read_bytes())
        self.assertEqual(Actions(self.root).splits["ZZ"][DAYS[1]], 2.)


if __name__ == "__main__":
    unittest.main()
