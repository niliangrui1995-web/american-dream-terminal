"""Dated Tencent US close and daily-candle contracts. All responses are synthetic."""
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock

import daily_sources as src
from market_sessions import session_close
import quote_identity
import screen_data
from security_master import make_issue


DAY, NEXT = "2026-12-28", "2026-12-29"
ROW = [DAY, "10", "11", "12", "9", "113.000"]


def listing(symbol="CAE", name="CAE Inc - Common Shares", venue="Q"):
    return make_issue("s:" + symbol, dict(name=name, category="equity_candidate", exchange_code=venue),
                      start=DAY)


def packet(code="CAE.OQ", label="Cae Inc", **series):
    fields = [""] * 73
    for index, value in {0: "200", 1: label, 2: code, 3: "11", 5: "10", 6: "113",
                         30: DAY + " 16:00:01", 33: "12", 34: "9", 35: "USD", 36: "113",
                         46: label, 56: "GP"}.items():
        fields[index] = value
    return {**series, "qt": {"us" + code: fields}}


class TencentDaily(unittest.TestCase):
    def setUp(self):
        self.feed = src.Feeds(Event(), ".")
        self.addCleanup(self.feed.close)
        self.issue = listing()

    def receive(self, payload, *, issue=None, raw=True):
        issue = issue or self.issue
        code = src.qq_code(issue.ticker) + "." + src.SUFFIX[issue.exchange_code]
        data = {"code": 0, "data": {"us" + code: payload}}
        self.feed.get = Mock(return_value=(json.dumps(data).encode(), {}))
        return self.feed.kline(issue.ticker, DAY, issue.exchange_code, raw=raw, issue=issue)

    def test_complete_short_legal_name_and_unqualified_common_shares_only(self):
        def match(name, issuer):
            return src.quote_matches(listing(name=name), DAY, "s:CAE", "CAE", "OQ", issuer)
        self.assertTrue(match("CAE Inc - Common Shares", "Cae Inc."))
        self.assertTrue(match("CAE Inc. Common Stock", "CAE Inc"))
        for label in ("CAE", "CAE Ltd", "CAE Inc Class A", "CAE Corp.", "Another Company Inc"):
            self.assertFalse(match(self.issue.name, label), label)
        for name in ("CAE Inc Class B Common Stock", "CAE Inc Warrants",
                     "CAE Inc Preferred Shares", "CAE Inc II Common Shares"):
            self.assertFalse(match(name, "Cae Inc"), name)
        fields = packet()["qt"]["usCAE.OQ"]
        close = datetime.fromisoformat(DAY + " 16:00:00").replace(tzinfo=src.ET)
        for issuer, count in (("Cae Inc", 1), ("", 1), ("Different Corp", 0)):
            fields[46] = issuer
            data = ('v_usCAE="' + "~".join(fields) + '"\n').encode()
            rows, empty = src.parse_quotes(data, close, {"CAE": "s:CAE"}, issues={"s:CAE": self.issue})
            self.assertEqual(len(rows), count)
            self.assertFalse(empty)

    def test_localized_display_needs_independent_english_identity_on_daily_route(self):
        issue = self.issue
        # The old bulk close can carry only a localized display name.
        self.assertTrue(src.quote_matches(issue, DAY, issue.ticker, "CAE", "OQ", "中文显示名"))
        for display, english, ok in (("中文显示名", "Cae Inc", True), ("Cae Inc", "", True),
                                     ("中文显示名", "", False), ("中文显示名", "Unrelated Inc", False)):
            payload = packet(label=display, day=[ROW])
            payload["qt"]["usCAE.OQ"][46] = english
            self.assertEqual(bool(self.receive(payload)), ok)

    def test_legal_punctuation_never_merges_classes_or_units(self):
        issue = listing("AKO.A", "Embotelladora Andina S.A. Common Stock", "N")
        label = "Embotelladora Andina Sa"
        payload = packet("AKO.A.N", label, day=[ROW])
        self.assertEqual(self.receive(payload, issue=issue)[0].ticker, "s:AKO.A")
        for field, value in ((2, "AKO.B.N"), (2, "AKO.N"), (2, "AKO.A.OQ"),
                             (46, label + " Class B"), (1, label + " Warrants")):
            wrong = packet("AKO.A.N", label, day=[ROW])
            wrong["qt"]["usAKO.A.N"][field] = value
            self.assertFalse(self.receive(wrong, issue=issue), (field, value))
        trust = "Empire State Realty OP, L.P. Series 250 Operating Partnership"
        issue = listing("FISK", trust + " Units Representing Limited Partnership Interests", "P")
        self.assertTrue(self.receive(packet("FISK.AM", trust, day=[ROW]), issue=issue))
        self.assertFalse(self.receive(packet("FISK.AM", trust.replace("250", "260"), day=[ROW]), issue=issue))

    def test_conflicting_english_label_vetoes_bar_empty_and_screen_receipt(self):
        trust = "Empire State Realty OP, L.P. Series 250 Operating Partnership"
        fisk = listing("FISK", trust + " Units Representing Limited Partnership Interests", "P")
        andina = listing("AKO.A", "Embotelladora Andina S.A. Common Stock", "N")
        for issue, name, english, valid in (
                (self.issue, "Cae Inc", "Different Corp", False),
                (self.issue, "中文显示名", "Unrelated Inc", False),
                (self.issue, "中文显示名", "", True),
                (self.issue, "Cae Inc", "CAE Inc.", True),
                (fisk, trust, trust.replace("250", "260"), False),
                (fisk, trust, trust, True),
                (andina, "Embotelladora Andina S.A.", "Embotelladora Andina S.A. Class B", False),
                (andina, "中文显示名", "Embotelladora Andina S.A. Class B", False),
                (andina, "Embotelladora Andina Sa", "Embotelladora Andina Sa", True)):
            symbol = issue.ticker[2:]
            code = symbol + "." + src.SUFFIX[issue.exchange_code]
            item = dict(id=issue.ticker, name=issue.name, category=issue.category,
                        securityId=issue.sid, issueStart=issue.start, exchange_code=issue.exchange_code)
            for volume in (0, 113):
                with self.subTest(code=code, name=name, english=english, volume=volume):
                    fields = packet(code, name)["qt"]["us" + code]
                    fields[46] = english
                    if not volume:
                        fields[5] = fields[6] = fields[33] = fields[34] = fields[36] = "0"
                    body = ('v_us' + symbol + '="' + "~".join(fields) + '"\n').encode("gb18030")
                    rejected = set()
                    bars, empty = src.parse_quotes(body, session_close(DAY), {symbol: issue.ticker},
                                                   issues={issue.ticker: issue}, rejected=rejected)
                    self.assertEqual(bool(bars), valid and volume > 0)
                    self.assertEqual(bool(empty), valid and volume == 0)
                    self.assertEqual(bool(rejected), not valid)
                    feed = Mock()
                    feed.get.return_value = body, {}
                    for recheck in (False, True):
                        with TemporaryDirectory() as root:
                            result = screen_data.sync_closing_quotes(
                                Path(root), DAY, {symbol: item}, feed if recheck else None, str,
                                () if recheck else (body,), recheck=(symbol,) if recheck else ())
                        self.assertEqual(bool(result), valid)
                        if valid:
                            self.assertEqual(result[symbol]["securityId"], issue.sid)
                            self.assertFalse({"name", "english", "suffix"} & result[symbol].keys())
                    if issue is fisk:
                        observed = screen_data.parse_closing_quotes(
                            body, DAY, {symbol: symbol}, with_listing=True, with_english=True)[symbol]
                        self.assertEqual(quote_identity.same_print(observed, observed, issue), valid)

    def test_raw_extended_window_once_and_target_only(self):
        adjacent = [NEXT, "19", "20", "21", "18", "111"]
        payload = packet(day=[ROW, adjacent])
        # Quote metadata can be newer. Its price and volume never replace the dated row.
        fields = payload["qt"]["usCAE.OQ"]
        fields[30], fields[3], fields[6], fields[36] = NEXT + " 16:00:01", "20", "111", "111"
        bar, = self.receive(payload)
        self.assertEqual((bar.day, bar.close, bar.volume, bar.source), (DAY, 11, 113, "tencent"))
        self.feed.get.assert_called_once()
        self.assertTrue(self.feed.get.call_args.args[1].endswith(
            f"/kline/kline?param=usCAE.OQ,day,{DAY},{NEXT},2,"))
        self.assertFalse(self.receive(packet(day=[adjacent])))

    def test_regular_route_keeps_its_window_and_never_reads_adjusted_fields(self):
        adjusted = [DAY, "5", "5.5", "6", "4.5", "226"]
        for raw in (True, False):
            self.assertFalse(self.receive(packet(qfqday=[adjusted], hfqday=[adjusted]), raw=raw))
            bar, = self.receive(packet(day=[ROW], qfqday=[adjusted]), raw=raw)
            self.assertEqual((bar.close, bar.volume), (11, 113))
            self.feed.get.assert_called_once()
        self.assertTrue(self.feed.get.call_args.args[1].endswith(
            f"/usfqkline/get?param=usCAE.OQ,day,{DAY},{DAY},1,qfq"))
        data = {"code": 0, "data": {"usNDX": {"day": [ROW], "qt": {"usNDX": ["", "", ".NDX"]}}}}
        self.feed.get = Mock(return_value=(json.dumps(data).encode(), {}))
        self.assertIsNone(self.feed.kline("i:NDX", DAY)[0].volume)
        self.assertTrue(self.feed.get.call_args.args[1].endswith(f"usNDX,day,{DAY},{DAY},1,qfq"))

    def test_stock_ambiguous_or_incomplete_evidence(self):
        for field, value in ((1, "Other Inc"), (2, "CAE.N"), (35, "CAD"),
                             (46, "Unrelated Inc"), (56, "ZS")):
            payload = packet(day=[ROW])
            payload["qt"]["usCAE.OQ"][field] = value
            for raw in (False, True):
                self.assertFalse(self.receive(payload, raw=raw), (raw, field, value))
        for rows in ([ROW, ROW], [ROW, [DAY, 99]], [[DAY, 0, 11, 0, 0, 30]],
                     [ROW[:5] + ["0"]], [ROW[:5] + ["1.5"]], [ROW[:5] + [True]], None):
            self.assertFalse(self.receive(packet(day=rows)), rows)
        for kwargs in (dict(status="hold"), dict(sid=""), dict(start=NEXT)):
            self.assertFalse(self.receive(packet(day=[ROW]), issue=replace(self.issue, **kwargs)))

    def test_rejected_positive_target_is_distinct_from_a_missing_trade(self):
        key = self.issue.ticker
        wrong = packet(day=[ROW])
        wrong["qt"]["usCAE.OQ"][46] = "Unrelated Corp"
        duplicate = packet(day=[ROW, [*ROW[:5], "114"]])
        for raw in (False, True):
            for payload in (wrong, duplicate, packet(day=[[DAY, 0, 11, 0, 0, 30]]),
                            packet(day=[[*ROW[:5], "1.5"]]), {"day": [ROW]}):
                with self.subTest(raw=raw, payload=payload):
                    self.assertEqual(self.receive(payload, raw=raw), [])
                    self.assertEqual(self.feed.rejected_daily, {(key, DAY)})
            for payload in (packet(day=[[NEXT, *ROW[1:]]]), packet(qfqday=[ROW], hfqday=[ROW]),
                            packet(day=[[*ROW[:5], "0"]]), packet(day=[]), packet(day=None)):
                self.assertFalse(self.receive(duplicate, raw=raw))
                self.assertEqual(self.receive(payload, raw=raw), [])
                self.assertFalse(self.feed.rejected_daily)
            self.assertFalse(self.receive(duplicate, raw=raw))
            self.assertEqual(len(self.receive(packet(day=[ROW]), raw=raw)), 1)
            self.assertFalse(self.feed.rejected_daily)
        self.assertFalse(self.receive(duplicate))
        self.assertFalse(self.feed.kline("s:NE.A", NEXT, "Q"))
        self.assertFalse(self.feed.rejected_daily)

    def test_class_v_is_not_a_when_issued_symbol_alias(self):
        issue = listing("MKC.V", "McCormick & Company, Incorporated Common Stock", "N")
        name = "McCormick & Company, Incorporated"
        self.assertTrue(self.receive(packet("MKC.V.N", name, day=[ROW]), issue=issue))
        self.assertFalse(self.receive(packet("MKC.N", name, day=[ROW]), issue=issue))
