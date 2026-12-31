"""Exercise rejected provider rows through the price, EPS, screening and publication paths."""
import hashlib
import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import cloud_once
import test_close_review as stages
import test_cloud_ledger as ledger
import test_preview_source as preview
import test_screener as screening
from corporate_actions import Actions
from daily_sources import Feeds, Unavailable
from event_source import EVENT_FILES, validate_pair
from price_basis import QuoteBasis, checked_rows, last_pair, needed
from screen_data import read_json, save_json
from test_event_release import pair
from test_screen_data import DAY, DAYS, save_events, write_csv
from verify_screen import verify


def install(root, splits=(), cash=(), end=DAY):
    folder = save_events(root, splits=splits, cash=cash, end=end)
    info = read_json(folder / "events.json")
    receipt = validate_pair({k: folder / (k + ".parquet") for k in EVENT_FILES}, info["hashes"])
    if receipt:
        save_json(folder / "events.json", dict(info, rejectedEvents=receipt))
    return folder, receipt


class EventIsolation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.rows = [[day, 10., 11., 9., 10., 150] for day in DAYS]

    def plan(self, symbol, rows=None):
        return checked_rows(Actions(self.root), symbol, rows or self.rows, DAYS[0])

    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def test_replayed_receipt_must_match_each_rejected_row_and_never_supply_an_event(self):
        folder, receipt = install(self.root, [("ZZ", DAY, "1:3"), ("ZZ", DAY, "1:3"), ("ZZ", DAY, "1:4")],
                                  [("YY", DAY, 1.), ("YY", DAY, 2.), ("WW", DAY, .5)])
        self.assertEqual(receipt, [["YY", DAY, "cash", "duplicate"], ["ZZ", DAY, "split", "duplicate"]])
        for symbol in ("YY", "ZZ"):
            plan = self.plan(symbol)
            self.assertFalse(plan.events)
            self.assertEqual(plan.held_steps, (DAY,))
            self.assertTrue(needed(Actions(self.root), symbol, DAYS[-2], DAY))
            self.assertEqual(last_pair(self.rows, plan)[:4], [DAY, 10., 10., None])
        plan = self.plan("WW")
        self.assertEqual(last_pair(self.rows, plan)[:4], [DAY, 10., 10., 9.5])
        self.assertFalse(plan.issues)
        self.assertEqual(last_pair(self.rows, self.plan("OK"))[:4], [DAY, 10., 10., 10.])
        info = read_json(folder / "events.json")
        for stale in ([], receipt[:1], receipt[::-1], receipt + [receipt[0]]):
            with self.subTest(stale=stale), self.assertRaises(ValueError):
                save_json(folder / "events.json", dict(info, rejectedEvents=stale))
                Actions(self.root)

    def test_unusable_numbers_do_not_enter_multipliers_or_cache_inputs(self):
        bad = (None, float("nan"), float("inf"), float("-inf"), 1e-20, -1.)
        symbols = [f"Y{i}" for i in range(len(bad))]
        invalid = (None, "0:1", "1:0", "NaN:1", "1:inf", "1:1e-318", "x:y", "1:2:3")
        keys = [f"Z{i}" for i in range(len(invalid))]
        install(self.root, list(zip(keys, [DAY]*len(keys), invalid)), list(zip(symbols, [DAY]*len(bad), bad)))
        book = Actions(self.root)
        for symbol in symbols + keys:
            with self.subTest(symbol=symbol):
                plan = checked_rows(book, symbol, self.rows, DAYS[0])
                self.assertFalse(plan.events)
                self.assertEqual(plan.held_steps, (DAY,))
                self.assertEqual(len(plan.issues), 1)
                self.assertIsNone(last_pair(self.rows, plan)[3])
        self.assertFalse(self.plan("OK").held_steps)

    def test_share_boundary_does_not_poison_cash_after_it_or_the_next_price_pair(self):
        install(self.root, [("ZZ", DAYS[2], "broken")],
                [("ZZ", DAYS[1], .1), ("ZZ", DAYS[2], .2), ("ZZ", DAY, .5)])
        plan = self.plan("ZZ")
        self.assertEqual([event[4] for event in plan.events], [DAY])
        self.assertEqual(plan.held_steps, (DAYS[1], DAYS[2]))
        self.assertEqual(last_pair(self.rows, plan)[:4], [DAY, 10., 10., 9.5])
        self.assertFalse(self.plan("ZZ", self.rows[:2]).events)
        self.assertFalse(self.plan("ZZ", self.rows[2:]).issues)
        self.assertEqual(Actions(self.root).cash_units("ZZ", DAYS[1]), 0.)

    def test_issue_aliases_and_explicit_corrections_resolve_only_their_own_dates(self):
        folder, _ = install(self.root, [("OLD", DAYS[1], "1:0"), ("OLD", DAY, "1:0")],
                            [("ZZ-A", DAY, None), ("NEW", DAY, None)])
        write_csv(folder / "event_aliases.csv", "symbol prior until evidence",
                  [["NEW", "OLD", DAYS[2], "issuer"]])
        self.assertEqual(self.plan("NEW").held_steps, (DAYS[1], DAY))
        self.assertEqual(self.plan("ZZ.A").held_steps, (DAY,))
        write_csv(folder / "event_corrections.csv", "symbol day action evidence",
                  [["NEW", DAYS[1], "remove", "issuer"]])
        write_csv(folder / "cash_confirmed.csv", "symbol day declared share_basis evidence",
                  [["ZZ.A", DAY, .25, "after", "issuer"]])
        self.assertEqual(self.plan("NEW").held_steps, (DAY,))
        self.assertFalse(self.plan("ZZ.A").issues)
        self.assertEqual(last_pair(self.rows, self.plan("ZZ.A"))[3], 9.75)
        self.assertEqual(self.plan("OLD").held_steps, (DAYS[1], DAY))

    def test_eps_cutoff_includes_split_before_short_chart_but_not_other_classes(self):
        install(self.root, [("ZZ-A", DAYS[1], "unknown")])
        items = {"s:ZZ." + k: {"first": DAYS[2], "last": DAY, "count": 2, "securityId": k} for k in "AB"}
        snap = SimpleNamespace(version=1, issue_stamp=2, items=items, baseline={"s": DAYS[0]})
        pricing = QuoteBasis(self.root)
        current = {k: pricing.ledger(snap, k, rows=self.rows[2:]) for k in items}
        self.assertEqual(current["s:ZZ.A"]["earningsFrom"], DAYS[1])
        self.assertLess(current["s:ZZ.B"]["earningsFrom"], DAYS[1])
        for result in current.values():
            self.assertFalse(result["earningsSplits"])
            self.assertFalse(result["issues"])
            self.assertEqual(result["pair"][3], 10.)

    def test_only_affected_ledger_rebuilt_on_isolation_and_on_repair(self):
        case = self.fixture(ledger.IncrementalLedgerTests)
        for table in (case.book.rejected_splits, case.book.rejected_cash):
            table["A"]["2026-03-31"] = "duplicate"
            case.compare({"s:A"})
            case.compare(set())
            table.clear()
            case.compare({"s:A"})
            self.assertEqual(case.build(case.cache()), case.first)

    def test_invalid_split_has_no_badge_and_no_fake_one_to_one_return_in_preview(self):
        case = self.fixture(preview.SourceComparisons)
        install(case.home, [("AAPL", preview.DAY, "bad")], end=preview.FIRST)
        case.publish()
        case.assertSource(False)
        self.assertNotIn(preview.K, case.read().get("pendingAdjustments", {}))
        save_json(case.edge.nasdaq, {})
        case.assertSource(False)
        install(case.home, end=preview.FIRST)
        case.assertSource()

    def test_screen_still_runs_and_verifies_other_stocks_with_a_bad_row(self):
        case = self.fixture(screening.OfflineTests)
        install(case.root, [("OTHER", case.day, "1:0"), ("ZZXC", case.day, "1:2"),
                            ("ZZXC", case.day, "1:3")], [("NONPOOL", case.day, None)], end=case.day)
        result = case.run_case()
        rows = {r["symbol"]: r for r in result["rows"]}
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows["ZZXC"]["status"], "review")
        self.assertIsNone(rows["ZZXC"]["rps50"])
        self.assertIsNotNone(rows["ZZXA"]["rps50"])
        self.assertEqual(verify(case.snapshot, root=case.root, source=case.src)["symbols"], 4)

    def test_verified_screen_rechecks_an_isolated_row_on_next_job_without_a_full_rerun(self):
        for cloud in (True, False):
            with self.subTest(cloud=cloud):
                self.check_next_job(cloud)

    def check_next_job(self, cloud):
        case = self.fixture(stages.StagedScreen)
        case.stage(4, market="ready")
        cash = [("ZZXA", case.case.days[10], 2.)]
        day = case.day
        history = [("ZZOUT", case.case.days[0], "2:1")]
        blobs = pair(history + [("ZZXC", day, "1:2"), ("ZZXC", day, "1:3")], cash)
        now = datetime.now(UTC)
        progress = {}
        requests = []

        def response(label, url, **kwargs):
            requests.append(Path(url).name)
            if url.endswith("spec.json"):
                hashes = {"US/" + k + ".parquet": hashlib.sha256(b).hexdigest() for k, b in blobs.items()}
                spec = {"hashes": hashes, "files": dict.fromkeys(hashes, day + "T21:00:00Z")}
                return json.dumps(spec).encode(), {}
            return blobs[Path(url).stem], {}

        def run(offline=False):
            requests.clear()
            if not cloud:
                return case.run_service()
            with patch.object(cloud_once, "ScreenService", side_effect=lambda _: stages.ScreenService(case.root)):
                return cloud_once.screen_once(case.snap, day, now, progress, offline=offline).result

        with patch.object(Feeds, "get", side_effect=response):
            initial = run()
            self.assertFalse(initial["preliminary"] or initial["pendingActions"])
            self.assertEqual(initial["rows"][2]["status"], "review")
            self.assertTrue(cloud_once.archived(case.root, initial))
            with patch("screener.screening", side_effect=AssertionError("unnecessary screen")):
                if cloud:
                    self.assertEqual(run(offline=True), initial)
                    self.assertFalse(requests)
                with patch.object(Feeds, "get", side_effect=Unavailable("busy")):
                    self.assertEqual(run(), initial)
                self.assertEqual(run(), initial)
                self.assertEqual(requests, ["spec.json"])
            blobs = pair(history, cash)
            corrected = run()
            self.assertEqual(requests, ["spec.json", "stock_split_events.parquet"])
            self.assertEqual(corrected["rows"][2]["status"], "pass")
            self.assertTrue(cloud_once.archived(case.root, initial))
            self.assertTrue(cloud_once.archived(case.root, corrected))
            self.assertNotEqual(corrected["signature"], initial["signature"])
            self.assertFalse(Actions(case.root).info.get("rejectedEvents"))
            if cloud:
                self.assertEqual(run(), corrected)
                self.assertFalse(requests)
                self.assertEqual(progress["quoteAttempts"], 0)
            else:
                self.assertFalse(case.service.request(case.snap))


if __name__ == "__main__":
    unittest.main()
