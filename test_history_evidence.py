"""Offline checks for the single-symbol, single-session Market History request."""
import json
from threading import Event
import unittest
from unittest.mock import Mock

from daily_sources import Feeds, Unavailable, parse_mh


DAY = "2026-12-29"
KEY = "s:AKO.A"


def observation(**changes):
    row = dict(symbol="AKO.A", timestamp=DAY + "T05:00:00Z", is_gap=False, gap_fill_method=0,
               open=210.0, high=219.3, low=210.0, close=219.3, volume=435.0, trade_count=7)
    return json.dumps(dict(row, **changes)).encode()


class HistoryEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.feed = Feeds(Event(), ".")
        self.addCleanup(self.feed.close)

    def fetch(self, body, *, key=KEY, day=DAY, hours="regular"):
        headers = {"x-hours": hours} if hours else {}
        self.feed.get = Mock(return_value=(body, headers))
        return self.feed.history(key, day)

    def rejected(self, body):
        with self.assertRaises(Unavailable):
            self.fetch(body)
        self.assertEqual(parse_mh(body, KEY, DAY), [])

    def test_original_daily_timestamp_is_new_york_midnight(self):
        for day, clock in (("2026-10-21", "04:00:00Z"), ("2026-11-02", "05:00:00Z"),
                           ("2026-03-09", "04:00:00.000Z"), (DAY, "00:00:00-05:00")):
            with self.subTest(day=day):
                bar, = self.fetch(observation(timestamp=day + "T" + clock), day=day)
                self.assertEqual((bar.day, bar.ticker, bar.volume, bar.source),
                                 (day, KEY, 435, "market_history"))
        for clock in ("00:00:00Z", "04:00:00Z", "05:00:01Z", "05:00:00.0000001Z",
                      "09:30:00-05:00", "16:00:00-05:00", "05:00:00", "25:00:00Z"):
            with self.subTest(clock=clock):
                self.rejected(observation(timestamp=DAY + "T" + clock))
        self.rejected(observation(timestamp="2026-12-30T04:59:59Z"))

    def test_exact_ticker_including_dotted_class_and_when_issued_symbols(self):
        for ticker, other in (("AKO.A", "AKO.B"), ("HVT.A", "HVT"), ("KELYB", "KELYA"),
                              ("TCBS", "TCB"), ("FISK", "OTHER"), ("KBR.V", "KBR"),
                              ("TZIC.V", "TZIC"), ("MKC.V", "MKC")):
            with self.subTest(ticker=ticker):
                key = "s:" + ticker
                bar, = self.fetch(observation(symbol=ticker), key=key)
                self.assertEqual(bar.ticker, key)
                self.assertIn(f"/{ticker}/1d?start={DAY}&end={DAY}", self.feed.get.call_args.args[1])
                with self.assertRaises(Unavailable):
                    self.fetch(observation(symbol=other), key=key)

    def test_only_genuine_absence_returns_an_empty_result(self):
        self.assertEqual(self.fetch(b"", hours=None), [])
        self.assertEqual(self.fetch(b"\n  \n"), [])
        self.assertEqual(self.fetch(observation(is_gap=True, volume=0, trade_count=0)), [])
        self.assertEqual(self.fetch(observation(volume=0, trade_count=0)), [])
        for hours in (None, "extended"):
            with self.assertRaises(Unavailable):
                self.fetch(observation(), hours=hours)
        self.rejected(observation(is_gap=True))
        self.rejected(observation(is_gap=0))
        self.rejected(observation(gap_fill_method=1))
        self.rejected(observation(gap_fill_method=False))
        self.rejected(observation(trade_count=0))
        self.rejected(observation(trade_count=True))

    def test_cannot_pick_one_row_from_a_conflicting_response(self):
        for other in (observation(), observation(volume=434), observation(volume=0, trade_count=0),
                      observation(is_gap=True, volume=0, trade_count=0), observation(high=10),
                      observation(symbol="AKO.B"), observation(timestamp="2026-12-28T05:00:00Z")):
            self.rejected(observation() + b"\n" + other)
        self.rejected(observation().replace(b"{", b'{"symbol":"AKO.B",', 1))

    def test_invalid_values_are_failures_not_an_empty_session(self):
        for body in (b"not json", b"null", b"[]", b"{}", b'{"symbol":"AKO.A"}'):
            self.rejected(body)
        for changes in (dict(volume=True), dict(volume=-1), dict(volume=0.5), dict(volume=None),
                        dict(volume=2**53), dict(open=True, low=1), dict(high=float("inf")),
                        dict(close=float("nan")), dict(low=0), dict(high=100), dict(close=0)):
            with self.subTest(changes=changes):
                self.rejected(observation(**changes))
        # Reject impossible values before floating-point conversion rounds them into range.
        self.rejected(observation().replace(b'"volume": 435.0', b'"volume": 435.00000000000001'))
        self.rejected(observation().replace(b'"high": 219.3', b'"high": 219.2999999999999999'))
