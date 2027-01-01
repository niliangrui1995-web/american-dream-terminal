"""Abbreviated labels, field-level rejection receipts and restart isolation."""
from dataclasses import replace
import json
from threading import Event
import unittest
from unittest.mock import Mock

import daily_sources as src
from market_sessions import session_close
from test_close_sequence import quote
import test_rejected_history as recovery
from test_tencent_daily import DAY, ROW, listing, packet
from test_updates import NEXT


class LabelPair(unittest.TestCase):
    def check_both(self, issue, label, english, expected):
        key = issue.ticker
        symbol = key[2:]
        code = symbol + "." + src.SUFFIX[issue.exchange_code]
        body = packet(code, label, day=[ROW])
        fields = body["qt"]["us" + code]
        fields[46] = english
        raw = ('v_us' + symbol + '="' + "~".join(fields) + '";').encode("gb18030")
        rows, empty = src.parse_quotes(raw, session_close(DAY), {symbol: key}, issues={key: issue})
        self.assertEqual(bool(rows), expected)
        self.assertFalse(empty)
        daily = src.parse_kline({"data": {"us" + code: body}}, key, code, DAY, issue=issue)
        self.assertEqual(bool(daily), expected)

    def test_short_name_uses_the_entire_issuer_on_both_routes(self):
        for code, name, display, english in (
                ("PYPL", "PayPal Holdings, Inc. - Common Stock", "Paypal", "Paypal Holdings, Inc."),
                ("WDAY", "Workday, Inc. - Class A Common Stock", "Workday", "Workday, Inc."),
                ("FFIV", "F5, Inc. - Common Stock", "F5", "F5, Inc."),
                ("IBM", "International Business Machines Corporation Common Stock", "IBM",
                 "International Business Machines Corporation"),
                ("RH", "RH Common Stock", "Rh", "Rh"),
                ("AGBK", "AGI Inc Class A Common Shares", "Agi Inc", "Agi Inc"),
                ("GTY", "Getty Realty Corporation Common Stock", "Getty Realty Corp.", "Getty Realty Corporation"),
                ("WIT", "Wipro Limited Common Stock", "Wipro Ltd", "Wipro Ltd"),
                ("MPLX", "MPLX LP Common Units Representing Limited Partner Interests", "Mplx LP", "Mplx LP")):
            with self.subTest(code=code):
                self.check_both(listing(code, name), display, english, True)

    def test_incomplete_contradictory_or_qualified_names_do_not_gain_an_alias(self):
        issue = listing("WDAY", "Workday, Inc. - Class A Common Stock")
        for label, english in (("Workday", ""), ("Workday", "Workday"), ("Work", "Workday Inc"),
                               ("Other", "Workday Inc"), ("Workday", "Workday Inc Class B"),
                               ("Workday", "Workday Inc Series A"), ("Workday", "Workday Inc Warrants"),
                               ("Workday Class B", "Workday Inc"), ("Workday", "Workday Inc Units"),
                               ("Workday", "Workday Inc ADR"), ("Workday", "Workday Inc Preferred")):
            with self.subTest(label=label, english=english):
                self.check_both(issue, label, english, False)
        for name in ("Workday Inc Class B Common Stock", "Workday Inc Class A-1 Common Stock",
                     "Workday Inc ADS", "Workday Inc Subordinated Notes", "Workday Inc Preferred Common Stock"):
            self.check_both(listing("WDAY", name), "Workday", "Workday Inc", False)
        self.check_both(listing("WDAY.A", issue.name), "Workday", "Workday Inc", False)
        for change in (dict(category="preferred"), dict(status="held"), dict(start="2027-01-04")):
            self.check_both(replace(issue, **change), "Workday", "Workday Inc", False)

    def test_valid_label_does_not_override_a_bad_candle_or_inconsistent_size(self):
        issue = listing("PYPL", "PayPal Holdings, Inc. - Common Stock")
        fields = packet("PYPL.OQ", "Paypal")["qt"]["usPYPL.OQ"]
        fields[46] = "Paypal Holdings, Inc."

        def check():
            data = ('v_usPYPL="' + "~".join(fields) + '";').encode()
            return src.parse_quotes(data, session_close(DAY), {"PYPL": issue.ticker}, issues={issue.ticker: issue})

        for i, changed in ((2, "PYPL.N"), (2, "EBAY.OQ"), (5, "8.50"), (35, "EUR"),
                           (36, "114"), (56, "GP-ETF"), (30, "2026-12-24 16:00:00")):
            with self.subTest(index=i):
                original, fields[i] = fields[i], changed
                self.assertEqual(check(), ([], set()))
                fields[i] = original


class RejectionReasons(unittest.TestCase):
    def setUp(self):
        self.case = case = recovery.RejectedHistory()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.f = case.f

    def receive(self, *rows):
        f = self.f
        plan = f.plan(checkpoint=True)
        plan.missing.intersection_update({f.key})
        self.case.feed.get = Mock(return_value=(b"\n".join(rows), {}))
        plan.stocks(self.case.feed, NEXT)
        receipts = f.plan().checked
        self.assertEqual(receipts[f.key, "quote"][0], "mismatch")
        detail, at = receipts[f.key, "quote_rejection"]
        self.assertEqual(at, 0)
        sid, reasons = json.loads(detail)
        self.assertEqual(sid, self.case.sid)
        return reasons

    def test_wrong_metadata_is_diagnostic_and_permits_separately_proven_history(self):
        self.assertEqual(self.receive(quote().replace(b"AAPL.OQ", b"AAPL.N"),
                                      quote().replace(b"Apple Inc.", b"Other Name"),
                                      quote().replace(b"AAPL.OQ", b"BAD.OQ"),
                                      quote().replace(b"~GP~", b"~ETF~")),
                         ["instrument", "market", "name_or_class", "symbol"])
        self.case.verify()
        self.assertEqual(self.case.slot(), (NEXT, self.f.key))
        # An unparseable in-flight line is a veto for this pass. The next
        # run has only the dated rejection flags and two independent sources.
        self.assertFalse(self.f.job.history_matches(self.f.db, self.case.feed, self.f.key, NEXT,
                                                    [self.case.bar], witness=(11, 12345)))
        self.case.feed = src.Feeds(Event(), self.f.feed.cache)
        self.addCleanup(self.case.feed.close)
        self.case.feed.get = Mock(side_effect=AssertionError("unexpected network"))
        self.case.feed.history = Mock(return_value=[self.case.bar])
        self.assertTrue(self.case.fill())
        self.assertNotIn((self.f.key, "quote_rejection"), self.f.plan().checked)

    def test_actual_conflict_survives_restart_and_another_market_reply(self):
        self.assertEqual(self.receive(quote(), quote(volume=12346)), ["price_or_size"])
        self.case.verify()
        self.assertIsNone(self.case.slot())
        self.case.feed.refusals.clear()
        self.assertEqual(self.receive(quote().replace(b"AAPL.OQ", b"AAPL.N")), ["market", "price_or_size"])
        self.assertIsNone(self.case.slot())

    def test_older_receipt_zero_and_unrelated_security_are_distinct(self):
        self.f.write_close(time=NEXT + " 16:00:03")
        self.assertEqual(self.receive(quote()), ["older_print"])
        self.case.feed.refusals.clear()
        self.assertEqual(self.receive(quote(at="16:00:04", volume=0, partial=True)), ["zero_conflict"])
        self.case.verify()
        self.assertIsNone(self.case.slot())
        self.assertIn((self.f.key, "quote_positive"), self.f.plan().checked)
        with self.f.db:
            self.f.db.execute("UPDATE checked SET result=? WHERE source='quote_rejection'",
                              (json.dumps(["retired", ["zero_conflict"]]),))
        self.assertIsNone(self.case.slot())  # The other, same-issue positive remains.
        with self.f.db:
            self.f.db.execute("UPDATE checked SET result='retired' WHERE source='quote_positive'")
        self.assertEqual(self.case.slot(), (NEXT, self.f.key))
