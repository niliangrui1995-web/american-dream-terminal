"""Offline checks for valuation providers. Never hit the network during a release."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import valuation


def result(*rows):
    return dict(success=True, result=dict(data=list(rows)))


def report(**overrides):
    row = dict(ORG_CODE="1", SECUCODE="AAPL.O", SECURITY_CODE="AAPL",
               CURRENCY_ABBR="USD", REPORT_TYPE="2026/FY", DATE_TYPE_CODE="001",
               START_DATE="2025-09-28", REPORT_DATE="2026-09-26", DILUTED_EPS=8.98,
               NOTICE_DATE="2026-11-03", PARENT_HOLDER_NETPROFIT=123)
    return {**row, **overrides}


class ValuationTests(unittest.TestCase):
    def setUp(self):
        self.service = valuation.Valuations()
        self.item = dict(id="s:AAPL", securityId="id1", category="equity_candidate")
        self.snapshot = SimpleNamespace(items={"s:AAPL": self.item}, version=75)

    def read(self, feed="reported"):
        return self.service.read(self.snapshot, "s:AAPL", feed)

    @patch("valuation.get_json")
    def test_reports_and_consensus_have_separate_expiry_and_fixed_endpoints(self, fetch):
        quarterly = dict(fiscalEnd="Sep 2027", consensusEPSForecast=-1, noOfEstimates=4)
        data = dict(symbol="aapl", quarterlyForecast=dict(rows=[quarterly]),
                    yearlyForecast=dict(rows=[dict(quarterly, consensusEPSForecast=150)]))
        fetch.side_effect = [result(report()), dict(data=data), dict(data=data)]
        with patch("quote_feed.time.monotonic", return_value=100) as now:
            past = self.read()
            future = self.read("forecast")
            self.assertEqual(json.loads(past[1])["series"]["rows"], [
                ["1", "AAPL.O", "USD", "2026/FY", "001", "2025-09-28",
                 "2026-09-26", 8.98, 123, "2026-11-03"]])
            self.assertEqual(json.loads(future[1])["series"]["rows"], [["Sep 2027", -1, 4]])
            now.return_value = 3701
            self.assertEqual(self.read(), past)
            self.assertEqual(self.read("forecast")[0], 200)
        self.assertEqual(fetch.call_count, 3)
        url = urlsplit(fetch.call_args_list[0].args[0])
        self.assertEqual((url.scheme, url.netloc), ("https", "datacenter.eastmoney.com"))
        self.assertEqual(parse_qs(url.query)["filter"], ['(SECURITY_CODE="AAPL")'])
        self.assertEqual(fetch.call_args_list[1].args,
                         ("https://api.nasdaq.com/api/analyst/AAPL/earnings-forecast",))
        self.assertTrue(all(c.kwargs["limit"] == 65536 for c in fetch.call_args_list))

    @patch("valuation.get_json")
    def test_financial_statement_fallback_preserves_zero_and_joins_by_period(self, fetch):
        absent = dict(code=9201, result=None, success=False)
        eps = report(REPORT="2026/FY", ITEM_NAME=valuation.EPS, AMOUNT=0)
        profit = dict(eps, ITEM_NAME=valuation.PROFIT, AMOUNT=-100)
        fetch.side_effect = [absent, result(profit, eps), absent, result(eps, eps)]
        self.assertEqual(json.loads(self.read()[1])["series"]["rows"][0][-3:], [0, -100, None])
        self.assertIn("RPT_USF10_FN_INCOME", fetch.call_args.args[0])
        self.snapshot.version += 1
        self.assertEqual(self.read(), (502, None))

    @patch("valuation.get_json")
    def test_berkshire_keeps_equivalent_share_units_for_the_ui(self, fetch):
        fetch.return_value = result(report(SECURITY_CODE="BRK_B", SECUCODE="BRK_B.N",
                                            ORG_CODE="10088434", CURRENCY="USD", BASIC_EPS_CS=46563))
        data = valuation.fetch_valuation("s:BRK.B", "reported")
        self.assertEqual(data["rows"][0][7], 46563)
        self.assertEqual(data["symbol"], "BRK.B")
        self.assertIn("RPT_USF10_FN_IMAININDICATOR", fetch.call_args.args[0])
        self.assertIn("BRK_B", fetch.call_args.args[0])
        fetch.return_value = dict(code=9201, result=None)
        with self.assertRaises(ValueError):
            valuation.fetch_valuation("s:BRK.A", "reported")
        self.assertEqual(fetch.call_count, 2)

    @patch("valuation.get_json")
    def test_reject_unknown_or_inconsistent_sources_and_cache_failures_briefly(self, fetch):
        self.assertEqual(self.read("annual"), (404, None))
        with patch.dict(self.item, identityIssue="pending"):
            self.assertEqual(self.read(), (404, None))
        fetch.assert_not_called()
        bad = [result(report(SECURITY_CODE="MSFT")), result(report(SECUCODE="ABC.O")),
               result(*(report() for _ in range(13))), dict(success=False), result(),
               result(report(DILUTED_EPS=float("nan")))]
        fetch.side_effect = bad + [dict(data=dict(symbol="OTHER", quarterlyForecast=dict(rows=[{}]))),
                                   dict(data=dict(symbol="AAPL", quarterlyForecast=dict(rows=[])))]
        for feed in ["reported"] * len(bad) + ["forecast", "forecast"]:
            self.snapshot.version += 1
            self.assertEqual(self.read(feed), (502, None))
            self.assertEqual(self.read(feed), (502, None))
        self.assertEqual(fetch.call_count, len(bad) + 2)


if __name__ == "__main__":
    unittest.main()
