"""Synthetic screenings at disputed and numerically exact boundaries."""
from decimal import Decimal
from datetime import timedelta
import os
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

import close_review
import cloud_once
from corporate_actions import Actions
import daily_store as store
from market_sessions import sessions
import point_in_time as history
from price_basis import checked_plan
import screen_data
import screen_inputs
import screener
import tdx_engine
from test_support import start_case
import test_close_review as fixtures
from test_screen_data import save_events
import verify_rules
import verify_screen


class DatedEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.staged = start_case(self, fixtures.StagedScreen())
        self.case = self.staged.case
        self.snap = self.staged.snap
        self.root = self.staged.root
        self.ready(self.case.day)
        self.formula("REF(C,1)>180;")

    def ready(self, day):
        self.staged.day = self.snap.directory_day = day
        self.staged.stage(4, market="ready")
        path = self.root / "sources/events.json"
        screen_data.save_json(path, dict(screen_data.read_json(path), finalCheck=day))

    def formula(self, text, *, strict=True):
        self.case.strategy.write_text(text, encoding="utf-8")
        screen_data.save_json(self.root / "strategy.json", dict(history=2, requireAll=strict))

    def evidence(self, day, **extra):
        with store.connect(self.snap.dbfile, write=True) as db:
            close_review.save(db, day, dict(step=4, market="ready", **extra))

    def advance(self):
        day = next(d for d, _ in sessions(self.staged.day, 2025) if d > self.staged.day)
        bars = []
        for key, item in self.snap.items.items():
            price = item["close"] + .01
            item.update(close=price, last=day, count=item["count"] + 1)
            bars.append(store.DailyBar(key, day, price, price+1, price-1, price, 4000, "test"))
        with store.connect(self.snap.dbfile, write=True) as db:
            store.append(db, day, bars, set(self.snap.items))
            self.snap.version = db.execute("SELECT max(seq) FROM bars").fetchone()[0]
        save_events(self.root, cash=[("ZZXA", self.case.days[10], 2.)], end=day)
        self.case.save_caps(day)
        self.ready(day)

    def signature(self):
        return screen_inputs.fingerprint(self.snap, self.root, self.case.src)

    def result(self):
        report = self.case.run_case()
        self.assertFalse(report["preliminary"])
        self.assertEqual(report["audit"]["checked"], 12)
        return report

    def test_yesterday_survives_rollover_and_resolution_invalidates_screen(self):
        day = self.case.day
        self.evidence(day, conflicts={"s:ZZXC": "日文件与本地收盘价不符"})
        self.assertEqual(self.result()["rows"][2]["status"], "review")
        self.advance()
        report = self.result()
        row = report["rows"][2]
        self.assertEqual(row["status"], "review")
        self.assertIsNone(row["values"][-1])
        self.assertTrue(row["historyRisk"])
        self.assertIn(day, " ".join(row["issues"]))
        self.evidence(day, conflicts={})
        self.assertNotEqual(self.signature(), report["signature"])
        self.assertEqual(self.result()["rows"][2]["status"], "pass")

    def test_online_close_fetches_caps_before_the_first_screen_and_promotes_the_same_pool_at_final(self):
        from screen_service import ScreenService
        caps = screener.market_cap
        day = self.case.day
        self.case.save_caps(day, 4_999_999_999, amounts={"s:ZZXA": 5_000_000_000, "s:ZZXB": 5_300_000_000})
        file = caps.cache_path(self.snap, day)
        raw = file.with_name("source.json")
        batch = screen_data.read_json(raw)["payload"].encode()
        raw.unlink()
        file.unlink()
        self.snap.refreshed = lambda: self.snap
        self.formula("R:=EXTDATA_USER(3,0)/10; R>=90;")
        steps = []

        def updater(snapshot, refresh, *, after_close, prepare_closes):
            def run(now):
                self.staged.stage(step, market="ready")
                refresh()
                prepare_closes()
                steps.append(("caps", len(caps.screen_data_source(snapshot, day)[0])))
                after_close(())
                return True
            return SimpleNamespace(run=run, status=lambda: {"day": day}, close=lambda: None,
                                   checkpoint={"day": day, "step": step})

        self.enterContext(patch.object(cloud_once, "DATA", self.root))
        self.enterContext(patch.object(cloud_once, "DailyUpdater", side_effect=updater))
        self.enterContext(patch.object(cloud_once, "ScreenService", side_effect=lambda _: ScreenService(self.root)))
        self.enterContext(patch.object(screener.Feeds, "get", return_value=(self.staged.manifest(), {})))
        request = self.enterContext(patch.object(caps, "_download", return_value=batch))
        for step, minutes in [(1, 31), (3, 540), (4, 990)]:
            moment = caps.session_close(day) + timedelta(minutes=minutes)
            timer = SimpleNamespace(time=moment.timestamp, gmtime=time.gmtime, strftime=time.strftime)
            with patch.object(caps, "_now", return_value=moment), patch.object(screener, "time", timer):
                _, status, screen = cloud_once.update_once(self.snap, moment)
            result = screen.result
            steps.append(("pool", result["total"]))
            self.assertEqual(result["step"], step)
            self.assertEqual(result["preliminary"], step < 4)
            self.assertEqual(day in status["pendingReviews"], step < 4)
            self.assertEqual([(r["symbol"], r["rps50"], r["status"]) for r in result["rows"]],
                             [("ZZXA", 0., "fail"), ("ZZXB", 100., "pass")])
            self.assertEqual(result["samples"], {"50": 2, "120": 2, "250": 2})
        request.assert_called_once()
        self.assertEqual(steps, [("caps", 4), ("pool", 2)] * 3)
        self.assertTrue(history.archived(self.root, result))

    def test_daily_cloud_run_rebuilds_the_universe_before_ranking_and_reuses_only_same_batch(self):
        from screen_service import ScreenService
        self.formula("R:=EXTDATA_USER(3,0)/10; R>=90;")
        first = self.case.day
        progress = {}
        def screen():
            day = self.snap.directory_day
            stamp = history.end_of(day) - 100
            timer = SimpleNamespace(time=lambda: stamp, gmtime=time.gmtime, strftime=time.strftime)
            with patch.object(cloud_once, "ScreenService", side_effect=lambda _: ScreenService(self.root)), \
                    patch.object(screener, "time", timer):
                return cloud_once.screen_once(self.snap, day, stamp, progress, offline=True).result

        self.case.save_caps(first, 4_999_999_999, amounts={"s:ZZXA": 5_000_000_000, "s:ZZXB": 6_000_000_000})
        old = screen()
        self.assertEqual([(r["symbol"], r["rps50"], r["status"]) for r in old["rows"]],
                         [("ZZXA", 0., "fail"), ("ZZXB", 100., "pass")])
        self.advance()
        day = self.snap.directory_day
        self.case.save_caps(day, 4_999_999_999, amounts={"s:ZZXA": 6_000_000_000, "s:ZZXC": 5_000_000_000})
        current = screen()
        self.assertEqual([(r["symbol"], r["rps50"], r["status"]) for r in current["rows"]],
                         [("ZZXA", 0., "fail"), ("ZZXC", 100., "pass")])
        self.assertEqual(current["samples"], {"50": 2, "120": 2, "250": 2})
        self.assertEqual(current["history"]["priorDays"], 1)
        self.assertEqual([r["symbol"] for r in current["review"]["departed"]], ["ZZXB"])
        self.assertEqual(current["review"]["departed"][0]["leftFor"], "belowMinimum")
        batch = dict(caps={"s:ZZXA": 6_000_000_000, "s:ZZXB": 4_999_999_999,
                           "s:ZZXC": 5_000_000_000}, asOf=current["meta"]["capAsOf"])
        cloud_once.check_screen_pool(self.snap, self.root, current, batch)
        for changes in ({"s:ZZXB": 5_000_000_000}, {"s:ZZXC": 5_000_000_001}, {"s:ZZXA": None}):
            with self.assertRaisesRegex(ValueError, "股票池"):
                cloud_once.check_screen_pool(self.snap, self.root, current, dict(batch, caps=batch["caps"] | changes))
        self.assertEqual([r["symbol"] for r in history.replay(self.root, first)["rows"]], ["ZZXA", "ZZXB"])
        with patch.object(screener, "execute", side_effect=AssertionError("unchanged close")):
            self.assertEqual(screen()["signature"], current["signature"])
        self.case.save_caps(day, 4_999_999_999, amounts={"s:ZZXA": 6_000_000_000, "s:ZZXB": "",
                                                      "s:ZZXC": 5_000_000_000})
        self.assertEqual(screen()["review"]["departed"][0]["leftFor"], "noCap")
        self.case.save_caps(day, 5_000_000_001)
        corrected = screen()
        self.assertNotEqual(corrected["signature"], current["signature"])
        self.assertEqual(corrected["total"], 4)
        self.assertEqual(corrected["samples"]["50"], 4)
        self.assertLess(corrected["rows"][2]["rps50"], 100.)

    def test_only_dependent_fields_and_bars_are_quarantined(self):
        day = self.case.days[-2]
        sid = self.snap.items["s:ZZXC"]["securityId"]
        self.evidence(day, conflicts={"s:ZZXC": "冲突"}, conflictFields={"s:ZZXC": ["v", "h"]},
                      conflictIds={"s:ZZXC": sid})
        self.formula("C>0 AND REF(C,1)>180 AND REF(VOL,2)>0 AND IF(C>0,1,REF(H,1)>0);")
        self.assertEqual(self.result()["rows"][2]["status"], "pass")
        for expression in ("REF(VOL,1)>0", "HHV(H,2)>0", "COUNT(VOL=0,2)=0", "MDD(H,L,2)<1"):
            with self.subTest(expression=expression):
                self.formula(expression+";", strict=False)
                self.assertEqual(self.result()["rows"][2]["status"], "review")
        self.formula("REF(VOL,1)>0;")
        self.evidence(day, conflicts={"s:ZZXC": "成交量不符"}, conflictIds={"s:ZZXC": "old-issue"})
        self.assertEqual(self.result()["rows"][2]["status"], "pass")

    def test_rps_rejects_only_disputed_endpoints_and_independent_audit_agrees(self):
        self.formula("C>0;")
        for n, label in ((50, "收盘价"), (120, "成交量"), (250, "收盘价")):
            self.evidence(self.case.days[-n-1], conflicts={"s:ZZXC": label+"不符", "s:ZZXA": "最高价不符"})
        self.evidence(self.case.days[-35], conflicts={"s:ZZXD": "收盘价不符"})
        report = self.result()
        self.assertEqual(report["samples"], {"50": 3, "120": 3, "250": 2})
        for n in (50, 120, 250):
            self.assertIsNone(report["rows"][2]["rps"+str(n)])
            self.assertIsNotNone(report["rows"][0]["rps"+str(n)])
        self.assertEqual(report["rows"][2]["status"], "pass")
        self.assertEqual(report["rows"][3]["rps50"], 100.)
        self.formula("EXTDATA_USER(3,0)>=0;")
        self.assertEqual(self.result()["rows"][2]["status"], "review")

    def test_independent_closing_print_date_identity_and_resolution(self):
        path = self.root / "closing_quotes" / (self.case.day + ".json")
        self.advance()
        clean = self.signature()
        quote = self.case.quotes["ZZXC"]
        screen_data.save_json(path, {"ZZXC": dict(quote, price=1, volume=100)})
        self.assertNotEqual(self.signature(), clean)
        self.formula("REF(VOL,1)>0;")
        self.assertEqual(self.result()["rows"][2]["status"], "review")
        self.formula("REF(C,1)>180;")
        self.assertEqual(self.result()["rows"][2]["status"], "review")
        for changes in (dict(price=1, securityId="former"), dict(price=1, asof="2005-01-01"), {}):
            screen_data.save_json(path, {"ZZXC": dict(quote, **changes)})
            self.assertEqual(self.result()["rows"][2]["status"], "pass")

    def test_a_replaced_late_receipt_does_not_poison_the_prior_digest(self):
        path = self.root / "late-sample.json"
        first = {"version": 1}
        screen_data.save_json(path, first)
        key = store.file_hash(path)
        screen_data.save_json(path, {"version": 2})
        with self.assertRaisesRegex(ValueError, "证据已变化"):
            screen_inputs._late_digest(path, key)
        screen_data.save_json(path, first)
        self.assertEqual(screen_inputs._late_digest(path, key), close_review.evidence_digest(first))

    def test_same_size_rewrite_with_original_mtime_invalidates_prior_close(self):
        path = self.root / "closing_quotes" / (self.case.day + ".json")
        self.advance()
        self.formula("REF(C,1)>180;")
        prior = self.result()
        self.assertEqual(prior["rows"][2]["status"], "pass")
        info = path.stat()
        data = path.read_bytes()
        changed = data.replace(b"183.7", b"283.7")
        self.assertNotEqual(changed, data)
        path.write_bytes(changed)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(path.stat().st_size, info.st_size)
        self.assertNotEqual(self.signature(), prior["signature"])
        self.assertEqual(self.result()["rows"][2]["status"], "review")

    def test_independent_audit_rejects_unquarantined_lookback(self):
        report = self.result()
        self.evidence(self.case.days[-2], conflicts={"s:ZZXC": "收盘价不符"})
        # Bypass just the input manifest check to exercise the scalar path.
        report["signature"] = self.signature()
        with self.assertRaisesRegex(ValueError, "ZZXC"):
            verify_screen.verify(self.snap, root=self.root, source=self.case.src, report=report)

    def test_archived_ranks_use_a_bounded_batch_and_mask_disputed_anchors(self):
        stamp = history.end_of(self.case.day)-100
        timer = SimpleNamespace(time=lambda: stamp, gmtime=time.gmtime, strftime=time.strftime)
        with patch.object(screener, "time", timer):
            self.result()
        self.advance()
        self.formula("Q:=EXTDATA_USER(3,0);REF(Q,1)>=0;", strict=False)
        with patch.object(verify_screen, "_prior_ranks", wraps=verify_screen._prior_ranks) as load:
            clean = self.result()
            self.assertEqual(load.call_count, 1)
        self.assertEqual(clean["history"]["priorDays"], 1)
        self.assertEqual([r["status"] for r in clean["rows"]], ["pass"]*4)
        self.evidence(self.case.days[-51], conflicts={"s:ZZXC":"收盘价不符"})
        row = self.result()["rows"][2]
        self.assertEqual(row["status"], "review")
        self.assertIsNotNone(row["rps50"])
        self.assertIsNone(row["values"][-1])

    def test_cash_adjustment_depends_on_previous_close_but_never_on_volume_or_future_bars(self):
        day = self.case.day
        prior = self.case.days[-2]
        save_events(self.root, cash=[("ZZXC", day, 10.)], end=day)
        self.ready(day)
        self.formula("旧收:=REF(C,2);旧收<174;")
        clean = self.result()
        self.assertEqual(clean["rows"][2]["status"], "pass")
        self.evidence(prior, conflicts={"s:ZZXC":"日文件与本地收盘价不符"})
        clean["signature"] = self.signature()
        with self.assertRaisesRegex(ValueError, "ZZXC"):
            verify_screen.verify(self.snap, root=self.root, source=self.case.src, report=clean)
        row = self.result()["rows"][2]
        self.assertEqual(row["status"], "review")
        self.assertEqual(row["values"], [None, None])
        self.assertTrue(row["historyRisk"])
        self.assertIn(prior, " ".join(row["issues"]))
        self.assertNotIn(self.case.days[-3], " ".join(row["issues"]))
        self.assertEqual([row["rps"+str(n)] for n in (50,120,250)], [None]*3)
        self.formula("C>0 AND REF(VOL,2)>0;")
        self.assertEqual(self.result()["rows"][2]["status"], "pass")
        self.formula("REF(O,2)+REF(H,2)+REF(L,2)>0;", strict=False)
        self.assertEqual(self.result()["rows"][2]["status"], "review")
        self.evidence(prior, conflicts={"s:ZZXC":"成交量不符"})
        self.assertEqual(self.result()["rows"][2]["status"], "pass")

    def test_archived_rank_wholly_before_disputed_cash_factor_is_unchanged(self):
        stamp = history.end_of(self.case.day)-100
        timer = SimpleNamespace(time=lambda: stamp, gmtime=time.gmtime, strftime=time.strftime)
        with patch.object(screener, "time", timer):
            prior = self.result()["rows"][2]["rps50"]
        self.advance()
        disputed = self.staged.day
        self.advance()
        day = self.staged.day
        save_events(self.root, cash=[("ZZXC", day, 10.)], end=day)
        self.ready(day)
        self.evidence(disputed, conflicts={"s:ZZXC":"收盘价不符"})
        self.formula("R:=REF(EXTDATA_USER(3,0),2)/10; R>=0;")
        row = self.result()["rows"][2]
        self.assertEqual(row["status"], "pass")
        self.assertEqual(row["values"][0], prior)
        self.assertIsNone(row["rps50"])

    def test_cash_factor_only_masks_returns_spanning_its_ex_date(self):
        day = self.case.day
        save_events(self.root, cash=[("ZZXC", self.case.days[-51], 10.)], end=day)
        self.ready(day)
        self.evidence(self.case.days[-52], conflicts={"s:ZZXC":"收盘价不符"})
        self.formula("REF(C,50)>0;")
        row = self.result()["rows"][2]
        self.assertEqual(row["status"], "pass")
        self.assertIsNotNone(row["rps50"])
        self.assertIsNone(row["rps120"])
        self.assertIsNone(row["rps250"])

    def test_late_dispute_quarantines_archived_returns_that_cross_the_cash_factor(self):
        ex_day = self.case.days[-20]
        save_events(self.root, cash=[("ZZXC", ex_day, 10.)], end=self.case.day)
        self.ready(self.case.day)
        stamp = history.end_of(self.case.day)-100
        timer = SimpleNamespace(time=lambda: stamp, gmtime=time.gmtime, strftime=time.strftime)
        with patch.object(screener, "time", timer):
            self.assertIsNotNone(self.result()["rows"][2]["rps50"])
        self.advance()
        save_events(self.root, cash=[("ZZXC", ex_day, 10.)], end=self.staged.day)
        self.ready(self.staged.day)
        self.formula("REF(EXTDATA_USER(3,0),1)>=0;", strict=False)
        clean = self.result()
        self.assertEqual(clean["rows"][2]["status"], "pass")
        self.evidence(self.case.days[-21], conflicts={"s:ZZXC":"收盘价不符"})
        clean["signature"] = self.signature()
        with self.assertRaisesRegex(ValueError, "ZZXC"):
            verify_screen.verify(self.snap, root=self.root, source=self.case.src, report=clean)
        row = self.result()["rows"][2]
        self.assertEqual(row["status"], "review")
        self.assertIsNone(row["values"][-1])

    def test_rejected_actions_mask_only_archived_ranks_spanning_the_step(self):
        # Yesterday's 50-day window straddles the late ex-date by one
        # session. Today's window starts on it and is already comparable.
        day = self.case.day
        self.snap.baseline["s"] = self.case.days[-80]
        clock = SimpleNamespace(time=lambda: history.end_of(day)-100, gmtime=time.gmtime, strftime=time.strftime)
        with patch.object(screener, "time", clock):
            previous = self.result()
        self.assertTrue(all(r["rps50"] is not None for r in previous["rows"]))
        archive = history.replay(self.root, day)
        self.advance()
        ex = self.case.days[-50]
        self.formula("REF(EXTDATA_USER(3,0),1)>=0;", strict=False)
        # A small suspicious step is rejected by checked_plan; a larger
        # one is already flagged when the price factors are assembled.
        for ratio in ("5:6", "1:2"):
            save_events(self.root, splits=[("ZZXC", ex, ratio), ("ZZXB", self.case.days[-51], ratio)],
                        cash=[("ZZXA", ex, -1.)], end=self.staged.day)
            self.ready(self.staged.day)
            report = self.result()
            self.assertTrue(all(r["rps50"] is not None for r in report["rows"]))
            for row in report["rows"]:
                with self.subTest(symbol=row["symbol"], split=ratio):
                    blocked = row["symbol"] in ("ZZXA", "ZZXC")
                    self.assertEqual(row["status"], "review" if blocked else "pass")
                    self.assertEqual(row["values"][-1], None if blocked else 1.)
        self.assertEqual(history.replay(self.root, day), archive)
        report["rows"][2]["values"][-1] = 1.
        with self.assertRaisesRegex(ValueError, "ZZXC"):
            verify_screen.verify(self.snap, root=self.root, source=self.case.src, report=report)

    def test_held_steps_distinguish_rejected_cash_and_splits_from_checked_exceptions(self):
        days = self.case.days[-5:]
        prices = np.full(len(days), 10.)
        volume = np.full(len(days), 100.)
        book = Actions(self.root)

        def plan(baseline=days[0]):
            return checked_plan(book, "QA", days, prices, prices, volume, baseline)

        book.cash["QA"] = {days[3]: .25}
        volume[2] = 0
        self.assertFalse(plan().held_steps)  # Identical placeholder confirmed by the last trade.
        prices[2] = 11.
        self.assertEqual(plan().held_steps, (days[3],))
        prices[2], volume[2] = 10., 100.
        book.cash["QA"] = {days[1]: .25, days[4]: .10}
        book.splits["QA"] = {days[3]: 1.2}
        rejected = plan()
        self.assertEqual(rejected.held_steps, (days[3],))
        self.assertEqual([e[4] for e in rejected.events], [days[4]])
        book.manual.add(("QA", days[3]))
        accepted = plan()
        self.assertFalse(accepted.held_steps)
        self.assertEqual([e[4] for e in accepted.events], [days[1], days[3], days[4]])

        book.manual.remove(("QA", days[3]))
        book.splits["QA"][days[3]] = 2.
        for baseline, after, reason in ((days[0], 10., "拆合股前后口径矛盾"),
                                        (days[-1], 30., "拆合股倍率待核对")):
            with self.subTest(reason=reason):
                prices[3:] = after
                disputed = plan(baseline)
                self.assertIn([days[3], reason], disputed.issues)
                self.assertIn(days[3], disputed.held_steps)
                self.assertEqual([e[4] for e in disputed.events if e[3] == "cash"], [days[4]])
        prices[3:] = 20.
        self.assertFalse(plan(days[-1]).held_steps)

    def test_zero_dispute_legacy_and_inactive_branch(self):
        day = self.case.days[-2]
        key = "s:ZZXC"
        self.evidence(day, zeroPending={key: {"securityId": self.snap.items[key]["securityId"]}})
        self.assertEqual(self.result()["rows"][2]["status"], "review")
        self.formula("IF(C>0,1,REF(C,1)>0) AND (C>0 OR REF(H,1)>0);")
        self.assertEqual(self.result()["rows"][2]["status"], "pass")
        self.evidence(day, zeroPending={key: {"securityId": "former"}})
        self.formula("REF(C,1)>180;")
        self.assertEqual(self.result()["rows"][2]["status"], "pass")


class PrecisionTests(unittest.TestCase):
    def both(self, formula, prices, expected):
        rules = tdx_engine.compile_rules(formula)
        data = {"C": np.asarray([prices], dtype=float)}
        batch = tdx_engine.evaluate(rules, data, {})
        actual = [float(v[0]) for v in batch.values()]
        scalar = verify_rules.replay(rules, {"C": data["C"][0].tolist()}, None)
        self.assertEqual(actual, expected)
        self.assertEqual(scalar, expected)

    def test_exact_limits_and_neighbours_at_multiple_scales(self):
        rules = tdx_engine.compile_rules("D:=MDD(C,C,2); A:=D<.20; B:=D=.20; D<=.20;")
        prices, expected = [], []
        for k in range(200, 1001):
            high = Decimal(k)/20
            for delta in (-1, 0, 1):
                low = Decimal(k)/25 + Decimal(delta)/100
                loss = (high-low)/high
                prices.append([float(high), float(low)])
                expected.append([loss < Decimal(".20"), loss == Decimal(".20"), loss <= Decimal(".20")])
        batch = tdx_engine.evaluate(rules, {"C": np.asarray(prices)}, {})
        np.testing.assert_equal(np.stack(list(batch.values())[1:], axis=1), np.asarray(expected, float))
        for scale in ("1", ".000000001", "0.034567891"):
            for delta in ("0", "-.01", ".01", "-.000000000001", ".000000000001"):
                high = Decimal("10.05")*Decimal(scale)
                low = (Decimal("8.04")+Decimal(delta))*Decimal(scale)
                with self.subTest(scale=scale, delta=delta):
                    self.both("MDD(C,C,2)<=.20;", [high, low], [float((high-low)/high <= Decimal(".20"))])

    def test_equal_declines_prefer_latest_peak_and_trough(self):
        self.both("P:=MDDPEAKBARS(C,C,4); T:=MDDTROUGHBARS(C,C,4); MDD(C,C,4)=.20;",
                  [10.05, 8.04, 12.25, 9.80], [1., 0., 1.])
        for prices in ([15.00000002,12.00000001,15.00000012,12.00000009],
                       [10.02,8.015999999999998,10.05,8.04]):
            self.both("P:=MDDPEAKBARS(C,C,4);T:=MDDTROUGHBARS(C,C,4);P=3;",
                      prices, [3.,2.,1.])

    def test_near_total_losses_preserve_the_actual_pair_and_the_strict_upper_bound(self):
        cases = [
            ([1e301, 1e308, 1e305, 1.], [2., 0., 1.]),
            ([1e308, 1e-305, 1e308, 2e-305], [3., 2., 1.]),
            ([1e308, 1., 1e308, 1.], [1., 0., 1.]),
            ([1e308, 1e-305, 1e308, 5e-324], [1., 0., 1.]),
            ([1e308, 1e-305, 1e306, 1e-309], [3., 0., 1.]),
        ]
        for prices, expected in cases:
            with self.subTest(prices=prices):
                self.both("P:=MDDPEAKBARS(C,C,4);T:=MDDTROUGHBARS(C,C,4);MDD(C,C,4)<1;",
                          prices, expected)

    def test_widened_float32_exact_half_and_adjacent_values(self):
        high, low = .41999998688697815, .20999999344348907
        self.assertEqual(float(np.float32(high)), high)
        self.assertEqual(high*.5, low)
        rules = tdx_engine.compile_rules(
            "D:=MDD(H,L,4); A:=D<.50; B:=D=.50; D<=.50;")
        for trough in (np.nextafter(low, 0), low, np.nextafter(low, 1)):
            data = dict(C=[.3]*4, H=[.35, high, .36, .33], L=[.25, .31, trough, .28])
            batch = tdx_engine.evaluate(rules, {k:np.asarray([v]) for k,v in data.items()}, {})
            scalar = verify_rules.replay(rules, data, None)
            expected = [float(trough>low), float(trough==low), float(trough>=low)]
            self.assertEqual([x[0] for x in batch.values()][1:], expected)
            self.assertEqual(scalar[1:], expected)
        self.both("A:=C=REF(C,1)*.5; C/REF(C,1)=.5;", [high,low], [1.,1.])
        self.both("D:=MDD(C,C,2); A:=D<.5000000000000001; D<=.49999999999999994;",
                  [high,low], [.5,1.,0.])
        for source in (.0042, 4.2e-8, 4.2e-20, 4.2e-37, 4.2e16):
            price = float(np.float32(source))
            with self.subTest(price=price):
                self.both("D:=MDD(C,C,2); D=.50;", [price,price/2], [.5,1.])
                self.both("M:=MA(C,20); C=M;", [price]*20, [price,1.])

    def test_mean_comparison_keeps_strict_and_inclusive_operators_distinct(self):
        for p in (12.81, .0000001281):
            self.both("M:=MA(C,20); A:=C=M; B:=C>=M; C>M;", [p]*20, [p, 1., 1., 0.])
        self.both("M:=MA(C,3); C=M;", [10.04, 10.06, 10.05], [10.05, 1.])
        self.both("C>MA(C,3);", [10.04, 10.06, 10.050000000001], [1.])

    def test_extrema_of_means_compare_original_observations_and_keep_recent_ties(self):
        self.both("HHV(MA(C,3),5)=MA(C,3);", [9.,.0000016,12.81,.0000016,.0000016,.0000016,12.,12.], [1.])
        self.both("HHVBARS(MA(C,3),5)=3;", [13.,10.,9.,9.,.0000016,13.,13.,.0000016,13.,8.04,.000002,.000002],
                  [1.])
        self.both("LLVBARS(MA(C,3),5)=0;", [.0000016,.000002,8.04,12.,12.81,12.,10.05,9.,11.,.0000016,
                                                   .0000016,11.], [1.])
        self.both("HHV(MDD(C,C,2),3)=.2;", [10.05,8.04,12.25,9.80], [1.])

    def test_consecutive_means_use_incoming_and_expired_quotes(self):
        for price, result in ((10.05,0.), (np.nextafter(10.05, 11),1.), (np.nextafter(10.05, 9),0.)):
            self.both("MA(C,3)>REF(MA(C,3),1);", [10.05, 100., 210., price], [result])

    def test_adjustment_product_and_nested_boolean_comparisons(self):
        source = np.array([10.05, 8.04, 1.1])
        factor = np.array([.1, .1, 1.])
        prices = screen_inputs.adjusted_prices(source, factor)
        data, _ = verify_rules.adjusted_inputs({k: source for k in "ohlcv"}, 0, 3, [[2,.1,10]])
        self.assertEqual(prices.tolist(), [1.005, .804, 1.1])
        self.assertEqual(data["C"], prices.tolist())
        self.both("D:=MDD(C,C,3); B:=D<=.2; B=1;", prices, [.2, 1., 1.])
        self.both("Q:=MDD(C*.1,C*.1,2); Q<=.19999999999999998;", source[:2], [.2, 0.])
        self.both("(REF(C,1)-C)/REF(C,1)<=.2;", source[:2], [1.])

    def test_constant_boolean_operands_are_numbers_in_nested_expressions(self):
        self.both("((1>0)+0)=1;", [1.], [1.])
        self.both("Q:=1>0;MA(Q,3)=1;", [1.]*4, [1.,1.])
        self.both("Q:=(1>0 AND 0>1) OR 2=2; MA(IF(Q,Q,0),3)=1;", [1.]*3, [1.,1.])
        self.both("X:=1>2; Y:=X+.1; Y=.1;", [1.], [0.,.1,1.])
        self.both("MA(1>0,2)+MA(C>0,2)=2;", [1.,2.], [1.])

    def test_large_finite_windows_and_unrepresentable_products(self):
        prices = [1e308, 7e307, 1e308, 2.5e307]
        self.both("M:=MA(C,3);C>=M;", prices, [6.5e307,0.])
        self.both("A:=HHV(MA(C,3),4); A>C;", prices, [9e307,1.])
        self.both("MDD(C,C,4)=.75;", prices, [1.])
        for value in (1e-300, 1e308):
            rules = tdx_engine.compile_rules("Q:=C*C;YES:=IF(Q,1,0);MDD(Q,Q,3)<=1;")
            batch = tdx_engine.evaluate(rules, {"C": np.full((1,3), value)}, {})
            self.assertTrue(all(np.isnan(values[0]) for values in batch.values()))
            self.assertEqual(verify_rules.replay(rules, {"C": [value]*3}, None), [None]*3)

    def test_decimal_cancellation_cannot_create_a_denominator_or_a_positive_peak(self):
        for expression in (".1+.2-.3", "C*.1+C*.2-C*.3", "C*.1+C*.2+(-C*.3)"):
            rules = tdx_engine.compile_rules(f"Q:={expression};R:=1/Q;M:=MDD(Q*C,Q*C,2);M<.5;")
            batch = tdx_engine.evaluate(rules, {"C": np.array([[2.,1.]])}, {})
            self.assertEqual(batch["Q"][0], 0.)
            for key in ("R", "M", ""):
                self.assertTrue(np.isnan(batch[key][0]))
            self.assertEqual(verify_rules.replay(rules, {"C":[2.,1.]}, None), [0.,None,None,None])
        self.both("Q:=C*.1+C*.2-C*.29999999999999993; Q>0;", [1.], [7e-17,1.])

    def test_implicit_boolean_windows_use_the_same_zero_as_a_direct_comparison(self):
        for expression, expected in (("Q", 0.), ("IF(Q,1,0)", 0.), ("Q AND 1", 0.), ("Q OR 0", 0.),
                                     ("COUNT(Q,1)=0", 1.), ("EVERY(Q,1)", 0.), ("Q=0", 1.)):
            with self.subTest(expression=expression):
                self.both(f"Q:=MDD(C,C,2)-.2;{expression};", [10.05,8.04], [0., expected])
                self.both(f"Q:=MA(C-.2,3);{expression};", [.1,.2,.3], [0., expected])
        self.both("MDD(C,C,2)-.2;", [10.05,8.04], [0.])
        self.both("MDD(C,C,2)-.2;", [10.05,np.nextafter(8.04,9.)], [1.])


if __name__ == "__main__":
    unittest.main()
