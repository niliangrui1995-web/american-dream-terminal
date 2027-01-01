"""Low-price closing evidence must agree before writing a bar or publishing a move."""
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
import unittest

import close_preview
from closing_proof import tencent_price_matches
import cloud_once as once
import daily_store as store
import gap_reasons
import market_recovery as recovery
from screen_data import save_json
import test_daily_recovery as history
import test_market_expansion as market
import test_market_recovery as late
import test_price_moves as moves
from test_preview_nasdaq import KEY, DAY, PRIOR, OTHER
from test_preview_rebuild import packet
from test_updates import NEXT


class QuoteScale(unittest.TestCase):
    def test_use_exact_price_to_choose_scale_even_near_one_dollar(self):
        for raw, exact, expected in [
            (.083, .0828, True), (.08, .0828, False), (.083, .0825, True),
            (.0828, .0828, True), (.395, .3955, False), (.396, .3955, True),
            (1.022, 1.0219, True), (1.021, 1.0219, False), (879500.01, 879500, False),
            (.001, .0005, True), (.999, .99949, True), (1, .9995, True),
            (1, .9951, False), (1, 1.0049, True), (1.01, 1.005, True),
            (.01, .005, False), (True, 1, False), (1, float("nan"), False),
            (float("inf"), .1, False), ("0.083", .0828, False), (0, 0, False),
        ]:
            with self.subTest(raw=raw, exact=exact):
                self.assertIs(tencent_price_matches(raw, exact), expected)

    def fixture(self):
        case = late.LateFile()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    @staticmethod
    def independent(case, exact=.0828, quantity=12345):
        f = case.f
        data = history.market_feed(history.quote("AAPL", "Apple Inc.", f"${exact}", str(quantity)), asof=NEXT)
        save_json(f.path.parent / "market_caps/source.json", dict(
            day=NEXT, payload=data.decode(), sha256=hashlib.sha256(data).hexdigest(),
            captured=NEXT + "T23:30:00+00:00", verified=True))

    def test_supplement_requires_exact_independent_price_and_matching_volumes(self):
        case = self.fixture()
        f = case.f
        self.independent(case)
        new = (*market.row("AAPL")[:3], .085, .090, .08, .0828, 12345.)
        case.feed.get.return_value = case.source.pack([market.row("ABR.D"), new]), {}
        f.write_close(price=.083)
        self.assertEqual(case.attempt(), 1)
        self.assertEqual(store.read_rows(f.key, path=f.path), [
            (NEXT, .085, .090, .08, .0828, 12345, "marketparquet")])

    def test_missing_or_contradictory_support_cannot_create_a_bar(self):
        row = store.DailyBar("s:AAPL", NEXT, .085, .090, .08, .0828, 12345, "marketparquet")
        for extension in (True, False):
            for observed, qty, ref, accepted in [
                (.083, 12345, [.0828, 12345], True), (.083, 12345, None, False),
                (.083, 12345, [], False), (.083, 12345, [.0839, 12345], False),
                (.083, 12345, [.0829, 12345], False), (.083, 12345, [.0828, 12346], False),
                (.083, 12344, [.0828, 12345], False), (.08, 12345, [.0828, 12345], False),
                (.0828, 12345, [.0828, 12345], True)
            ]:
                with self.subTest(extension=extension, observed=observed, qty=qty, ref=ref):
                    self.assertIs(recovery._match(row, dict(price=observed, volume=qty),
                                                  ref, extension=extension), accepted)

    def test_new_and_cached_primary_keep_the_receipt_until_all_sources_agree(self):
        for cached in (False, True):
            with self.subTest(cached=cached):
                case = self.fixture()
                f = case.f
                f.write_close(price=.083)
                row = store.DailyBar(f.key, NEXT, .085, .090, .08, .0828, 12345, "marketparquet")
                self.independent(case, .0839)
                self.assertEqual(recovery.save_primary(f.plan(), [row], NEXT, cached=cached), 0)
                self.assertIn((f.key, "history_close"), f.plan().checked)
                self.assertFalse(store.read_rows(f.key, path=f.path))

    def test_gap_classification_checks_price_separately_from_volume(self):
        case = self.fixture()
        f = case.f
        book = f.job.identities
        stamp = int(f.close.timestamp()) + 3600
        for raw, quantity, expected, old in [
            (.083, 12345, "positive", "conflict"), (.083, 12344, "positive", "conflict"),
            (.08, 12345, "conflict", "positive"), (.083, 12343, "conflict", "conflict"),
            (.0828, 12345, "positive", "positive"), (.083, 0, "conflict", "conflict")
        ]:
            with self.subTest(raw=raw, shares=quantity):
                f.write_close(price=raw, volume=quantity)
                with f.db:
                    proof = [book[f.key].sid, stamp, [.0828, 12345]]
                    f.db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,'history_close',?,0)",
                                 (NEXT, f.key, json.dumps(proof)))
                args = f.db, dict(day=NEXT, missingSymbols=[f.key]), book, f.root / "screening"
                self.assertEqual(gap_reasons.from_status(*args), {expected: [f.key]})
                self.assertEqual(gap_reasons.from_status(*args, legacy_cents=True), {old: [f.key]})
                self.assertFalse(store.read_rows(f.key, path=f.path))

    def test_offline_upgrade_only_reclassifies_an_exactly_reproduced_gap(self):
        f = self.fixture().f
        root = f.root / "screening"
        snap = SimpleNamespace(dbfile=f.path, issues=f.job.identities)
        f.write_close(price=.083)
        proof = [snap.issues[f.key].sid, int(f.close.timestamp()) + 3600, [.0828, 12345]]
        with f.db:
            f.db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,'history_close',?,0)",
                         (NEXT, f.key, json.dumps(proof)))
        status = dict(day=NEXT, missingSymbols=[f.key])
        args = f.db, status, snap.issues, root
        latest = dict(status, gapReasons=gap_reasons.from_status(*args))
        old = dict(status, gapReasons=gap_reasons.from_status(*args, legacy_cents=True))
        self.assertNotEqual(latest, old)

        def build(*, report, legacy_cents=False, close=100):
            values = dict(rows={"s:PEER": [close]}, coverage=gap_reasons.coverage(report))
            blob = once.blocks.frame({"bars": once.blocks.pack(once.encode(values))})
            return dict(day=NEXT, digest=once.blocks.digest(blob)), blob, {}

        active = build(report=old)[0]

        def replay(report=latest, close=100):
            preview, blob, _ = build(report=report, close=close)
            return once._same_cent_preview(snap, root, preview, active, blob, report, build)

        self.assertTrue(replay())
        self.assertFalse(replay(close=101))
        self.assertFalse(replay(dict(latest, gapReasons={"pending": [f.key]})))
        self.assertFalse(replay(dict(latest, missingSymbols=[f.key, "s:PEER"])))
        # Losing the old proof cannot authorize a migration.
        with f.db:
            f.db.execute("DELETE FROM checked WHERE source='history_close'")
        self.assertFalse(replay())


class CentReplay(unittest.TestCase):
    def source(self, a, b, x, y):
        case = moves.PriceMoves()
        self.addCleanup(case.doCleanups)
        case.pair(a, b)
        case.evidence(x, y)
        case.market(PRIOR, x, 850)
        case.market(DAY, y, 2500)
        case.publish(volume="2500")
        return case

    def test_cent_disagreement_cannot_reverse_direction_or_invent_a_large_gain(self):
        for a, b, x, y in [(.100, .101, .1049, .101), (.099, .100, .099, .0951),
                           (.01, .01, .005, .0149), (.999, 1, .999, .9951)]:
            with self.subTest(a=a, b=b):
                case = self.source(a, b, x, y)
                status = dict(day=DAY, step=3, stages=[])

                def build(*, report=status, **opts):
                    return close_preview.build(case.f.snap, report, case.pending, case.f.before,
                                               case.now, book=case.book, **opts)

                active, prior, _ = build(legacy_cents=True)
                preview, blob, _ = build()
                old = packet(prior)
                old["preciseMoves"].pop(KEY)
                self.assertEqual(old, packet(blob))
                self.assertEqual(packet(blob)["rows"][KEY], case.raw)
                args = case.f.snap, case.f.home, preview
                self.assertTrue(once._same_cent_preview(*args, active, blob, status, build))
                self.assertFalse(once._same_cent_preview(*args, dict(active, digest="0"*64), blob, status, build))
                self.assertFalse(once._same_cent_preview(*args, active, prior, status, build))

    def test_thousandths_require_the_price_only_checks(self):
        case = self.source(.101, .102, .1014, .1016)
        packet_ = case.read()
        self.assertNotIn(KEY, packet_["preciseMoves"])
        self.assertEqual(packet_["priceMoves"][KEY][5], .197)
        self.assertEqual(packet_["rows"][KEY], case.raw)
        self.assertIn(OTHER, packet_["preciseMoves"])

    def test_tape_and_tencent_receipts_also_veto_a_share_confirmed_comparison(self):
        case = self.source(.1, .1, .1004, .0995)
        before = case.read()
        expected = deepcopy(before)
        self.assertEqual(expected["preciseMoves"].pop(KEY)[5], -.896)
        for day in (PRIOR, DAY):
            for sid in (case.sid, "previous-security"):
                sale = dict(securityId=sid, symbol="EX.A", market="NYSE", line=1,
                            high="0.180000", low="0.090000", close="0.130000", volume="2500.000000")
                case.review(day, cta=dict(day=day, previous={}, regular={KEY: sale}))
                self.assertEqual(case.read(), expected if sid == case.sid else before)
                case.review(day, cta=dict(day=day))
        for stamp, price in ((PRIOR, .135), (DAY, .102)):
            sale = dict(asof=stamp, time=stamp + " 16:00:00", volume=850 if stamp == PRIOR else 2500,
                        source="tencent_us", securityId=case.sid, price=price)
            if stamp == PRIOR:
                save_json(case.f.home / "closing_quotes" / (stamp + ".json"), {KEY[2:]: sale})
            else:
                save_json(case.f.home / "closing_quotes" / (PRIOR + ".json"), {})
                case.pending.quotes[KEY[2:]] = sale
            self.assertEqual(case.read(), expected)
