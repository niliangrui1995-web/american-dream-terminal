"""Offline contracts for the two fixed hosts, exchange boundaries and cache separation."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch, MagicMock

import intraday as minutes
import quote_feed


class MinuteTests(unittest.TestCase):
    def setUp(self):
        self.feed = minutes.MinuteQuotes()
        self.item = dict(category="equity_candidate", securityId="current-1", id="s:BRK.B")
        self.snap = SimpleNamespace(items={"s:BRK.B": self.item}, version=77)

    def test_half_day_holidays_and_dst(self):
        dec = {d: (o, c) for d, o, c in minutes.schedule("2026-12-24")}
        self.assertNotIn("2026-12-25", dec)
        self.assertNotIn("2026-12-27", dec)
        self.assertNotIn("2027-01-01", dec)
        for day, hours in [("2026-12-24", ("14:30", "18:00")), ("2026-12-28", ("14:30", "21:00")),
                           ("2027-03-15", ("13:30", "20:00"))]:
            self.assertEqual(tuple(datetime.fromtimestamp(ts, timezone.utc).strftime("%H:%M")
                                   for ts in dec[day]), hours)

    def test_only_known_issued_stocks(self):
        with patch.object(minutes, "fetch_chart") as fetch:
            for k in ("s:BAD", "i:SPX", "s:BRK.B?feed=other"):
                self.assertEqual(self.feed.read(self.snap, k, "nasdaq"), (404, None))
            for bad in (dict(securityId=""), dict(identityIssue="待核"), dict(category="warrant"),
                        dict(id="s:NE/A"), dict(id="s:A\n"), dict(id="s:OTHER")):
                self.snap.items["s:BRK.B"] = {**self.item, **bad}
                self.assertEqual(self.feed.read(self.snap, "s:BRK.B", "nasdaq"), (404, None))
            self.snap.items["s:BRK.B"] = self.item
            self.assertEqual(self.feed.read(self.snap, "s:BRK.B", "other"), (404, None))
            fetch.assert_not_called()

    def test_index_minutes_need_catalog_identity_but_never_stock_eligibility(self):
        import decade_indices
        self.assertEqual(set(minutes.INDEX_ALIASES), {"i:" + code for code in decade_indices.SYMBOLS})
        item = dict(category="index", id="i:NDX", symbol="NDX")
        self.assertFalse(quote_feed.eligible(item))
        with patch.object(minutes, "fetch_chart", return_value={"symbol": "^NDX", "rows": []}) as fetch:
            for bad in (None, dict(id="i:SPX"), dict(symbol="SPX"), dict(securityId="a"),
                        dict(category="other"), dict(identityIssue=True)):
                if bad is not None:
                    self.snap.items[item["id"]] = {**item, **bad}
                self.assertEqual(self.feed.read(self.snap, item["id"], "yahoo"), (404, None))
            self.snap.items[item["id"]] = item
            self.assertEqual(self.feed.read(self.snap, item["id"], "nasdaq"), (404, None))
            fetch.assert_not_called()
            status, reply = self.feed.read(self.snap, item["id"], "recent")
            self.assertEqual(status, 200)
            self.assertIsNone(json.loads(reply)["securityId"])
            self.assertEqual(self.feed.read(self.snap, item["id"], "recent"), (status, reply))
            fetch.assert_called_once_with("i:NDX", "recent")

    def test_index_series_check_symbol_type_and_zone_even_with_empty_quotes(self):
        meta = dict(symbol="^GSPC", currency="USD", exchangeTimezoneName="America/New_York",
                    instrumentType="INDEX", dataGranularity="1m")
        raw = dict(meta=meta, timestamp=[1, 2], indicators={"quote": [{"close": [7123.12, None]}]})
        data = {"chart": {"result": [raw]}}
        for key, alias in (("SPX", "GSPC"), ("DJTA", "DJT"), ("DJUA", "DJU"), ("NDX", "NDX")):
            self.assertIn(f"/%5E{alias}?interval=1m&range=5d&includePrePost=false",
                          minutes.url_for("i:" + key, "recent"))
        self.assertEqual(minutes.project(data, "i:SPX", "recent")["rows"], [(1, 7123.12), (2, None)])
        for field, value in (("symbol", "SPY"), ("instrumentType", "EQUITY"), ("currency", "EUR"),
                             ("dataGranularity", "5m"), ("exchangeTimezoneName", "America/Chicago")):
            with patch.dict(meta, {field: value}), self.assertRaises(ValueError):
                minutes.project(data, "i:SPX", "yahoo")
        meta.update(symbol="^VIX", exchangeTimezoneName="America/Chicago")
        self.assertIn("/%5EVIX?interval=1m&range=7d&includePrePost=false", minutes.url_for("i:VIX", "recent"))
        self.assertEqual(len(minutes.project(data, "i:VIX", "recent")["rows"]), 2)
        raw.pop("timestamp")
        raw["indicators"]["quote"] = [{}]
        self.assertEqual(minutes.project(data, "i:VIX", "yahoo"), {"symbol": "^VIX", "rows": []})

    def test_only_an_index_source_miss_is_an_empty_chart(self):
        response = MagicMock()
        response.__enter__.return_value = response
        with patch.object(quote_feed.requests, "get", return_value=response):
            response.status_code = 404
            self.assertEqual(minutes.fetch_chart("i:RVX", "yahoo"), {"symbol": "^RVX", "rows": []})
            with self.assertRaises(ValueError):
                minutes.fetch_chart("s:RVX", "yahoo")
            response.status_code = 429
            with self.assertRaises(ValueError):
                minutes.fetch_chart("i:RVX", "yahoo")

    def test_positive_and_negative_caches_are_separate_by_issue_and_version(self):
        with patch.object(minutes, "fetch_chart", side_effect=[{"rows": []}, ValueError(), {}, {}]) as fetch:
            def read(feed="yahoo"):
                return self.feed.read(self.snap, "s:BRK.B", feed)
            ok = read()
            self.assertEqual(read(), ok)
            self.assertEqual(json.loads(ok[1])["securityId"], "current-1")
            self.assertEqual(read("recent"), (502, None))
            self.assertEqual(read("recent"), (502, None))
            self.item["securityId"] = "current-2"
            self.assertEqual(json.loads(read()[1])["securityId"], "current-2")
            self.snap.version += 1
            self.assertEqual(json.loads(read()[1])["version"], 78)
            self.assertEqual(fetch.call_count, 4)

    def test_expiry_and_parallel_request_guard(self):
        with patch.object(quote_feed.time, "monotonic", return_value=10) as tick:
            def same(*_):
                self.assertEqual(self.feed.read(self.snap, "s:BRK.B", "yahoo"), (429, None))
                return {"symbol": "BRK-B"}
            with patch.object(minutes, "fetch_chart", side_effect=same) as fetch:
                for t in (10, 15, 53, 57):
                    tick.return_value = t
                    self.assertEqual(self.feed.read(self.snap, "s:BRK.B", "yahoo")[0], 200)
                self.assertEqual(fetch.call_count, 2)

    def test_yahoo_class_shares_and_source_metadata(self):
        meta = dict(symbol="BRK-B", currency="USD", exchangeTimezoneName="America/New_York",
                    instrumentType="EQUITY", dataGranularity="1m", regularMarketPrice=505)
        raw = dict(meta=meta, timestamp=[1, 2], indicators={"quote": [{"close": [500, None]}]})
        data = {"chart": {"result": [raw]}}
        out = minutes.project(data, "s:BRK.B", "yahoo")
        self.assertEqual(out["rows"], [(1, 500), (2, None)])
        self.assertEqual(out["regular"], 505)
        self.assertIn("/BRK-B?interval=1m&range=5d&includePrePost=true", minutes.url_for("s:BRK.B", "recent"))
        for field, value in (("symbol", "BRK-A"), ("currency", "EUR"), ("instrumentType", "INDEX"),
                             ("dataGranularity", "1d"), ("exchangeTimezoneName", "UTC")):
            with patch.dict(meta, {field: value}), self.assertRaises(ValueError):
                minutes.project(data, "s:BRK.B", "recent")
        raw["timestamp"].append(3)
        with self.assertRaises(ValueError):
            minutes.project(data, "s:BRK.B", "yahoo")

    def test_nasdaq_price_is_never_interpreted_as_volume(self):
        point = {"x": 1798131540000, "y": 345.53, "z": {"dateTime": "4:59 PM ET"}}
        data = {"data": {"symbol": "AAPL", "chart": [point], "volumeChart": [point]}}
        self.assertEqual(minutes.project(data, "s:AAPL", "nasdaq"),
                         dict(symbol="AAPL", previous=None, rows=[[point["x"], "4:59 PM ET", 345.53]]))
        with self.assertRaises(ValueError):
            minutes.project(data, "s:OTHER", "nasdaq")

    def test_failed_or_oversize_request_never_replaces_a_price(self):
        for status, chunks in [(302, []), (200, [b"["]), (200, [b" " * (quote_feed.MAX_BYTES + 1)]),
                               (200, [b'{"data":null}'])]:
            response = MagicMock()
            response.__enter__.return_value = response
            response.status_code = status
            response.iter_content.return_value = chunks
            with patch.object(quote_feed.requests, "get", return_value=response) as request:
                self.assertEqual(minutes.MinuteQuotes().read(self.snap, "s:BRK.B", "nasdaq"), (502, None))
                self.assertFalse(request.call_args.kwargs["allow_redirects"])
                self.assertEqual(set(request.call_args.kwargs["headers"]), {"User-Agent", "Accept"})


if __name__ == "__main__":
    unittest.main()
