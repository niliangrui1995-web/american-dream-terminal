"""Local scripts must see the same screen freshness check as the web UI."""
from copy import copy
from http.client import HTTPConnection
import json
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import market_cap
from screen_service import ScreenService
import screen_publication
import terminal
import test_screener as fixtures


class ScreenAPITests(unittest.TestCase):
    def setUp(self):
        case = self.case = fixtures.OfflineTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.snapshot.data_dir = case.root / "service"
        self.server = terminal.LocalServer(0, case.snapshot)
        self.addCleanup(self.server.server_close)
        self.server.screen.close()
        self.server.screen = ScreenService(case.root)
        self.addCleanup(self.server.screen.close)
        self.target = case.day
        self.server.updater = SimpleNamespace(status=lambda: dict(day=self.target))
        worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)

    def get(self, code, path="/api/screen"):
        http = HTTPConnection(terminal.HOST, self.server.server_port, timeout=10)
        try:
            http.request("GET", path)
            response = http.getresponse()
            body = json.loads(response.read())
            self.assertEqual(response.status, code)
            if code != 200:
                self.assertNotIn("rows", body)
            return body
        finally:
            http.close()

    def current(self):
        report = self.case.run_case()
        self.assertFalse(self.get(200, "/api/screen/status")["stale"])
        self.assertEqual(self.get(200)["signature"], report["signature"])

    def test_missing_fresh_and_waiting_for_next_close(self):
        self.get(503)
        self.current()
        self.target = "2025-12-31"
        status = self.get(200, "/api/screen/status")
        self.assertTrue(status["waiting"] and status["stale"])
        self.get(409)

    def test_formula_and_republished_result_without_status_poll(self):
        self.current()
        self.case.strategy.write_bytes(self.case.strategy.read_bytes().replace(b">=80", b">=90"))
        self.get(409)
        replaced = self.case.run_case()
        self.assertEqual(self.get(200)["signature"], replaced["signature"])
        journal = screen_publication.journal(self.case.root)
        journal.parent.mkdir(exist_ok=True)
        journal.touch()
        self.get(503)

    def test_replacing_only_the_market_cap_source_marks_the_report_stale(self):
        self.current()
        raw = market_cap.cache_path(self.case.snapshot, self.case.day).with_name("source.json")
        raw.write_bytes(raw.read_bytes().replace(b"10000000000", b"90000000000"))
        self.get(409)

    def test_market_generation_switch_during_encoding(self):
        self.current()
        original = terminal.encode

        def switch(value):
            if isinstance(value, dict) and "rows" in value:
                newer = copy(self.case.snapshot)
                newer.version += 1
                self.server.snapshot = newer
            return original(value)

        with patch.object(terminal, "encode", side_effect=switch):
            self.get(409)
