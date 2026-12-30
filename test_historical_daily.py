"""An inactive session can still have one confirmed trade awaiting its original day row."""
from contextlib import closing
from datetime import timedelta
import json
import sqlite3
from threading import Event
import unittest
from unittest.mock import Mock

import close_review
from daily_sources import Feeds, Unavailable
import daily_store as store
from daily_update import DailyUpdater, calendar, remember
from market_snapshot import Snapshot
import screen_data
import security_master as ids
import test_daily_recovery as recovery
from test_tencent_daily import packet
from test_updates import BASE, NEXT, make_bar, utc


ROLL = utc("2026-12-29T21:35")
RETRY = ROLL + timedelta(days=7)


class HistoricalDaily(unittest.TestCase):
    def setUp(self):
        self.f = f = recovery.RecoveryTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.write_close()
        self.names = {k: dict(name=i.name, category=i.category, exchange_code=i.exchange_code)
                      for k, i in f.job.identities.items()}
        p = f.plan()
        p.save([make_bar(k, NEXT) for k in p.missing if k != f.key])
        for source in ("quote", "daily"):
            p.record([f.key], source, "absent", 1800)
        p.record([f.key], "history", "absent", 40 * 86400)
        with f.db:
            f.db.execute("INSERT INTO runs VALUES(?,10,0,NULL,'',0)", (NEXT,))
        self.feed = Feeds(Event(), f.feed.cache)
        self.addCleanup(self.feed.close)
        self.feed.get = Mock()
        self.feed.history = Mock(return_value=[])
        self.reply()

    def reply(self, *, rows=None, adjusted=False):
        rows = rows if rows is not None else [[NEXT, 10, 11, 12, 9, 12345]]
        data = packet("AAPL.OQ", "Apple Inc.", **{"qfqday" if adjusted else "day": rows})
        body = json.dumps({"code": 0, "data": {"usAAPL.OQ": data}}).encode()
        self.feed.get.return_value = body, {}

    def run_at(self, now):
        # Each run reopens the databases. Other sessions are already complete.
        f = self.f
        schedule, latest, _ = calendar(BASE, now)
        if ids.directory(f.path)[0] < latest:
            ids.observe(f.path, latest, self.names)
        remember(f.db, "directory_day", latest)
        with f.db:
            f.db.executemany("INSERT OR IGNORE INTO runs VALUES(?,9,0,NULL,'',0)", [(d,) for d in schedule])
        close_review.save(f.db, latest, {"step": 4, "market": "ready"})
        job = DailyUpdater(Snapshot(f.path, data_dir=f.root), lambda: None, feeds=lambda *_: self.feed)
        self.assertTrue(job.run(now))
        return job

    def test_rollover_negative_then_exact_seventh_day_across_restarts(self):
        f = self.f
        with f.db:
            f.db.execute("UPDATE runs SET retry=? WHERE day=?", (f.stamp, NEXT))
        self.reply(adjusted=True)
        self.run_at(ROLL)
        self.assertEqual(self.feed.get.call_count, 1)
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))
        self.reply()
        job = self.run_at(RETRY - timedelta(seconds=1))
        self.assertEqual(self.feed.get.call_count, 1)
        self.assertEqual(job.next_tick, RETRY.timestamp())
        self.run_at(RETRY)
        self.assertEqual(self.feed.get.call_count, 2)
        self.assertIn("/usfqkline/get?param=usAAPL.OQ,day," + NEXT, self.feed.get.call_args.args[1])
        self.assertEqual(store.read_rows(f.key, path=f.path)[0][-2:], (12345, "tencent"))
        self.run_at(RETRY + timedelta(minutes=1))
        self.assertEqual(self.feed.get.call_count, 2)
        self.feed.history.assert_not_called()

    def test_upgrade_rechecks_only_the_right_session_and_no_repeat_after_absence(self):
        self.reply(rows=[])
        self.run_at(ROLL)
        self.feed.get.assert_called_once()
        self.run_at(ROLL + timedelta(minutes=1))
        self.feed.get.assert_called_once()
        self.reply()
        self.run_at(RETRY)
        self.assertEqual(self.feed.get.call_count, 2)

    def test_conflicting_original_keeps_the_gap_and_does_not_loop(self):
        self.reply(rows=[[NEXT, 10, 11, 12, 9, 12344]])
        self.run_at(ROLL)
        self.run_at(RETRY)
        self.feed.get.assert_called_once()
        self.assertIn(self.f.key, self.f.job.gaps(self.f.db, NEXT))
        self.assertEqual(self.f.plan().checked[self.f.key, "daily"][0], "mismatch")

    def test_unsupported_or_stale_evidence_cannot_wake_a_stopped_day(self):
        f = self.f
        for changes in ({"securityId": "retired"}, {"volume": 0}, {"time": BASE + " 16:00:00"}):
            f.write_close(**changes)
            self.run_at(ROLL)
        f.write_close()
        self.run_at(utc("2027-01-28T12:00"))
        self.feed.get.assert_not_called()

    def test_day_thirty_is_inclusive_by_new_york_date(self):
        self.run_at(utc("2027-01-28T04:59"))
        self.feed.get.assert_called_once()

    def test_broken_archived_print_does_not_abort_the_current_update(self):
        path = self.f.root / "screening/closing_quotes" / (NEXT + ".json")
        path.write_bytes(b"{")
        with self.assertLogs("daily", "WARNING"):
            self.run_at(ROLL)
        self.activate()
        with self.assertLogs("daily", "WARNING"):
            self.run_at(ROLL + timedelta(minutes=2))
        self.feed.get.assert_not_called()

    def test_missing_quote_receipt_cannot_activate_an_old_daily_absence(self):
        f = self.f
        with f.db:
            f.db.execute("DELETE FROM checked WHERE day=? AND source='quote'", (NEXT,))
        self.run_at(ROLL)
        self.feed.get.assert_not_called()

    def test_preexisting_price_dispute_or_cta_prior_only_cannot_be_overridden(self):
        f = self.f
        sid = f.job.identities[f.key].sid
        for review in ({"conflicts": {f.key: "disputed"}},
                       {"zeroPending": {f.key: {"securityId": sid}}, "zeroNext": RETRY.timestamp()},
                       {"cta": {"day": NEXT, "previous": {
                           f.key: {"securityId": sid, "previous": BASE}}}}):
            close_review.save(f.db, NEXT, review)
            self.run_at(ROLL)
        self.feed.get.assert_not_called()

    def test_already_filled_or_invalidated_receipts_do_not_trigger_another_request(self):
        f = self.f
        for source, result in (("quote", "empty"), ("quote", "mismatch"),
                               ("daily", "mismatch"), ("daily", "close_conflict"), ("daily", "invalid")):
            with f.db:
                f.db.execute("UPDATE checked SET result='absent' WHERE source IN ('quote','daily')")
                f.db.execute("UPDATE checked SET result=? WHERE source=?", (result, source))
            self.run_at(ROLL)
        f.plan().save([make_bar(f.key, NEXT)])
        self.run_at(RETRY)
        self.feed.get.assert_not_called()

    def test_current_classification_cannot_replace_the_dated_category(self):
        f = self.f
        ids.observe(f.path, "2026-12-29", self.names)
        with closing(sqlite3.connect(ids.path_for(f.path))) as db, db:
            db.execute("UPDATE observations SET observed_category='preferred' WHERE day=? AND ticker=?",
                       (NEXT, f.key))
        self.run_at(ROLL)
        self.feed.get.assert_not_called()
        with closing(sqlite3.connect(ids.path_for(f.path))) as db, db:
            db.execute("""UPDATE observations SET observed_category=CASE WHEN day=? THEN 'other'
                ELSE 'preferred' END WHERE ticker=?""", (NEXT, f.key))
        self.run_at(ROLL)
        self.feed.get.assert_called_once()

    def test_network_failure_keeps_the_original_absence_and_backs_off(self):
        self.feed.get.side_effect = Unavailable("offline")
        with self.assertLogs("daily", "WARNING"):
            self.run_at(ROLL)
        self.run_at(ROLL + timedelta(minutes=1))
        self.feed.get.assert_called_once()
        self.assertEqual(self.f.plan().checked[self.f.key, "daily"][0], "absent")
        self.feed.get.side_effect = None
        self.run_at(ROLL + timedelta(hours=6))
        self.assertEqual(self.feed.get.call_count, 2)

    def test_halt_proof_and_reissued_ticker_prevent_reactivation(self):
        f = self.f
        sid = f.job.identities[f.key].sid
        proof = dict(day=NEXT, start=BASE, name="Apple Inc.", symbol="AAPL", sid=sid, code="T12")
        remember(f.db, "halts:" + NEXT, json.dumps({"proofs": {f.key: proof}}))
        self.run_at(ROLL)
        self.feed.get.assert_not_called()
        remember(f.db, "halts:" + NEXT, '{"proofs":{}}')
        self.names[f.key]["name"] = "Replacement Stock"
        day = "2026-12-30"
        ids.observe(f.path, day, self.names)
        ids.resolve(f.path, f.key, expected_id=sid, expected_name="Replacement Stock", effective=day,
                    new_issue=True, evidence="https://example.test/reissue")
        self.run_at(RETRY)
        self.feed.get.assert_not_called()

    def test_dated_and_current_market_must_still_agree(self):
        f = self.f
        with closing(sqlite3.connect(ids.path_for(f.path))) as db, db:
            db.execute("UPDATE observations SET observed_exchange='N' WHERE day=? AND ticker=?", (NEXT, f.key))
        self.run_at(ROLL)
        self.feed.get.assert_not_called()

    def test_independent_receipts_keep_normal_primary_tolerances(self):
        f = self.f
        for i, pair in enumerate(([], [11, 13000], [15, 12345], [11, 12346])):
            with f.db:
                f.job._history_close(f.db, NEXT, f.key, f.job.identities[f.key].sid, pair, f.stamp + i)
            self.run_at(ROLL)
            self.assertEqual(self.feed.get.call_count, int(i == 3))

    def nasdaq_receipt(self, volume, hour):
        f = self.f
        with f.db:
            f.job._history_close(f.db, NEXT, f.key, f.job.identities[f.key].sid,
                                 [11, volume], utc(f"{NEXT}T{hour}:30").timestamp())

    def activate(self):
        with self.f.db:
            self.f.db.execute("UPDATE runs SET retry=? WHERE day=?", (self.f.stamp, NEXT))

    def test_active_rollover_cannot_clear_a_material_objection_on_a_normal_request(self):
        f = self.f
        f.write_nasdaq(13000)
        self.activate()
        self.run_at(ROLL)
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))
        # The earlier countercheck outlives the rotating file and the day-level retry.
        f.write_nasdaq(12345, day="2026-12-29")
        self.run_at(ROLL + timedelta(hours=1))
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))
        self.assertIn((f.key, "history_close"), f.plan().checked)

    def test_active_rollover_keeps_normal_day_tolerance(self):
        self.nasdaq_receipt(12346, 22)
        self.activate()
        self.run_at(ROLL)
        self.assertNotIn(self.f.key, self.f.job.gaps(self.f.db, NEXT))

    def test_active_rollover_without_any_print_can_still_receive_an_original_bar(self):
        f = self.f
        f.write_close(time=BASE + " 16:00:01")
        self.activate()
        self.run_at(ROLL)
        self.assertNotIn(f.key, f.job.gaps(f.db, NEXT))

    def test_active_rollover_uses_the_actual_bar_without_archived_tencent_print(self):
        f = self.f
        f.write_close(time=BASE + " 16:00:01")
        self.nasdaq_receipt(13000, 22)
        self.activate()
        self.run_at(ROLL)
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))
        self.nasdaq_receipt(12345, 23)
        self.activate()
        self.run_at(ROLL + timedelta(hours=9))
        self.assertNotIn(f.key, f.job.gaps(f.db, NEXT))

    def test_active_rollover_checks_for_a_late_objection_before_append(self):
        f = self.f
        self.activate()

        def replace_source(*args, **kwargs):
            f.write_nasdaq(13000)
            return self.feed.get.return_value

        self.feed.get.side_effect = replace_source
        self.run_at(ROLL)
        self.feed.get.assert_called_once()
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))

    def test_upgrade_checks_original_batch_even_without_a_stored_countercheck(self):
        f = self.f
        f.write_nasdaq(13000)
        self.run_at(ROLL)
        self.feed.get.assert_not_called()
        # A damaged or rolled batch cannot erase a previously seen objection.
        (f.path.parent / "market_caps/source.json").write_bytes(b"{")
        self.run_at(ROLL + timedelta(minutes=1))
        f.write_nasdaq(12345, day="2026-12-29")
        self.run_at(ROLL + timedelta(minutes=2))
        self.feed.get.assert_not_called()
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))
        f.write_nasdaq(12345, hour=23)
        self.run_at(ROLL + timedelta(minutes=3))
        self.feed.get.assert_called_once()
        self.assertNotIn(f.key, f.job.gaps(f.db, NEXT))

    def test_newer_batch_can_veto_an_earlier_agreement(self):
        self.nasdaq_receipt(12345, 21)
        self.f.write_nasdaq(13000, hour=22)
        self.run_at(ROLL)
        self.feed.get.assert_not_called()

    def test_unreadable_original_must_not_be_treated_as_no_countercheck(self):
        f = self.f
        f.write_nasdaq(13000)
        path = f.path.parent / "market_caps/source.json"
        original = screen_data.read_json(path)
        for bad in (b"", b"{", json.dumps(dict(original, sha256="broken")).encode()):
            path.write_bytes(bad)
            self.run_at(ROLL)
        self.feed.get.assert_not_called()
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))

    def test_equal_time_counterevidence_needs_a_strictly_later_correction(self):
        f = self.f
        self.nasdaq_receipt(12345, 22)
        f.write_nasdaq(13000, hour=22)
        self.run_at(ROLL)
        f.write_nasdaq(12345, hour=22)
        self.run_at(ROLL + timedelta(minutes=1))
        self.feed.get.assert_not_called()
        f.write_nasdaq(12345, hour=23)
        self.run_at(ROLL + timedelta(minutes=2))
        self.feed.get.assert_called_once()
        self.assertNotIn(f.key, f.job.gaps(f.db, NEXT))

    def test_restored_older_batch_does_not_supersede_a_newer_agreement(self):
        f = self.f
        self.nasdaq_receipt(12345, 23)
        f.write_nasdaq(13000, hour=22)
        self.run_at(ROLL)
        self.feed.get.assert_called_once()
        self.assertNotIn(f.key, f.job.gaps(f.db, NEXT))

    def test_original_batch_uses_the_dated_name_after_same_sid_rename(self):
        f = self.f
        ids.observe(f.path, "2026-12-29", self.names)
        with closing(sqlite3.connect(ids.path_for(f.path))) as db, db:
            db.execute("UPDATE observations SET observed_name='Renamed Corp' WHERE day=? AND ticker=?",
                       ("2026-12-29", f.key))
        f.write_nasdaq(13000)
        self.run_at(ROLL)
        self.feed.get.assert_not_called()

    def test_new_nasdaq_objection_during_request_prevents_append(self):
        f = self.f
        f.write_nasdaq(12345)

        def revise(*args, **kwargs):
            f.write_nasdaq(13000, hour=23)
            return self.feed.get.return_value

        self.feed.get.side_effect = revise
        self.run_at(ROLL)
        self.feed.get.assert_called_once()
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))
        self.assertEqual(f.plan().checked[f.key, "daily"][0], "absent")

    def test_malformed_countercheck_never_enables_a_bar_or_interrupts_updates(self):
        f = self.f
        sid = f.job.identities[f.key].sid
        for pair in (None, [11], [11, 12345.5], [float("nan"), 12345], [True, 12345]):
            with f.db:
                f.db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,'history_close',?,0)",
                             (NEXT, f.key, json.dumps([sid, f.stamp, pair])))
            with self.assertLogs("daily", "WARNING"):
                self.run_at(ROLL)
        with f.db:
            f.db.execute("UPDATE checked SET result=? WHERE source='history_close'",
                         (json.dumps([sid, "bad_time", [11, 12345]]),))
        with self.assertLogs("daily", "WARNING"):
            self.run_at(ROLL)
        with f.db:
            f.db.execute("UPDATE checked SET result='[' WHERE source='history_close'")
        with self.assertLogs("daily", "WARNING"):
            self.run_at(ROLL)
        self.feed.get.assert_not_called()

    def test_no_overwrite_when_archive_changes_during_request(self):
        f = self.f

        def revise(*args, **kwargs):
            f.write_close(volume=12346)
            return self.feed.get.return_value

        self.feed.get.side_effect = revise
        with self.assertLogs("daily", "WARNING"):
            self.run_at(ROLL)
        self.assertIn(f.key, f.job.gaps(f.db, NEXT))

    def test_two_days_share_one_extra_call_per_pass_in_due_order(self):
        f = self.f
        other = "2026-12-29"
        ids.observe(f.path, other, self.names)
        root = f.root / "screening/closing_quotes"
        row = screen_data.read_json(root / (NEXT + ".json"))["AAPL"]
        screen_data.save_json(root / (other + ".json"),
                              {"AAPL": dict(row, asof=other, time=other + " 16:00:01")})
        with f.db:
            f.db.execute("INSERT INTO runs VALUES(?,10,0,NULL,'',0)", (other,))
            f.db.executemany("INSERT INTO checked VALUES(?,?,?,'absent',?)",
                             [(other, f.key, src, int(ROLL.timestamp())) for src in ("quote", "daily")])
            f.db.execute("INSERT INTO checked VALUES(?,?,'history','absent',?)",
                         (other, f.key, int(RETRY.timestamp()) + 1000))
        now = ROLL + timedelta(days=1)
        job = self.run_at(now)
        self.feed.get.assert_called_once()
        self.assertIn(NEXT, self.feed.get.call_args.args[1])
        self.assertEqual(job.next_tick, now.timestamp() + 60)
        self.reply(rows=[[other, 10, 11, 12, 9, 12345]])
        self.run_at(now + timedelta(minutes=1))
        self.assertEqual(self.feed.get.call_count, 2)
        self.assertEqual([r[0] for r in store.read_rows(f.key, path=f.path)], [NEXT, other])
