"""Exercise the RSS transport and the dated halt check without contacting a vendor."""
from io import BytesIO
from threading import Event
import unittest
from unittest.mock import patch

import requests

from daily_sources import Feeds, Unavailable
import daily_store as store
import session_evidence as evidence
import test_session_evidence as cases


class HaltTransportTests(unittest.TestCase):
    def feed(self, body):
        client = Feeds(Event(), ".")
        self.addCleanup(client.close)
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/rss+xml"
        response.raw = BytesIO(body)
        # Stub only HTTP. In particular, exercise the real Feeds.get guard.
        self.enterContext(patch.object(client.client, "get", return_value=response))
        return client

    def test_both_rss_queries_reach_the_exchange_parser(self):
        for deleted in (False, True):
            for prefix in (b"", b"\xef\xbb\xbf", b'<?xml version="1.0"?>\r\n',
                           b'<?xml version="1.0"?>\n<?xml-stylesheet type="text/xsl" href="style.xsl"?>\n'):
                with self.subTest(deleted=deleted, prefix=prefix):
                    body = prefix + cases.rss(deleted=deleted)
                    response = self.feed(body).halt_feed(cases.NEXT, deletions=deleted)
                    self.assertEqual(response, body)
                    records = evidence.parse_halts(response, cases.NEXT, cases.NOW.timestamp(), deletions=deleted)
                    self.assertEqual(records["s:AAPL"]["code"], "D" if deleted else "T12")

    def test_html_and_oversized_documents_are_rejected_before_parsing(self):
        for body in (b"  <html>temporary error</html>", b"\xef\xbb\xbf<!DOCTYPE html><html/>",
                     b'<?xml version="1.0"?>\n<html/>', b"<rss-error/>", b"<rss>" + b"x"*1_048_576):
            with self.subTest(prefix=body[:24]), self.assertRaises(Unavailable):
                self.feed(body).halt_feed(cases.NEXT)
        with self.assertRaises(Unavailable):
            self.feed(cases.rss()).get("ordinary", "https://example.invalid")

    def test_transport_does_not_accept_stale_untrusted_or_unsafe_halt_evidence(self):
        for body in (cases.rss().replace(b"13:34:59", b"00:00:01"),
                     cases.rss().replace(b"NASDAQTrader.com", b"other"),
                     cases.rss().replace(b"<channel>", b"<!ENTITY unsafe 'x'><channel>")):
            response = self.feed(body).halt_feed(cases.NEXT)
            with self.assertRaises(ValueError):
                evidence.parse_halts(response, cases.NEXT, cases.NOW.timestamp(), deletions=False)

    def test_live_adapter_can_confirm_a_missing_session_without_fabricating_a_bar(self):
        fixture = cases.GapTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        evidence.reconcile(fixture.plan, self.feed(cases.rss()))
        self.assertEqual(fixture.plan.halted, {fixture.key})
        self.assertEqual(store.read_rows(fixture.key, path=fixture.path), [])
