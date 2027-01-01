"""A late fetch is not necessarily a later closing print."""
from dataclasses import replace
from types import SimpleNamespace
import unittest

import daily_store as store
from daily_sources import Unavailable
from daily_update import SessionPlan
from market_sessions import session_close
from screen_data import read_closing_archive, save_json, sync_closing_quotes
import security_master as ids
from test_updates import BASE, NEXT, utc
import test_volume_review as fixture
import volume_review


class VolumeOrderTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.VolumeReviewTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.archive = self.f.root / "screening/closing_quotes" / (NEXT + ".json")

    def test_older_print_cannot_clear_a_conflict_but_equal_time_correction_can(self):
        f = self.f
        at = NEXT + " 16:00:03"
        raw = fixture.observation(10000, **{"30": at})
        sync_closing_quotes(f.root / "screening", NEXT, {"AAPL": f.snap.items[f.key]},
                            None, None, batches=[raw], snapshot=f.snap)
        original = read_closing_archive(self.archive)
        self.assertEqual(original["AAPL"], dict(f.quote, time=at))
        review = {}
        for step, now in ((3, "2026-12-29T06:00"), (4, "2026-12-29T13:30")):
            plan = SessionPlan(f.owner, f.db, NEXT, session_close(NEXT), utc(now), None, checkpoint=True)
            plan.references = [f.ref]
            if step == 4:
                f.feed.get.return_value = fixture.observation(**{"30": at}), {}
            f.owner.review_day(f.db, NEXT, step, review, int(plan.now.timestamp()), step == 3,
                               plan, f.feed, live=True)
            self.assertEqual(review["volumeConfirmed"], int(step == 4))
            self.assertEqual(f.key in review["conflicts"], step == 3)
            snapshot = f.snap.refreshed()
            n = volume_review.confirmed_quotes(snapshot, NEXT, original)["AAPL"]["volume"]
            self.assertEqual(n, 10000 if step == 3 else 12345)
            self.assertEqual(store.read_rows(f.key, path=f.path)[0][5], n)
            self.assertEqual(read_closing_archive(self.archive), original)
        self.assertEqual(f.feed.get.call_count, 2)

    def test_only_the_same_dated_issue_with_a_later_contradictory_print_can_veto(self):
        f = self.f
        changes = {
            "LATE": {}, "ZERO": {"volume": 0}, "DIFF": {"volume": 12344},
            "SAME": {"volume": 12345}, "OLD": {"time": NEXT + " 16:00:00"},
            "OTHER": {"securityId": "previous"}, "DAY": {"asof": BASE},
            "BAD": {"time": NEXT + " 17:60:00"}, "SRC": {"source": "other"},
            "NONE": {"securityId": None},
        }
        issues = {"s:" + k: dict(name=k + " Inc.", category="equity_candidate", exchange_code="Q")
                  for k in changes}
        path = f.root / "batch.db"
        book = ids.observe(path, NEXT, issues)
        owner = SimpleNamespace(data_root=f.root, path=path, identities=book, identity_day=NEXT,
                                identity_missing=False, directory_error=False, blocked=lambda *_: False,
                                universe={"s": book}, baseline={"s": BASE})

        def receive(*args, **kwargs):
            archive = {}
            for symbol, override in changes.items():
                entry = dict(f.quote, securityId=book["s:" + symbol].sid, time=NEXT + " 16:00:02")
                archive[symbol] = dict(entry, **override)
            save_json(self.archive, archive)  # The archive advanced during the request.
            return b"\n".join(fixture.observation().replace(b"AAPL", k.encode()) for k in changes), {}

        f.feed.get.side_effect = receive
        with store.connect(path, write=True) as db:
            early = [replace(f.early, ticker=k) for k in book]
            refs = [replace(f.ref, ticker=k) for k in book]
            self.assertEqual(store.append(db, NEXT, early, set(book)), len(changes))
            volume_review.reconcile(owner, db, NEXT, refs, f.feed, 100)
            confirmed = {key for key, in db.execute("SELECT ticker FROM volume_proofs")}
            self.assertEqual(set(book) - confirmed, {"s:LATE", "s:ZERO", "s:DIFF"})
        f.feed.get.assert_called_once()

    def test_third_stage_network_failure_resumes_once_and_keeps_the_final_checkpoint(self):
        f = self.f
        review = {}
        f.feed.get.side_effect = [Unavailable("first"), Unavailable("second"), (fixture.observation(), {})]
        f.feed.retry_at = int(utc("2026-12-29T07:30").timestamp()) + 0.5

        def run(hour, step=3):
            now = utc("2026-12-29T" + hour)
            plan = SessionPlan(f.owner, f.db, NEXT, session_close(NEXT), now, None)
            plan.references = [f.ref]
            f.owner.review_day(f.db, NEXT, step, review, int(now.timestamp()), not review,
                               plan, f.feed, live=True)
            self.assertEqual(review["step"], step)
            self.assertEqual(review["market"], "ready")
            return f.feed.get.call_count

        self.assertEqual(run("06:00"), 1)
        self.assertEqual(run("07:30:00"), 1)
        f.feed.blocked.add("腾讯收盘")
        self.assertEqual(run("07:30:01"), 1)
        f.feed.blocked.clear()
        self.assertEqual(run("07:31"), 2)
        self.assertEqual(run("11:00"), 2)
        self.assertEqual(review["volumeConfirmed"], 0)
        self.assertIn(f.key, review["conflicts"])
        self.assertEqual(run("13:30", step=4), 3)
        self.assertEqual(review["volumeConfirmed"], 1)
        self.assertNotIn(f.key, review["conflicts"])

    def test_interrupted_tail_uses_codes_not_offsets_and_never_replays_earlier_disagreements(self):
        f = self.f
        path = f.root / "resume.db"
        directory = {f"s:S{n:03d}": dict(name=f"Test {n}", category="equity_candidate", exchange_code="Q")
                     for n in range(77)}
        book = ids.observe(path, NEXT, directory)
        owner = SimpleNamespace(data_root=f.root, path=path, identities=book, identity_day=NEXT,
                                identity_missing=False, directory_error=False, blocked=lambda *_: False,
                                universe={"s": book}, baseline={"s": BASE})
        refs = [replace(f.ref, ticker=k) for k in book]

        def accepted(symbol):
            return fixture.observation().replace(b"AAPL", symbol.encode())

        f.feed.get.side_effect = [(accepted("S000"), {}), Unavailable("interrupted"),
                                  (accepted("S075") + b"\n" + accepted("S076"), {})]
        with store.connect(path, write=True) as db:
            early = [replace(f.early, ticker=k) for k in book]
            self.assertEqual(store.append(db, NEXT, early, set(book)), len(directory))

            def run(stamp, scheduled=False):
                return volume_review.checkpoint(owner, db, NEXT, refs, f.feed, stamp,
                                                volume_review.PendingRanges({}), 3, scheduled)

            self.assertEqual(run(100, True), 1)
            self.assertIsNone(run(3699))
            self.assertEqual(run(3700), 2)
            self.assertIsNone(run(8000))
            self.assertEqual({k for k, in db.execute("SELECT ticker FROM volume_proofs")},
                             {"s:S000", "s:S075", "s:S076"})
        self.assertEqual(f.feed.get.call_count, 3)
        self.assertEqual(f.feed.get.call_args.args[1].split("q=")[1], "usS075,usS076")

    def test_normal_disagreement_does_not_schedule_extra_requests(self):
        f = self.f
        f.feed.get.return_value = fixture.observation(12344), {}
        for stamp, scheduled, result in ((100, True, 0), (8000, False, None)):
            self.assertEqual(volume_review.checkpoint(f.owner, f.db, NEXT, [f.ref], f.feed, stamp,
                                                      volume_review.PendingRanges({}), 3, scheduled), result)
        f.feed.get.assert_called_once()
