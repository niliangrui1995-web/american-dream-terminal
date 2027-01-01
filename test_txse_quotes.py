"""Offline contracts for dated Tencent quotes on the Texas Stock Exchange."""
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import closing_proof
import daily_sources as src
import market_cap
from market_sessions import session_close
import screen_data
from security_master import make_issue
import session_evidence
import tencent_caps


OLD, DAY, NEXT = "2026-12-30", "2026-12-31", "2027-01-04"
KEY, ENGLISH = "s:DDS", "Dillard'S, Inc."


def listing(key=KEY, name="Dillard's, Inc. Common Stock", venue="F", category="equity_candidate"):
    return make_issue(key, dict(name=name, category=category, exchange_code=venue), start="2026-12-24")


def fields(key=KEY, suffix="AM", day=DAY, english=ENGLISH, label="中文显示名"):
    row = [""] * 73
    for index, value in {0: "200", 1: label, 2: src.qq_code(key) + "." + suffix,
                         3: "11", 5: "10", 6: "113", 30: day + " 16:00:01", 33: "12",
                         34: "9", 35: "USD", 36: "113", 46: english, 56: "GP"}.items():
        row[index] = value
    return row


def line(row, key=KEY):
    return ('v_us' + src.qq_code(key) + '="' + "~".join(row) + '";\n').encode("gb18030")


def history(row, day=DAY):
    name = "us" + row[2]
    return {"code": 0, "data": {name: {"day": [[day, "10", "11", "12", "9", "113"]],
                                       "qt": {name: row}}}}


class TxseQuotes(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.issue = listing()
        self.book = {KEY: self.issue}
        self.client = src.Feeds(Event(), self.root)
        self.addCleanup(self.client.close)
        self.client.get = Mock(side_effect=AssertionError("unexpected HTTP request"))
        self.owner = SimpleNamespace(data_root=self.root, identity_day=DAY, universe={"s": {KEY}})

    def parse(self, row, issue=None, day=DAY):
        issue = issue or self.issue
        key = issue.ticker
        return src.parse_quotes(line(row, key), session_close(day), {src.qq_code(key): key},
                                issues={key: issue})

    def archive(self, row, issue=None):
        issue = issue or self.issue
        item = dict(id=KEY, name=issue.name, category=issue.category, securityId=issue.sid,
                    issueStart=issue.start, exchange_code=issue.exchange_code)
        return screen_data.sync_closing_quotes(self.root / "screening", DAY, {"DDS": item},
                                               None, str, (line(row),))

    def test_dated_suffix_is_neither_a_global_alias_nor_an_exchange_transfer(self):
        for day, expected, wrong in ((OLD, "N", "AM"), (DAY, "AM", "N"), (NEXT, "AM", "N")):
            with self.subTest(day=day):
                bars, empty = self.parse(fields(day=day, suffix=expected), day=day)
                self.assertEqual([(b.ticker, b.day, b.close, b.volume) for b in bars], [(KEY, day, 11, 113)])
                self.assertFalse(empty)
                self.assertEqual(self.parse(fields(day=day, suffix=wrong), day=day), ([], set()))
        self.assertTrue(self.parse(fields(day=OLD, suffix="N", english=""), day=OLD)[0])
        self.assertEqual(self.parse(fields(day=OLD)), ([], set()))
        for market in ("Q", "N"):
            self.assertEqual(self.parse(fields(), listing(venue=market)), ([], set()))
        self.assertTrue(self.parse(fields(), listing(venue="A"))[0])
        self.assertEqual(self.issue.exchange_code, "F")

    def test_english_issuer_must_identify_the_actual_common_stock_or_unit(self):
        for symbol, issuer, description in (
                ("DDS", ENGLISH, "Common Stock"),
                ("ET", "Energy Transfer LP", "Common Units"),
                ("SUN", "Sunoco LP", "Common Units representing limited partner interests"),
                ("SUNC", "SunocoCorp LLC", "Common Units, representing limited liability company interests")):
            key = "s:" + symbol
            issue = listing(key, issuer + " " + description)
            with self.subTest(symbol=symbol):
                self.assertTrue(self.parse(fields(key, english=issuer), issue)[0])
                self.assertTrue(self.parse(fields(key, english=issuer, label=issuer), issue)[0])
                self.assertEqual(self.parse(fields(key, english=issuer + " Preferred"), issue), ([], set()))
        for issue, row in (
                (listing(category="preferred"), fields()), (listing(category="other"), fields()),
                (listing(name="Dillard's Inc. Class A Common Stock"), fields()),
                (listing(name="Dillard's Inc. Class B Common Stock"), fields()),
                (replace(self.issue, status="待核实"), fields()), (replace(self.issue, sid=""), fields()),
                (replace(self.issue, start=NEXT), fields()), (self.issue, fields(english="")),
                (self.issue, fields(english="Dillard's")), (self.issue, fields(english="Dillard's Trust")),
                (self.issue, fields(english=ENGLISH + " Class A")), (self.issue, fields(label="Another Company"))):
            with self.subTest(issue=issue, english=row[46], label=row[1]):
                self.assertEqual(self.parse(row, issue), ([], set()))
                self.assertFalse(src.parse_kline(history(row), KEY, row[2], DAY, issue=issue))

    def test_raw_and_regular_daily_requests_validate_the_same_dated_listing(self):
        for day, suffix in ((OLD, "N"), (DAY, "AM")):
            for raw in (False, True):
                with self.subTest(day=day, raw=raw):
                    body = history(fields(day=day, suffix=suffix), day)
                    self.client.get = Mock(return_value=(json.dumps(body).encode(), {}))
                    bars = self.client.kline(KEY, day, "F", issue=self.issue, raw=raw)
                    self.assertEqual([(b.day, b.close, b.volume) for b in bars], [(day, 11, 113)])
                    self.assertIn("param=usDDS." + suffix + ",day," + day + ",", self.client.get.call_args.args[1])
        for row in (fields(suffix="N"), fields(english=""), fields(english="Dillard's Capital Trust I")):
            self.assertFalse(src.parse_kline(history(row), KEY, row[2], DAY, issue=self.issue))
        self.assertFalse(src.parse_kline(history(fields(), OLD), KEY, "DDS.AM", DAY, issue=self.issue))

    def test_an_empty_quote_needs_the_same_dated_identity_as_a_trade(self):
        for row, accepted in ((fields(), True), (fields(suffix="N"), False),
                              (fields(english=""), False), (fields(english="Dillard's Preferred"), False)):
            row[5] = row[6] = row[33] = row[34] = row[36] = "0"
            with self.subTest(code=row[2], english=row[46]):
                self.assertEqual(self.parse(row), ([], {KEY} if accepted else set()))
        self.client.get = Mock(return_value=(line(fields()), {}))
        bars, empty = self.client.quotes(self.book, session_close(DAY))
        self.assertEqual([(b.ticker, b.volume) for b in bars], [(KEY, 113)])
        self.assertFalse(empty)
        self.assertFalse(self.client.rejected_quotes)

    def test_session_replays_both_labels_and_rejects_conflicting_or_ambiguous_prints(self):
        self.client.closing_batches = [line(fields())]
        prints, conflicts = session_evidence.recovery_prints(self.owner, self.client, DAY, self.book, {KEY})
        self.assertFalse(conflicts)
        self.assertEqual(prints[KEY]["securityId"], self.issue.sid)
        self.assertEqual((prints[KEY]["price"], prints[KEY]["volume"]), (11, 113))
        other = fields()
        other[3] = "10.95"
        self.client.closing_batches.append(line(other))
        prints, conflicts = session_evidence.recovery_prints(self.owner, self.client, DAY, self.book, {KEY})
        self.assertFalse(prints)
        self.assertEqual(conflicts, {KEY})
        duplicate = {k: listing(k) for k in ("s:CFR$B", "s:CFR-B")}
        with self.assertRaises(ValueError):
            self.client.quotes(duplicate, session_close(DAY))
        self.client.get.assert_not_called()

    def test_archive_preserves_the_sid_without_rebinding_a_reused_code(self):
        records = self.archive(fields())
        self.assertIn("DDS", records)
        record = records["DDS"]
        self.assertEqual(record["securityId"], self.issue.sid)
        self.assertFalse({"english", "name", "suffix"} & record.keys())
        root = self.root / "screening"
        self.assertEqual(session_evidence.dated_prints(root, DAY, self.book, {KEY}), {KEY: record})
        changed = {KEY: replace(self.issue, sid="reissued")}
        self.assertFalse(session_evidence.dated_prints(root, DAY, changed, {KEY}))

    def test_unmatched_closing_print_cannot_be_archived(self):
        for row in (fields(suffix="N"), fields(english=""), fields(day=OLD),
                    fields(english="Dillard's Capital Trust I")):
            self.assertFalse(self.archive(row))
        self.assertFalse(self.archive(fields(), listing(category="preferred")))

    def test_a_refused_am_quote_still_vetoes_the_same_session(self):
        bad = fields(english="Dillard's Capital Trust I")
        self.client.get = Mock(return_value=(line(bad), {}))
        self.assertEqual(self.client.quotes(self.book, session_close(DAY)), ([], set()))
        self.assertIn(KEY, self.client.rejected_quotes)
        self.assertTrue(session_evidence.refused_prints(self.client, KEY, self.issue, DAY))
        prints, vetoes = session_evidence.recovery_prints(self.owner, self.client, DAY, self.book, {KEY},
                                                          daily_ranges={})
        self.assertFalse(prints)
        self.assertEqual(vetoes, {KEY})

    def test_market_cap_requires_the_dated_venue_issuer_and_same_price_basis(self):
        snapshot = SimpleNamespace(issues=self.book)
        candidates = {KEY: dict(name=self.issue.name, securityId=self.issue.sid)}

        def values(day, suffix, *, english=ENGLISH, close=11):
            row = fields(suffix=suffix, day=day, english=english)
            row[3], row[45], row[53], row[62] = "11.00", "11.00000", "11.00000", "100000000"
            mapping = tencent_caps.listings(snapshot, day, candidates)
            quotes = tencent_caps._parse([line(row)], mapping, day)
            now = session_close(day) + timedelta(minutes=1)
            return tencent_caps.verified(quotes, mapping, day, candidates, {KEY: (close, 113)},
                                         market_cap._same_listing, now)

        for day, suffix, wrong in ((OLD, "N", "AM"), (DAY, "AM", "N")):
            with self.subTest(day=day):
                self.assertEqual(values(day, suffix), {KEY: 1_100_000_000})
                self.assertFalse(values(day, wrong))
                self.assertFalse(values(day, suffix, english="Another Corp."))
                self.assertFalse(values(day, suffix, close=12))
        candidates[KEY]["securityId"] = "reissued"
        self.assertFalse(values(DAY, "AM"))

    def test_volume_range_proof_preserves_the_historical_market_and_both_price_legs(self):
        initial, later = [10, 12, 9, 11, 100], [10, 12, 8.9, 11, 113]

        def valid(day, suffix, **patch):
            data = dict(version=1, seq=1, ticker=KEY, day=day, securityId=self.issue.sid,
                        market="F", original=initial, late=later, reference=later)
            data.update(patch)
            evidence = dict(time=day + " 16:00:01", exchange=suffix, source="marketparquet", range=data)
            return closing_proof.valid_range(json.dumps(evidence), 1, KEY, day, self.issue, initial, 113)

        for day, suffix, wrong in ((OLD, "N", "AM"), (DAY, "AM", "N")):
            with self.subTest(day=day):
                self.assertTrue(valid(day, suffix))
                self.assertFalse(valid(day, wrong))
                self.assertFalse(valid(day, suffix, market="A"))
                self.assertFalse(valid(day, suffix, securityId="other"))
                self.assertFalse(valid(day, suffix, reference=[10, 12, 8.9, 11, 112]))
                self.assertFalse(valid(day, suffix, late=initial, reference=initial))
