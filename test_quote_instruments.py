"""Synthetic localized quote labels. No issuer aliases or live responses."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import daily_sources as src
from market_sessions import session_close
import screen_data
from test_tencent_daily import DAY, ROW, listing, packet


class LocalizedInstruments(unittest.TestCase):
    def check(self, name, english, accepted, *, display="示例公司", daily=None, symbol="EXMP", venue="Q"):
        issue = listing(symbol, name, venue)
        key = issue.ticker
        code = symbol + "." + src.SUFFIX[venue]
        item = dict(id=key, name=name, category=issue.category, securityId=issue.sid,
                    issueStart=issue.start, exchange_code=venue)
        body = packet(code, display, day=[ROW])
        fields = body["qt"]["us" + code]
        fields[46] = english
        rows = src.parse_kline({"data": {"us" + code: body}}, key, code, DAY, issue=issue)
        self.assertEqual(bool(rows), accepted if daily is None else daily)
        for volume in (113, 0):
            if not volume:
                fields[5] = fields[6] = fields[33] = fields[34] = fields[36] = "0"
            raw = ('v_us' + symbol + '="' + "~".join(fields) + '";').encode("gb18030")
            reasons = {}
            bars, empty = src.parse_quotes(raw, session_close(DAY), {symbol: key},
                                           issues={key: issue}, refusals=reasons)
            self.assertEqual(bool(bars), accepted and bool(volume))
            self.assertEqual(empty, {key} if accepted and not volume else set())
            self.assertEqual(reasons, {} if accepted else {key: {"name_or_class"}})
            with TemporaryDirectory() as root:
                saved = screen_data.sync_closing_quotes(Path(root), DAY, {symbol: item}, None, str, (raw,))
            self.assertEqual(bool(saved), accepted)
            if accepted:
                self.assertEqual((saved[symbol]["securityId"], saved[symbol]["volume"]), (issue.sid, volume))

    def test_conflicting_complete_instrument_endings(self):
        for ending in ("Warrants", "Wts", "Rights", "Units", "Preferred Stock", "Preference Shares",
                       "Senior Notes", "Bonds", "Debentures"):
            with self.subTest(ending=ending):
                self.check("Example Inc Common Stock", "Example Inc " + ending, False)
        self.check("Example Inc Warrants", "Example Inc Common Stock", False)
        self.check("Example Inc Common Shares", "Example Inc Warrants", False, display="")
        for kind in ("Partner", "Liability Company"):
            name = "Example LP Common Units Representing Limited " + kind + " Interests"
            self.check(name, "Example LP Warrants", False)
            self.check(name, "Example LP", True)

    def test_class_and_series_compare_like_with_like(self):
        for name, remote in (("Class A Common Stock", "Cl B"),
                             ("Class A Common Stock", "Class A-1"),
                             ("Class A-1 Common Stock", "Class A"),
                             ("Class A-1 Common Stock", "Class A Common Stock"),
                             ("Class A-1 Common Stock", "Cl. A-2"),
                             ("Series 250 Preferred Stock", "Ser '260'"),
                             ("Series C Preferred Stock", "Ser D 25")):
            with self.subTest(name=name, remote=remote):
                self.check("Example Inc " + name, "Example Inc " + remote, False)
        self.check("Example Inc Common Stock", "Example Inc Cl B", False, symbol="EXMP.A", venue="N")
        self.check("Example Inc Class A Common Stock", "Example Inc", False, display="示例公司 Class B")
        self.check("Example Inc Class A-1 Common Stock", "Example Inc Class A", False,
                   display="Example Inc Class A")

    def test_omissions_underlying_shares_and_fund_names_are_not_conflicts(self):
        for name, remote in (("Common Stock", "ADR Each Repr 4 Ord Stk GBP0.25"),
                             ("Common Stock", "ADS Each Repr 1 Prf Ser'B'"),
                             ("Common Stock", "Cl B"),
                             ("Class A Common Stock", "Ser B"),
                             ("Series C Preferred Stock", "Pfd Ser C 25"),
                             ("American Depositary Shares each representing 2 Common Shares", "ADS Repr 3 Units"),
                             ("American Depositary Shares representing 3 Series B and 5 Series L Shares",
                              "ADS Ea Repr 3 Ser'B' and 5 Ser'L'"),
                             ("Common Shares", "Bond Trust")):
            with self.subTest(name=name, remote=remote):
                self.check("Example Inc " + name, "Example Inc " + remote, True, daily=False)
        self.check("Example Inc Common Stock", "Example Inc", True)
        self.check("Example Inc Common Stock", "", True, daily=False)
        self.check("Example Preferred Income Fund Common Stock", "Example Preferred Income Fund", True)
        self.check("Example Inc Class A Common Stock", "Example Inc", True, display="示例公司 Class A")
        self.check("Example Inc Class A-1 Common Stock", "Example Inc Cl A-1", True, daily=False)
        self.check("Example Inc Common Shares", "Example Inc", True, display="示例公司")
