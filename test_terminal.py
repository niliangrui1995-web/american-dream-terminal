r"""Run with .venv\Scripts\python.exe -B -m unittest -v test_terminal."""

from concurrent.futures import ThreadPoolExecutor
import gzip
from http.client import HTTPConnection
import json
import os
import subprocess
from threading import Thread
import unittest
from urllib.parse import urlencode
from unittest.mock import call, patch

import terminal
from read_daily import bars


@unittest.skipUnless(all(file.exists() for file, _ in terminal.FILES.values()), "需要本机历史日线")
class TerminalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = terminal.LocalServer(0, terminal.Snapshot())
        cls.port = cls.server.server_port
        cls.thread = Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.catalog = {item["id"]: item for item in json.loads(cls.server.snapshot.catalog[0])["items"]}

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join(timeout=5)
        cls.server.server_close()

    def request(self, path, status=200, method="GET", headers=None):
        client = HTTPConnection(terminal.HOST, self.port, timeout=6)
        try:
            client.request(method, path, headers=headers or {})
            response = client.getresponse()
            payload = response.read()
            self.assertEqual(response.status, status, (path, payload[:200]))
            if method == "GET":
                self.assertEqual(len(payload), int(response.headers["Content-Length"]))
                if response.headers.get("Content-Encoding") == "gzip":
                    payload = gzip.decompress(payload)
            return payload, response.headers
        finally:
            client.close()

    def test_health_and_page(self):
        self.assertTrue(terminal.already_serving(self.port))
        page, headers = self.request("/")
        self.assertIn("text/html", headers["Content-Type"])
        self.assertEqual(page, (terminal.WEB / "index.html").read_bytes())
        self.assertFalse(self.request("/", method="HEAD")[0])
        self.assertIn(b'src="dream.svg"', page)
        self.assertEqual(self.request("/dream.svg")[1]["Content-Type"], "image/svg+xml")
        for name in ("valuation.js", "market-sync.js", "updates.js", "review.js"):
            self.assertIn(f'src="{name}"'.encode(), page)
            script, headers = self.request("/" + name)
            self.assertIn("javascript", headers["Content-Type"])
            self.assertEqual(script, (terminal.WEB / name).read_bytes())
        css, headers = self.request("/review.css")
        self.assertIn("text/css", headers["Content-Type"])
        self.assertEqual(css, (terminal.WEB / "review.css").read_bytes())

    def test_local_clock_can_resolve_positions_without_sending_them_to_the_server(self):
        page, headers = self.request("/")
        self.assertIn("geolocation=(self)", headers["Permissions-Policy"])
        for name in ("clocks.js", "zone-map.js", "timezones.json"):
            raw, headers = self.request("/" + name)
            self.assertEqual(raw, (terminal.WEB / name).read_bytes())
            if name.endswith(".js"):
                self.assertIn(f'src="{name}"'.encode("ascii"), page)
            else:
                self.assertNotIn(b'src="timezones.json"', page)
                self.assertIn("application/json", headers["Content-Type"])
        raw, headers = self.request("/api/timezone", headers={"CF-Timezone": "Asia/Jakarta"})
        self.assertEqual(json.loads(raw), {"timeZone": None})
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("geolocation=()", headers["Permissions-Policy"])
        self.request("/api/timezone?region=unknown", 400)
        self.request("/api/timezone", 403, headers={"Host": "outside.example"})

    def test_market_cap_api_is_local_and_rejects_query_strings(self):
        sample = dict(day="2025-01-02", version=12, identityRevision="issue", source="Nasdaq",
                      caps={f"s:X{i}": 12345678900 + i for i in range(100)})
        with patch("terminal.market_cap.catalog", return_value=sample) as local, \
                patch("terminal.market_cap.refresh") as fetch:
            raw, headers = self.request("/api/market-caps", headers={"Accept-Encoding":"gzip"})
            self.assertEqual(headers["Content-Encoding"], "gzip")
            self.assertEqual(json.loads(raw), dict(sample, revision=terminal.market_cap.revision(self.server.snapshot)))
            self.request("/api/market-caps?id=i%3ASPX", 400)
            local.assert_called_once_with(self.server.snapshot)
            fetch.assert_not_called()

    def test_catalog(self):
        raw, headers = self.request("/api/instruments", headers={"Accept-Encoding": "br, gzip, deflate"})
        self.assertEqual(headers["Content-Encoding"], "gzip")
        self.assertEqual(raw, self.request("/api/instruments")[0])
        payload = json.loads(raw)
        self.assertGreaterEqual(payload["asof"], max(self.server.snapshot.baseline.values()))
        self.assertEqual(len(payload["items"]), len(self.catalog))
        self.assertGreaterEqual(len(self.catalog), len(self.server.snapshot.original))
        self.assertTrue(sum(key.startswith("i:") for key in self.catalog) >= 5)
        self.assertTrue(all(x["name"] and x["first"] <= x["last"] for x in self.catalog.values()))
        self.assertEqual(self.catalog["s:AAPL"]["exchange"], "Nasdaq")
        self.assertIn("Apple Inc.", self.catalog["s:AAPL"]["name"])
        self.assertEqual(self.catalog["i:SPX"]["name"], "S&P 500")
        for item in self.catalog.values():
            if item["count"] == 1:
                self.assertIsNone(item["prev"])

    def test_intraday_api_is_separate_from_daily_bars(self):
        query = "/api/intraday?id=s:AAPL&feed=nasdaq"
        before = self.request("/api/bars?id=s:AAPL")[0]
        sample = dict(symbol="AAPL", rows=[[1, "9:30 AM ET", 9.8]])
        with patch("intraday.fetch_chart", return_value=sample) as fetch:
            for path in (query + "&feed=yahoo", query + "&other=1", "/api/intraday?id=s:AAPL",
                         "/api/intraday?id=s:AAPL&feed=anything"):
                self.request(path, 400)
            self.request("/api/intraday?id=i:SPX&feed=nasdaq", 404)
            self.request("/api/intraday?id=s:UNLISTED&feed=yahoo", 404)
            fetch.assert_not_called()
            body, headers = self.request(query)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(json.loads(body)["series"], sample)
            self.assertEqual(json.loads(body)["securityId"], self.catalog["s:AAPL"]["securityId"])
            self.assertEqual(self.request(query)[0], body)
            fetch.assert_called_once_with("s:AAPL", "nasdaq")
        self.assertEqual(self.request("/api/bars?id=s:AAPL")[0], before)

    def test_index_intraday_api_does_not_change_daily_data(self):
        query = "/api/intraday?id=i:NDX&feed=yahoo"
        before = self.request("/api/bars?id=i:NDX")[0]
        sample = dict(symbol="^NDX", rows=[[1798727400, 27500.12]])
        with patch("intraday.fetch_chart", return_value=sample) as fetch:
            self.request("/api/intraday?id=i:UNLISTED&feed=yahoo", 404)
            body, headers = self.request(query)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(json.loads(body)["series"], sample)
            self.assertIsNone(json.loads(body)["securityId"])
            fetch.assert_called_once_with("i:NDX", "yahoo")
        self.assertEqual(self.request("/api/bars?id=i:NDX")[0], before)

    def test_valuation_api_checks_listing_and_caches_each_feed_separately(self):
        base = "/api/valuation?id=s:AAPL"
        forecast = base + "&feed=forecast"
        reported = base + "&feed=reported"
        before = self.request("/api/bars?id=s:AAPL")[0]
        estimate = dict(symbol="AAPL", rows=[["Dec 2026", 2.94, 10]])
        actual = dict(symbol="AAPL", rows=[["123", "AAPL.O", "USD", "2026/Q4", "007",
                                           "2026-06-28", "2026-09-26", 2.10, 100, "2026-11-02"]])
        with patch("valuation.fetch_valuation", side_effect=[estimate, actual, estimate]) as fetch:
            self.request(forecast, 403, headers={"Host": "other-host.invalid"})
            for path in (base, base + "&feed=nasdaq", forecast + "&feed=reported",
                         forecast + "&id=s:MSFT", forecast + "&days=7", "/api/valuation?feed=forecast"):
                self.request(path, 400)
            self.request("/api/valuation?id=i:SPX&feed=forecast", 404)
            self.request("/api/valuation?id=s:UNLISTED&feed=reported", 404)
            fetch.assert_not_called()
            saved = {}
            for path, feed, series in ((forecast, "forecast", estimate), (reported, "reported", actual)):
                raw, headers = self.request(path)
                saved[path] = raw
                self.assertEqual(headers["Cache-Control"], "no-store")
                body = json.loads(raw)
                self.assertEqual(body["id"], "s:AAPL")
                self.assertEqual(body["securityId"], self.catalog["s:AAPL"]["securityId"])
                self.assertEqual(body["version"], self.server.snapshot.version)
                self.assertEqual(body["feed"], feed)
                self.assertEqual(body["series"], series)
            for path, raw in saved.items():
                self.assertEqual(self.request(path)[0], raw)
            self.assertEqual(fetch.call_args_list, [call("s:AAPL", "forecast"), call("s:AAPL", "reported")])
            item = self.server.snapshot.items["s:AAPL"]
            with patch.dict(item, identityIssue="待核"):
                self.request(forecast, 404)
            with patch.dict(item, securityId="new-listing"):
                self.assertEqual(json.loads(self.request(forecast)[0])["securityId"], "new-listing")
            self.assertEqual(self.request(forecast)[0], saved[forecast])
            self.assertEqual(fetch.call_count, 3)
        self.assertEqual(self.request("/api/bars?id=s:AAPL")[0], before)

    def check_id(self, key):
        payload, _ = self.request(
            "/api/bars?" + urlencode({"id": key}), headers={"Accept-Encoding": "gzip"}
        )
        actual = json.loads(payload)
        self.assertEqual(actual["id"], key)
        rows = actual["rows"]
        item = self.catalog[key]
        self.assertEqual(len(rows), item["count"])
        self.assertEqual(rows[0][0], item["first"])
        self.assertEqual(rows[-1][0], item["last"])
        self.assertEqual(rows[-1][4], item["close"])
        self.assertEqual(rows[-2][4] if len(rows) > 1 else None, item["prev"])
        self.assertEqual([r[0] for r in rows], sorted({r[0] for r in rows}))
        return rows

    def test_spcx_has_no_pre_ipo_history(self):
        if "s:SPCX" not in self.catalog:
            self.skipTest("当前目录没有 SPCX")
        rows = self.check_id("s:SPCX")
        self.assertGreaterEqual(rows[0][0], "2026-06-12")
        self.assertEqual(bars("SPCX", end="2026-06-11")[1], [])
        if rows[0][0] == "2026-06-12":
            self.assertEqual(round(rows[0][1], 2), 150)
            self.assertEqual(round(rows[0][4], 2), 160.95)
            self.assertGreater(rows[0][5], 0)

    def test_bars_against_originals(self):
        for key in ("s:AAPL", "s:BRK.B", "s:RWT$B", "s:SVA", "i:NDX", "i:RUT", "i:VIX"):
            if key not in self.catalog:
                continue
            rows = self.check_id(key)
            is_index = key.startswith("i:")
            cols, reference = bars(key[2:], index=is_index)
            selected = [
                cols.index(c)
                for c in (
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "source",
                    "review_close" if is_index else "zero_volume",
                )
            ]
            self.assertEqual(
                rows, [[row[1].isoformat(), *(row[k] for k in selected)] for row in reference]
            )
            if is_index:
                self.assertTrue(all(r[5] is None for r in rows))
            if not is_index:
                self.assertTrue(all((r[5] == 0) == r[7] for r in rows))

    def test_sparks_and_parallel_requests(self):
        keys = ["s:AAPL", "s:MSFT", "s:NVDA", "s:RWT$B", "i:SPX", "i:RUI", "i:DJI", "i:NDX"]
        keys = [k for k in keys if k in self.catalog]
        query = urlencode({"ids": ",".join(keys)})
        payload = json.loads(self.request("/api/sparks?" + query)[0])
        with ThreadPoolExecutor(4) as pool:
            for key, rows in zip(keys, pool.map(self.check_id, keys), strict=True):
                self.assertEqual(payload[key], [r[4] for r in rows[-21:]])

    def test_reject_invalid_ids(self):
        for path in (
            "/api/bars",
            "/api/bars?id=",
            "/api/bars?id=s:AAPL&id=s:MSFT",
            "/api/bars?id=s:AAPL,s:MSFT",
            "/api/sparks?ids=" + "s:AAPL," * 257,
        ):
            self.assertIn("error", json.loads(self.request(path, 400)[0]))
        for path in ("/api/bars?id=i:AAPL", "/api/bars?id=s:%27", "/api/sparks?ids=unknown"):
            self.assertIn("error", json.loads(self.request(path, 404)[0]))

    def test_read_actions_and_protect_screening_request(self):
        self.request("/api/actions", 400)
        self.request("/api/actions?id=i:SPX", 404)
        self.request("/api/screen/run", 403, method="POST")
        self.request("/api/screen/status?bogus=1", 400)
        state = json.loads(self.request("/api/screen/status")[0])
        self.assertFalse(state["running"])
        with patch.object(self.server.screen, "request", return_value=True) as run:
            payload = self.request("/api/screen/run", 202, method="POST", headers={
                "Origin": f"http://127.0.0.1:{self.port}", "X-Atlas-Request": "update"})[0]
            self.assertTrue(json.loads(payload)["queued"])
            run.assert_called_once_with(self.server.snapshot, force=True)
        result = json.loads(self.request("/api/actions?id=s:AAPL")[0])
        self.assertEqual(result["id"], "s:AAPL")
        self.assertEqual(result["version"], state["version"])
        for i, price, volume, kind, day, amount in result["events"]:
            self.assertGreater(i, 0)
            self.assertLess(i, self.catalog["s:AAPL"]["count"])
            self.assertGreater(min(price, volume), 0)

    def test_restrict_static_files(self):
        for path in (
            "/../terminal.py",
            "/%2E%2E/data/raw/spec.json",
            "/..%5cterminal.py",
            "/.venv/",
            "/data/secret.csv",
            "/C%3A/boot.ini",
            "/index.html%00.js",
        ):
            self.request(path, 404)
        self.request("/api/health", 403, headers={"Host": "other-host.invalid"})

    @unittest.skipUnless(os.name == "nt", "Windows launcher")
    def test_launcher_reuses_server(self):
        launcher = terminal.ROOT / "启动美股终端.cmd"
        result = subprocess.run(
            [os.environ["COMSPEC"], "/d", "/c", str(launcher), "--no-browser", "--port", str(self.port)],
            capture_output=True,
            timeout=8,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("已在运行".encode(), result.stderr)


if __name__ == "__main__":
    unittest.main()
