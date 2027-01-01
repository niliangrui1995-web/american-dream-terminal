"""Offline test suite. No feeds are called and production data is never modified."""

from datetime import datetime, timezone, timedelta
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import duckdb

import daily_sources as src
import daily_store as dbs
from daily_update import DailyUpdater, calendar
from read_daily import bars
import market_snapshot
import terminal

UTC = timezone.utc
BASE = "2026-12-24"
NEXT = "2026-12-28"


def utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def make_bar(key, day, value=11):
    return dbs.DailyBar(
        key, day, value - 1, value + 1, value - 2, value, 12345 if key.startswith("s:") else None, "test"
    )


def fixture(folder):
    folder.mkdir(exist_ok=True)
    (folder / "reports").mkdir()
    (folder / "reports/stocks.csv").write_text(
        "symbol,category,name,exchange_code\nAAPL,equity_candidate,Apple Inc.,Q\n"
        "ABR$D,preferred,Example D,N\n",
        encoding="utf-8",
    )
    (folder / "代码覆盖表.csv").write_text(
        "代码,类型,证券名称\nSPX,指数,S&P 500\nVIX,指数,Volatility\nRUA,指数,Russell\n", encoding="utf-8"
    )
    files = {
        "s": (folder / "美股日线.parquet", "zero_volume"),
        "i": (folder / "指数日线.parquet", "review_close"),
    }
    with duckdb.connect() as con:
        for kind, (file, flag) in files.items():
            index = kind == "i"
            symbols = ["SPX", "VIX", "RUA"] if index else ["AAPL", "ABR$D"]
            vol = "NULL::DOUBLE" if index else "42::DOUBLE"
            con.execute(
                f"""
                COPY (SELECT unnest(?) AS symbol, DATE '2026-12-24' date_et,
                             9::DOUBLE AS open,11::DOUBLE AS high,7::DOUBLE AS low,10::DOUBLE AS close,
                             {vol} AS volume,'fixture' AS source,'test' AS asset_type,
                             'unknown' AS adjustment,false AS {flag})
                TO ? (FORMAT PARQUET)
            """,
                [symbols, str(file)],
            )
    return files


class ListingHistoryTests(unittest.TestCase):
    def test_reused_ticker_and_offering_price_do_not_enter_the_chart(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bars.db"
            with dbs.connect(path, write=True) as con:
                for day in ("2024-05-01", "2026-06-11"):
                    old = make_bar("s:SPCX", day, 135)
                    index = make_bar("i:SPCX", day)
                    self.assertEqual(dbs.append(con, day, [old, index], {"s:SPCX", "i:SPCX"}), 1)
                # Simulate a legacy database written before the rule was added.
                con.execute("""INSERT INTO bars(ticker,day,open,high,low,close,volume,source)
                               VALUES('s:SPCX','2026-06-11',135,135,135,135,0,'test')""")
                day = "2026-06-12"
                self.assertEqual(dbs.append(con, day, [make_bar("s:SPCX", day, 161)], {"s:SPCX"}), 1)
            self.assertEqual([row[0] for row in dbs.read_rows("s:SPCX", path=path)], [day])
            _, changes = dbs.new_closes(path)
            self.assertEqual(changes["s:SPCX"], (1, [(day, 161)], day))
            self.assertEqual(changes["i:SPCX"][0], 2)


class TestCalendar(unittest.TestCase):
    def test_early_close_holidays_and_weekend(self):
        due, day, at = calendar(BASE, utc("2026-12-24T18:29"))
        self.assertFalse(due)
        self.assertEqual(day, "2026-12-23")
        self.assertEqual(at, utc("2026-12-24T18:30"))
        due, day, at = calendar(BASE, utc("2026-12-27T22:00"))
        self.assertEqual(list(due), [BASE])
        self.assertEqual(at, utc("2026-12-28T21:30"))
        self.assertEqual(due[BASE].hour, 18)

    def test_summer_and_winter(self):
        for stamp, local, expected in [
            ("2026-07-06T19:40", "2026-07-06", 20),
            ("2026-12-28T21:29", NEXT, 21),
        ]:
            due, _, at = calendar(local, utc(stamp))
            self.assertFalse(due)
            self.assertEqual(at.hour, expected)
            self.assertEqual(at.minute, 30)
            self.assertIn(local, calendar(local, at)[0])


class FakeFeeds:
    def __init__(self, stop, cache):
        self.stop, self.cache = stop, cache
        self.calls = []
        self.fail = False
        self.blocked = set()
        self.ipo = False

    @property
    def attempts(self):
        return len(self.calls)

    def close(self):
        pass

    def listings(self):
        self.calls.append(("listings",))
        result = (
            {"s:IPO": dict(name="IPO", category="equity_candidate", exchange_code="N")}
            if self.ipo
            else {}
        )
        return "2026-12-31", result

    def stocks(self, day, keys):
        self.calls.append(("stocks", day, set(keys)))
        return [make_bar(k, day) for k in keys if not self.fail or k == "s:AAPL"]

    def quotes(self, keys, close):
        day = close.date().isoformat()
        self.calls.append(("quotes", day, set(keys)))
        if self.fail:
            raise src.Unavailable("offline")
        return [make_bar(k, day) for k in keys], set()

    def cnyes(self, key, day):
        self.calls.append(("cnyes", key, day))
        return [] if self.fail else [make_bar(key, day)]

    def kline(self, key, day, exchange=None):
        self.calls.append(("kline", key, day))
        return [] if self.fail else [make_bar(key, day)]

    def kaggle(self, key, days, latest):
        self.calls.append(("tail", key, set(days)))
        return [] if self.fail else [make_bar(key, d) for d in days]

    def cboe(self, key, closes, latest, etag):
        self.calls.append(("cboe", key, set(closes), etag))
        return [make_bar(key, d) for d in closes], "sample-tag"

    def history(self, key, day):
        self.calls.append(("fallback", key, day))
        return [make_bar(key, day)]


class TestUpdates(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder / "updates/daily.sqlite3"
        files = fixture(self.folder)
        self.enterContext(patch.multiple(market_snapshot, DATA=self.folder, FILES=files))
        self.ss = terminal.Snapshot(self.path)
        self.feed = FakeFeeds(threading.Event(), self.path.parent)
        self.job = self.worker()
        self.now = utc("2026-12-28T21:30")

    def worker(self):
        directory = {
            k: {"exchange_code": "N", "category": r["category"]} for k, r in self.ss.original.items()
        }
        return DailyUpdater(self.ss, self.refresh, feeds=lambda *_: self.feed, directory=directory)

    def refresh(self):
        self.ss = self.ss.refreshed()

    def query(self, sql):
        with dbs.connect(self.path) as con:
            return [tuple(r) for r in con.execute(sql)]

    def test_only_changed_issues_need_trade_queries_even_for_late_fills(self):
        key, other = "s:AAPL", "s:ABR$D"
        latest, flat = "2026-12-29", "2026-12-30"
        with dbs.connect(self.path, write=True) as db:
            dbs.append(db, latest, [make_bar(key, latest, 15), make_bar(other, latest, 40)], {key, other})
        self.refresh()
        earlier = self.ss
        with dbs.connect(self.path, write=True) as db:
            dbs.append(db, flat, [dbs.DailyBar(key, flat, 15, 15, 15, 15, 0, "halt")], {key})
            dbs.append(db, NEXT, [make_bar(key, NEXT, 13), make_bar("i:VIX", NEXT)], {key, "i:VIX"})
        with patch.object(dbs, "traded_closes", wraps=dbs.traded_closes) as read:
            self.refresh()
            self.assertEqual(set(read.call_args.kwargs["keys"]), {key, "i:VIX"})
        self.assertEqual(self.ss.trades[key], [(NEXT, 13, 12), (latest, 15, 14)])
        self.assertEqual(earlier.trades[key], [(BASE, 10, 9), (latest, 15, 14)])
        self.assertEqual(self.ss.trades[other], earlier.trades[other])
        self.assertEqual(self.ss.trades, terminal.Snapshot(self.path).trades)
        self.assertEqual(dbs.traded_closes(self.path, earlier.version, {})[key], [(latest, 15, 14)])
        self.assertEqual(dbs.traded_closes(self.path, self.ss.version, {}, keys=[]), {})

    def test_early_noop_full_update_and_restart(self):
        before = self.ss
        first = before.bars("s:AAPL")[0]
        self.job.run(self.now - timedelta(seconds=1))
        self.assertEqual(self.feed.calls, [])
        self.job.run(self.now)
        self.assertEqual(self.job.status()["added"], 5)
        self.assertEqual(self.job.status()["phase"], "current")
        self.assertEqual(self.ss.version, 5)
        self.assertEqual(self.ss.sparks["s:AAPL"], [10, 11])
        self.assertEqual(before.bars("s:AAPL")[0], first)
        self.assertEqual(self.ss.items["s:AAPL"]["prev"], 10)
        self.assertEqual(self.ss.items["s:AAPL"]["last"], NEXT)
        self.assertEqual(json.loads(self.ss.bars("i:SPX")[0])["rows"][-1][5], None)
        self.feed.calls.clear()
        self.ss = terminal.Snapshot(self.path)
        self.worker().run(self.now + timedelta(minutes=1), force=True)
        self.assertEqual(self.feed.calls, [])
        self.assertEqual(self.query("SELECT count(*) FROM bars"), [(5,)])
        for key in ("i:SPX", "s:AAPL", "s:ABR$D"):
            cols, rows = bars(key[2:], index=key.startswith("i:"), dbfile=self.path, data_dir=self.folder)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[-1][cols.index("source")], "test")
            self.assertEqual(str(rows[-1][1]), NEXT)
            self.assertEqual(len(json.loads(self.ss.bars(key)[0])["rows"]), 2)

    def test_retry_only_gaps_after_partial_write(self):
        self.feed.fail = True
        with self.assertLogs("daily", level="WARNING"):
            self.job.run(self.now)
        self.assertIsNotNone(self.job.status()["retry"])
        self.assertEqual(self.ss.version, 2)
        self.feed.calls.clear()
        self.job.run(self.now + timedelta(seconds=1))
        self.assertFalse(self.feed.calls)
        self.feed.fail = False
        self.worker().run(self.now + timedelta(minutes=21))
        self.assertIn(("quotes", NEXT, {"s:ABR$D"}), self.feed.calls)
        self.assertFalse(any(r[0] == "stocks" or "i:VIX" in r for r in self.feed.calls))
        self.assertEqual(self.ss.version, 5)
        self.assertEqual(self.query("SELECT count(*) FROM bars"), [(5,)])

    def test_catchup_coalescing_and_order(self):
        self.job.run(utc("2026-12-30T22:00"))
        self.assertEqual(self.ss.version, 15)
        self.assertEqual(len([c for c in self.feed.calls if c[0] == "cboe"]), 1)
        self.assertEqual(len([c for c in self.feed.calls if c[0] == "stocks"]), 3)
        self.assertEqual(
            [r[0] for r in json.loads(self.ss.bars("s:AAPL")[0])["rows"]],
            [BASE, NEXT, "2026-12-29", "2026-12-30"],
        )
        self.assertEqual(self.ss.items["s:AAPL"]["count"], 4)
        self.assertEqual(self.ss.items["s:AAPL"]["last"], "2026-12-30")
        self.assertEqual(self.ss.sparks, terminal.Snapshot(self.path).sparks)

    def test_listing_has_no_synthetic_history(self):
        self.feed.ipo = True
        self.job.run(utc("2026-12-29T22:00"))
        self.assertEqual(self.ss.items["s:IPO"]["first"], "2026-12-29")
        self.assertEqual(self.ss.items["s:IPO"]["count"], 1)
        self.assertIsNone(self.ss.items["s:IPO"]["prev"])
        self.assertEqual(self.ss.items["s:IPO"], terminal.Snapshot(self.path).items["s:IPO"])
        self.assertEqual(self.job.status()["stockTotal"], 3)

    def test_baseline_only_missing_last_date(self):
        self.job.covered["s"].remove("s:ABR$D")
        with dbs.connect(self.path, write=True) as con:
            self.assertEqual(self.job.gaps(con, BASE), {"s:ABR$D"})
            self.assertFalse(self.job.gaps(con, "2026-12-23"))

    def test_invalid_duplicate_and_out_of_scope(self):
        allowed = {"s:AAPL", "s:ABR$D"}
        bad = [
            make_bar("s:AAPL", NEXT, 2),
            make_bar("i:SPX", NEXT),
            make_bar("s:ABR$D", BASE),
            make_bar("s:AAPL", NEXT, float("inf")),
            make_bar("s:AAPL", NEXT, 15),
            make_bar("s:AAPL", NEXT, 12),
        ]
        with dbs.connect(self.path, write=True) as con:
            self.assertEqual(dbs.append(con, NEXT, bad, allowed), 0)
            row = make_bar("s:AAPL", NEXT)
            self.assertEqual(dbs.append(con, NEXT, [row, row], allowed), 1)
            self.assertEqual(dbs.append(con, NEXT, [row], {"s:AAPL"}), 0)
        self.assertEqual(self.query("select ticker,day from bars"), [("s:AAPL", NEXT)])

    def test_lock_and_duplicate_click(self):
        with dbs.writer_lock(self.path) as first:
            self.assertTrue(first)
            self.assertFalse(self.job.run(self.now))
            self.assertEqual(self.job.status()["phase"], "busy")
        self.assertTrue(self.job.request())
        self.assertFalse(self.job.request())
        self.assertTrue(self.job.run(self.now, force=True))
        self.assertFalse(self.job.status()["running"])

    def test_status_and_manual_endpoint(self):
        self.job.run(self.now)
        server = terminal.LocalServer(0, self.ss)
        server.updater = self.job
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_port
        path = "/api/update/check"
        headers = {"Origin": f"http://127.0.0.1:{port}", "X-Atlas-Request": "update"}

        def api(method, path, headers=None):
            client = HTTPConnection(terminal.HOST, port, timeout=4)
            try:
                client.request(method, path, headers=headers or {})
                r = client.getresponse()
                return r.status, json.loads(r.read())
            finally:
                client.close()

        try:
            status, reply = api("GET", "/api/update/status")
            self.assertEqual((status, reply["version"], reply["day"]), (200, 5, NEXT))
            self.assertEqual(api("POST", path)[0], 403)
            self.assertEqual(
                api("POST", path, {**headers, "Origin": "https://unrelated.example"})[0], 403
            )
            self.assertEqual(api("POST", path + "?day=2100-12-31", headers)[0], 404)
            self.assertEqual(api("GET", path)[0], 404)
            self.assertEqual(api("POST", path, headers), (202, {"queued": True}))
            self.assertEqual(api("POST", path, headers), (202, {"queued": False}))
        finally:
            server.shutdown()
            thread.join(3)
            server.server_close()


class TestSources(unittest.TestCase):
    def test_history_symbols_preserve_legacy_rights_and_daily_mappings(self):
        import cboe
        from market_symbols import history_symbol, history_url

        self.assertEqual(len(cboe.OHLC), 26)
        self.assertEqual(set(cboe.OHLC), src.CBOE)
        for symbol, vendor in (("NE.A", "NE.WSA"), ("ABC.W", "ABC.WS"), ("ABC.U", "ABC.U"),
                               ("ABC$D", "ABC.PRD"), ("ABC.R", "ABC.RT"), ("BRK.B", "BRK.B")):
            self.assertEqual(src.mh_code("s:" + symbol), vendor)
            self.assertEqual(history_symbol(symbol, legacy_preview=True),
                             symbol if symbol.endswith(".R") else vendor)
        self.assertTrue(history_url("A/B").endswith("/A%2FB/1d"))

    def test_bootstrap_is_independent_and_will_not_overwrite(self):
        from init_data import bootstrap

        class FreshFeed(FakeFeeds):
            def listings(self):
                return BASE, {
                    "s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q")
                }

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            count, n = bootstrap(root, 3, utc("2026-12-27T11:00"), FreshFeed)
            self.assertEqual((count, n), (40, 120))
            with self.assertRaises(FileExistsError):
                bootstrap(root, 3, utc("2026-12-27T11:00"), FreshFeed)
            folder = root / "data"
            files = {
                "s": (folder / "美股日线.parquet", "zero_volume"),
                "i": (folder / "指数日线.parquet", "review_close"),
            }
            with patch.multiple(market_snapshot, DATA=folder, FILES=files):
                ss = terminal.Snapshot(folder / "updates/daily.sqlite3")
                self.assertEqual(ss.items["i:SPX"]["count"], 3)
                self.assertEqual(ss.items["s:AAPL"]["last"], BASE)
                self.assertEqual(len(ss.items), 40)

    def test_no_invalid_prices_in_storage(self):
        self.assertIsNone(src.make_bar("s:A", BASE, 1, 2, 0, 1, 20, "feed"))
        self.assertIsNone(src.make_bar("s:A", BASE, 1, 3, 2, 2, -1, "feed"))
        self.assertIsNone(src.make_bar("s:A", BASE, 1, 2, 1, 2, float("nan"), "feed"))
        self.assertIsNone(src.make_bar("i:VIX", BASE, 1, 2, 1, 2, 100, "feed"))
        self.assertIsNone(src.make_bar("i:VIX", BASE, 0, 2, -1, 2, None, "feed"))
        self.assertIsNotNone(src.make_bar("i:COR1Y", BASE, 0, 2, -1, 2, None, "feed"))

    def test_regular_quote_day_ticker_and_cutoff(self):
        def line(code, date, volume="300"):
            fields = [""] * 37
            for i, x in {
                0: "v_us" + code + '="200',
                2: code + ".OQ",
                3: "3",
                5: "2",
                6: volume,
                30: date,
                33: "4",
                34: "1",
                35: "USD",
                36: volume,
            }.items():
                fields[i] = x
            return "~".join(fields) + '~0~5~9~10~"\n'

        body = (
            line("AAPL", BASE + " 13:00:21")
            + line("MSFT", BASE + " 12:59:59")
            + line("META", "2026-12-23 16:00:00")
            + line("BAD", BASE + " 13:00:00")
            + line("X", BASE + " 13:00:00").replace("X.OQ", "Y.OQ")
        ).encode()
        bars, _ = src.parse_quotes(
            body, utc("2026-12-24T18:00"), {k: "s:" + k for k in ["AAPL", "MSFT", "META", "X"]}
        )
        self.assertEqual(len(bars), 1)
        self.assertEqual(
            (bars[0].ticker, bars[0].open, bars[0].close, bars[0].volume), ("s:AAPL", 2, 3, 300)
        )

    def test_wrong_day_wrong_identifier_and_missing_fields(self):
        data = {"data": {"usNDX": {"day": [[BASE, 1, 3, 4, 1, 800]], "qt": {"usNDX": ["", "", ".NDX"]}}}}
        self.assertEqual(src.parse_kline(data, "i:NDX", "NDX", BASE)[0].close, 3)
        self.assertIsNone(src.parse_kline(data, "i:NDX", "NDX", BASE)[0].volume)
        self.assertFalse(src.parse_kline(data, "i:NDX", "NDX", NEXT))
        data["data"]["usNDX"]["qt"]["usNDX"] = ["", "", ".SPX"]
        self.assertFalse(src.parse_kline(data, "i:NDX", "NDX", BASE))
        d = {"data": dict(s="ok", t=[utc("2026-12-24").timestamp()], o=[1], c=[3], h=[4], l=[1])}
        self.assertEqual(src.parse_cnyes(d, "i:SPX", BASE)[0].day, BASE)
        self.assertFalse(src.parse_cnyes(d, "i:SPX", NEXT))

    def test_missing_dates_and_synthetic_gaps(self):
        raw = "no-header-tail\n2026-12-24T00:00:00+0000,10,12,8,11,10,500\n"
        self.assertEqual(src.parse_index_tail(raw.encode(), "i:RUA", {BASE})[0].close, 11)
        self.assertFalse(src.parse_index_tail(raw.encode(), "i:RUA", {NEXT}))
        cboe = ["DATE,OPEN,HIGH,LOW,CLOSE", "12/24/2026,1,3,1,2", "12/23/2026,1,2,3,4"]
        self.assertEqual(src.parse_cboe(iter(cboe), "i:VIX", {BASE})[0].close, 2)
        self.assertFalse(src.parse_cboe(iter(cboe), "i:VIX", {NEXT}))
        example = dict(
            symbol="NEW.WS",
            is_gap=False,
            timestamp=BASE + "T05:00:00Z",
            open=9,
            high=11,
            low=9,
            close=10,
            volume=120,
        )
        self.assertEqual(src.parse_mh(json.dumps(example), "s:NEW.W", BASE)[0].volume, 120)
        self.assertFalse(src.parse_mh(json.dumps(example), "s:NEW.W", NEXT))
        example["is_gap"] = True
        self.assertFalse(src.parse_mh(json.dumps(example), "s:NEW.W", BASE))

    def test_market_file_identity_and_preferred_symbols(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "session.parquet"
            with duckdb.connect() as db:
                db.execute(
                    """COPY (SELECT 'ABR.D' AS symbol,DATE '2026-12-24' AS date,
                              'Stock' asset_type, 6 AS open, 9 AS high, 6 AS low, 7 AS close, 170 AS volume)
                              TO ? (FORMAT PARQUET)""",
                    [str(path)],
                )
            self.assertEqual(src.market_file(path, BASE, {"s:ABR$D"})[0].ticker, "s:ABR$D")
            self.assertFalse(src.market_file(path, BASE, {"s:ABR"}))
            with self.assertRaises(ValueError):
                src.market_file(path, NEXT, {"s:ABR$D"})


if __name__ == "__main__":
    unittest.main()
