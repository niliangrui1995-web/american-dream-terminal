"""Offline full-session halt and raw candle checks. The exchange is never contacted."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import close_review
from daily_sources import Feeds, Unavailable
import daily_store as store
from daily_update import DailyUpdater, SessionPlan
from market_sessions import session_close
from market_snapshot import Snapshot
import point_in_time
import screen_data
import security_master as ids
import session_evidence as evidence
from test_updates import BASE, NEXT, fixture, utc
from test_volume_review import observation

NOW = utc("2026-12-29T13:35")


def rss(*, deleted=False, symbol="AAPL", **overrides):
    fields = dict(IssueSymbol=symbol, IssueName="Apple Inc.", HaltDate="12/24/2026",
                  HaltTime="16:50:00  .000", ReasonCode="T12", Market="NASDAQ",
                  ResumptionDate="", ResumptionTradeTime="", ResumptionQuoteTime="")
    if deleted:
        fields.pop("Market")
        fields.update(ReasonCode="D", Mkt="Q", ResumptionDate="12/28/2026",
                      ResumptionTradeTime="00:00:01", ResumptionQuoteTime="00:00:01")
    fields.update(overrides)
    values = "".join(f"<ndaq:{k}>{v}</ndaq:{k}>" for k, v in fields.items())
    return ('<rss xmlns:ndaq="http://www.nasdaqtrader.com/"><channel>'
            '<title>NASDAQTrader.com</title><description>NASDAQ Trade Halts</description>'
            '<pubDate>Tue, 29 Dec 2026 13:34:59 GMT</pubDate><ndaq:numItems>1</ndaq:numItems>'
            f'<item><title>{symbol}</title>{values}</item></channel></rss>').encode()


class ExchangeTests(unittest.TestCase):
    def parse(self, body, deleted=False):
        return evidence.parse_halts(body, NEXT, NOW.timestamp(), deletions=deleted)

    def test_accept_confirmed_continuing_halt_and_early_deletion_only(self):
        self.assertEqual(self.parse(rss())["s:AAPL"]["code"], "T12")
        self.assertEqual(self.parse(rss(deleted=True), True)["s:AAPL"]["code"], "D")
        self.assertFalse(self.parse(rss(deleted=True)))
        self.assertFalse(self.parse(rss(), True))
        for fields in [dict(HaltDate="12/28/2026", HaltTime="09:30:00"),
                       dict(HaltDate="12/29/2026"), dict(ResumptionTradeTime="11:43:00"),
                       dict(ResumptionQuoteTime="09:00:00"), dict(ResumptionDate="12/28/2026"),
                       dict(Market="NYSE"), dict(ReasonCode="T3"), dict(HaltTime="25:20:10")]:
            self.assertFalse(self.parse(rss(**fields)), fields)
        for fields in [dict(ResumptionDate="12/24/2026"), dict(Mkt="N"),
                       dict(ResumptionTradeTime="10:00:00"), dict(HaltDate="12/28/2026")]:
            self.assertFalse(self.parse(rss(deleted=True, **fields), True), fields)

    def test_reject_malformed_ambiguous_and_stale_feeds(self):
        data = rss()
        for change in [data.replace(b"numItems>1", b"numItems>2"),
                       data.replace(b"13:34:59", b"00:00:01"),
                       data.replace(b"29 Dec", b"30 Dec"), data.replace(b"29 Dec", b"24 Dec"),
                       data.replace(b"NASDAQTrader.com", b"Unknown"),
                       b"<!DOCTYPE root>" + data, b"x" * 1_048_577]:
            with self.assertRaises(ValueError):
                self.parse(change)
        second = data[data.index(b"<item>"):data.index(b"</item>")+7]
        self.assertFalse(self.parse(data.replace(second, second+second).replace(b"numItems>1", b"numItems>2")))
        self.assertFalse(self.parse(data.replace(b"<ndaq:ResumptionDate></ndaq:ResumptionDate>", b"")))

    def test_short_name_needs_matching_issuer_and_class(self):
        self.assertTrue(evidence.same_issuer("Example Holdings Ltd. Class A", "Example Hldgs Cl A Sh"))
        self.assertFalse(evidence.same_issuer("Example Holdings Ltd.", "Example Mining Ltd."))
        self.assertFalse(evidence.same_issuer("Example Holdings Class A", "Example Hldgs Cl B"))
        self.assertTrue(evidence.same_issuer("O'Brien & King Corporation - Common Stock", "O’Brien and King Corp."))
        self.assertFalse(evidence.same_issuer("Bank of Marin Bancorp", "Bank of the James Financial Group"))
        self.assertFalse(evidence.same_issuer("First National Bank of Marin", "First National Bank of Oakland"))
        self.assertFalse(evidence.same_issuer("Example Holdings Class A", "Example Holdings"))

    def test_bounded_official_requests_only(self):
        http = Mock()
        http.get.return_value = (rss(), {})
        Feeds.halt_feed(http, NEXT)
        self.assertEqual(http.get.call_args.args[1], "https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts")
        Feeds.halt_feed(http, NEXT, deletions=True)
        self.assertTrue(http.get.call_args.args[1].endswith("&resumedate=12282026"))
        self.assertGreaterEqual(http.get.call_args.kwargs["delay"], 60)


class GapTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        fixture(self.root)
        self.path = self.root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(self.path, write=True))
        self.key = "s:AAPL"
        names = {self.key: dict(name="Apple Inc.", exchange_code="Q", category="equity_candidate"),
                 "s:ABR$D": dict(name="Example D", exchange_code="N", category="preferred")}
        ids.observe(self.path, BASE, names)
        self.book = ids.observe(self.path, NEXT, names)
        self.snap = Snapshot(self.path, data_dir=self.root)
        self.owner = DailyUpdater(self.snap, lambda: None)
        self.plan = self.new_plan()
        for source in ("quote", "daily"):
            self.plan.record([self.key], source, "absent", 1800)
        self.feed = Mock(closing_batches=[], blocked=set())
        self.feed.halt_feed.return_value = rss()
        self.bar = store.DailyBar(self.key, NEXT, 11, 11, 11, 11, 113, "tencent")
        self.feed.kline.return_value = [self.bar]
        self.prices = self.enterContext(patch.object(evidence.market_cap, "cached_closes", return_value={}))
        self.now = self.enterContext(patch.object(evidence.clock, "time", return_value=NOW.timestamp()))

    def new_plan(self):
        return SessionPlan(self.owner, self.db, NEXT, session_close(NEXT), NOW,
                           None, checkpoint=True, finalizing=True)

    def quote(self, **changes):
        record = dict(asof=NEXT, time=NEXT+" 16:02:00", price=11, volume=113,
                      source="tencent_us", securityId=self.book[self.key].sid)
        screen_data.save_json(self.root / "screening/closing_quotes" / (NEXT + ".json"),
                              {"AAPL": dict(record, **changes)})

    def test_halt_clears_membership_gap_but_inserts_no_candle(self):
        snap = SimpleNamespace(directory_day=NEXT, dbfile=self.path, issues=self.book)
        pool = {"AAPL": dict(id=self.key, securityId=self.book[self.key].sid, last=BASE)}
        self.assertEqual(point_in_time.check_membership(snap, NEXT, pool, preview=True), 1)
        evidence.reconcile(self.plan, self.feed)
        self.assertEqual(point_in_time.check_membership(snap, NEXT, pool), 0)
        self.assertEqual(self.plan.halted, {self.key})
        self.assertFalse(self.new_plan().priority_gap(self.key))
        self.assertNotIn(self.key, self.new_plan().want("daily"))
        self.assertEqual(store.read_rows(self.key, path=self.path), [])
        self.assertFalse(evidence.confirmed(self.db, BASE, self.book))
        self.assertIsNone(self.owner.next_fallback(self.db, int(NOW.timestamp()), {NEXT: None}))
        self.owner.review_day(self.db, NEXT, 4, {}, int(NOW.timestamp()), False, None, self.feed)
        self.assertEqual(close_review.read(self.db, NEXT)["empty"], [self.key])
        self.owner.report(self.db, NEXT, utc("2026-12-29T21:30"), NOW, 1, schedule={NEXT: None})
        state = self.owner.status()
        self.assertEqual(state["haltedSymbols"], [self.key])
        self.assertNotIn(self.key, state["missingSymbols"] + state["emptySymbols"])
        for change in (dict(sid="new"), dict(start=NEXT), dict(status="unconfirmed"), dict(exchange_code="N")):
            other = replace(self.book[self.key], **change)
            self.assertFalse(evidence.confirmed(self.db, NEXT, {self.key: other}))

    def test_no_immediate_repeat_across_restart_and_no_redownload_of_confirmed_files(self):
        self.feed.halt_feed.return_value = rss(symbol="BETA")
        evidence.reconcile(self.plan, self.feed)
        evidence.reconcile(self.new_plan(), self.feed)
        self.assertEqual(self.feed.halt_feed.call_count, 1)
        self.now.return_value += 62
        evidence.reconcile(self.new_plan(), self.feed)
        self.assertTrue(self.feed.halt_feed.call_args.kwargs["deletions"])
        self.now.return_value += 100
        evidence.reconcile(self.new_plan(), self.feed)
        self.assertEqual(self.feed.halt_feed.call_count, 2)

    def test_halt_proof_cannot_cross_issuers_with_same_prefix_or_symbol(self):
        self.feed.halt_feed.return_value = rss(IssueName="Apple Inc. Overseas Holdings")
        evidence.reconcile(self.plan, self.feed)
        self.assertFalse(self.plan.halted)
        self.assertFalse(evidence.confirmed(self.db, NEXT, self.book))
        self.assertTrue(self.new_plan().priority_gap(self.key))

    def test_previously_saved_proof_rechecked_against_dated_issuer(self):
        evidence.reconcile(self.plan, self.feed)
        self.assertTrue(evidence.confirmed(self.db, NEXT, self.book))
        for name, expected in (("Apple, Incorporated - Common Stock", True),
                               ("Apple Inc. Overseas Holdings", False)):
            renamed = replace(self.book[self.key], name=name)
            self.assertEqual(bool(evidence.confirmed(self.db, NEXT, {self.key: renamed})), expected)

    def test_outage_and_positive_volume_keep_the_gap(self):
        self.feed.halt_feed.side_effect = Unavailable()
        evidence.reconcile(self.plan, self.feed)
        self.assertFalse(self.plan.halted)
        self.now.return_value += 120
        self.feed.halt_feed.side_effect = None
        evidence.reconcile(self.plan, self.feed)
        self.assertTrue(self.plan.halted)
        self.quote()
        evidence.reconcile(self.new_plan(), self.feed)
        self.assertFalse(evidence.confirmed(self.db, NEXT, self.book))
        self.feed.kline.assert_not_called()

    def test_only_exact_volume_and_same_issue_can_fill_a_missing_session(self):
        self.prices.return_value = {self.key: (11., 113)}
        for change in (dict(securityId="other"), dict(price=10), dict(volume=112),
                       dict(asof=BASE), dict(time=NEXT+" 15:59:59")):
            self.quote(**change)
            evidence.reconcile(self.plan, self.feed)
        self.feed.kline.assert_not_called()
        self.quote()
        evidence.reconcile(self.plan, self.feed)
        evidence.reconcile(self.new_plan(), self.feed)
        self.feed.kline.assert_called_once_with(self.key, NEXT, "Q", raw=True)
        self.assertEqual(self.plan.added, 1)
        self.assertEqual(store.read_rows(self.key, path=self.path), [(NEXT, 11, 11, 11, 11, 113, "tencent")])

    def test_wrong_or_incomplete_candles_cannot_fill_or_confirm_halts(self):
        self.prices.return_value = {self.key: (11., 113)}
        self.quote()
        for rows in ([], [self.bar]*2, [replace(self.bar, volume=112)], [replace(self.bar, ticker="s:NEW")],
                     [replace(self.bar, source="adjusted")], [replace(self.bar, day=BASE)],
                     [replace(self.bar, close=10)], [replace(self.bar, high=10)]):
            self.feed.kline.return_value = rows
            self.plan.checked.pop((self.key, "raw"), None)
            evidence.reconcile(self.plan, self.feed)
            self.assertEqual(self.plan.added, 0)
            self.assertFalse(self.plan.halted)
        self.assertEqual(self.feed.kline.call_count, 8)

    def test_registry_changed_during_request_stops_write(self):
        with patch.object(ids, "stamp", side_effect=[1, 2]), self.assertRaisesRegex(ValueError, "证券身份"):
            evidence.reconcile(self.plan, self.feed)
        self.assertFalse(evidence.confirmed(self.db, NEXT, self.book))

    def test_later_conflicting_print_or_wrong_exchange_vetoes_raw_candle(self):
        self.prices.return_value = {self.key: (11., 113)}
        self.quote()
        for data in (observation(114), observation(113, **{"2": "AAPL.N"}),
                     observation(113, **{"3": "10.9"})):
            self.feed.closing_batches = [data]
            evidence.reconcile(self.plan, self.feed)
        self.feed.kline.assert_not_called()
        self.assertEqual(self.plan.added, 0)
