"""A verified previous print can inform the quote card, never the official price basis."""
from copy import deepcopy
import json
import unittest

import official_moves
import test_previous_closes as previous
from price_basis import QuoteBasis
from test_preview_pairs import DAY, FIRST, KEY, PRIOR
from test_preview_rebuild import packet
from test_screen_data import save_events


class OfficialMovesTests(unittest.TestCase):
    def setUp(self):
        self.p = p = previous.PreviousCloseTests()
        self.addCleanup(p.doCleanups)
        p.setUp()
        self.f = p.f
        self.status = p.c.status
        self.now = p.c.now
        self.expected = {KEY: [p.sid, PRIOR, 11., "paired_close", DAY, 12., "tencent_close"]}
        p.advance()

    def formal(self, **events):
        save_events(self.f.screen, end=DAY, **events)
        self.basis = QuoteBasis(self.f.screen)
        self.quotes = self.basis.quotes(self.f.snap)

    def moves(self, **status):
        return official_moves.collect(self.f.snap, self.basis, dict(self.status, **status),
                                      self.quotes, now=self.now)

    def test_rechecks_same_pair_after_rollover_without_changing_chart_ledger_or_quote(self):
        # Synthetic prior print of 11, with 133 / 134 shares. Today's real bar closed at 12.
        self.assertEqual(packet(self.p.c.build()[1])["isolatedMoves"][KEY], self.expected[KEY])
        self.formal()
        raw = self.f.snap.bars(KEY)[0]
        quote = deepcopy(self.quotes)
        ledger = self.basis.ledger(self.f.snap, KEY)
        self.assertEqual(quote["quotes"][KEY], [DAY, 12., None, None, "比较区间含缺失日线，涨跌待核"])
        self.assertEqual(ledger["pair"], quote["quotes"][KEY])
        self.assertEqual(self.moves(), self.expected)
        published = official_moves.display(self.f.snap, self.basis, self.status, self.quotes, now=self.now)
        self.assertEqual(published, dict(quote, officialMoves=self.expected))
        self.assertEqual(self.f.snap.bars(KEY)[0], raw)
        self.assertEqual(self.f.snap.items[KEY]["missingTradeDays"], [PRIOR])
        self.assertEqual(self.basis.ledger(self.f.snap, KEY), ledger)
        self.assertEqual(self.quotes, quote)

    def test_prior_batch_still_in_place_while_market_cap_fallback_is_active(self):
        # Same verified source in both slots, with no current Nasdaq source.
        self.p.rolled.unlink()
        self.p.write()
        self.p.write(pending=True)
        self.formal()
        self.assertEqual(self.moves(), self.expected)
        self.assertNotIn("officialMoves", self.quotes)
        self.quotes["quotes"][KEY][4] = "身份待核"
        self.assertEqual(self.moves(), {})

    def test_original_batch_trade_and_identity_proof_cannot_be_skipped(self):
        self.formal()
        self.assertEqual(self.moves(), self.expected)
        self.p.trade(price=10.)
        self.assertEqual(self.moves(), {})
        self.p.trade()
        self.p.receipt(stamp=self.p.stamp - 1)
        self.assertEqual(self.moves(), {})
        self.p.receipt(sid="other")
        self.assertEqual(self.moves(), {})
        self.p.receipt()
        self.assertEqual(self.moves(), self.expected)
        self.p.rolled.unlink()
        self.assertEqual(self.moves(), {})

    def test_only_explicit_size_dispute_with_the_exact_historical_receipt_is_safe(self):
        self.formal()
        self.p.checked("daily", "absent")
        self.p.checked("quote", "mismatch")
        self.p.checked("quote_rejection", json.dumps([self.p.sid, ["price_or_size"]]))
        self.assertEqual(self.moves(), {})
        self.p.checked("quote_difference", json.dumps([self.p.sid, ["archive_volume"]]))
        self.assertEqual(self.moves(), {})
        self.p.checked("history_exact", json.dumps(self.p.receipt()))
        self.assertEqual(self.moves(), self.expected)
        self.p.checked("quote_difference", json.dumps([self.p.sid, ["archive_close"]]))
        self.assertEqual(self.moves(), {})

    def test_never_borrow_a_price_or_use_a_different_snapshot(self):
        self.formal()
        for field in ("emptySymbols", "haltedSymbols", "missingSymbols", "identityHolds"):
            with self.subTest(field=field):
                self.assertEqual(self.moves(**{field: [KEY]}), {})
        for field in ("conflicts", "priorCloseOnly", "zeroPending"):
            with self.subTest(field=field):
                self.assertEqual(self.moves(review={field: [KEY]}), {})
        self.assertEqual(self.moves(day=PRIOR), {})
        self.assertEqual(self.moves(step=4), {})
        key = self.f.snap.items[KEY]
        for name, value in (("securityId", "other"), ("identityIssue", "hold"), ("last", PRIOR),
                            ("missingTradeDays", [FIRST]), ("priorCloseDays", [PRIOR]), ("close", 10.)):
            with self.subTest(name=name):
                old, key[name] = key[name], value
                self.assertEqual(self.moves(), {})
                key[name] = old
        original = deepcopy(self.quotes)
        for pair in ([DAY, 14., None, None, ""], [PRIOR, 12., None, None, ""], [DAY, 12., 8., 8., ""]):
            self.quotes["quotes"][KEY] = pair
            self.assertEqual(self.moves(), {})
        self.quotes = original
        for field in ("version", "priorRevision", "revision", "identityRevision", "through"):
            old, self.quotes[field] = self.quotes[field], "wrong"
            self.assertEqual(self.moves(), {})
            self.quotes[field] = old
        self.assertEqual(self.moves(), self.expected)

    def test_actions_objections_and_late_real_candle_revoke_the_independent_comparison(self):
        for day in (PRIOR, DAY):
            for kind, value in (("splits", "2:1"), ("cash", .2)):
                with self.subTest(day=day, kind=kind):
                    self.formal(**{kind: [(KEY[2:], day, value)]})
                    self.assertEqual(self.moves(), {})
        self.formal()
        self.assertEqual(self.moves(), self.expected)
        self.p.c.review(DAY, conflicts={KEY: "成交量不符"}, conflictIds={KEY: self.p.sid},
                        conflictFields={KEY: ["v"]})
        self.assertEqual(self.moves(), {})
        self.p.c.review(DAY)
        self.assertEqual(self.moves(), self.expected)
        # Even a stale caller still holding yesterday's gap list must stop using this path.
        with self.f.db as db:
            db.execute("INSERT INTO bars (ticker,day,open,high,low,close,volume,source) "
                       "VALUES (?,?,11,11,11,11,134,'tencent')", (KEY, PRIOR))
        self.assertEqual(self.moves(), {})
        self.f.reload()
        self.formal()
        self.assertNotIn("missingTradeDays", self.f.snap.items[KEY])
        self.assertEqual(self.moves(), {})
