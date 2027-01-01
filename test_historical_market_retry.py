"""Overdue date-specific market files never reopen a previous trading screen."""
from dataclasses import replace
from datetime import timedelta
from email.utils import format_datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_review
import daily_sources as source
import daily_store as store
from daily_update import DailyUpdater, SessionPlan, calendar, metadata, remember
import market_recovery
import security_master as ids
from test_feed_budget import response
import test_market_recovery as expansion
import test_preview_recheck as preview
from test_updates import make_bar, utc


BASE, EARLIER, DAY, LATEST = "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"
NOW = utc("2027-01-04T21:30")
STAMP = int(NOW.timestamp())
MARK = "historical_market:" + DAY


class HistoricalMarket(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(self.path, write=True))
        self.cache = self.path.parent / "incoming"
        self.cache.mkdir(parents=True)
        self.file = self.cache / (DAY + ".parquet")
        self.clock = self.enterContext(patch("daily_sources.time.time", return_value=STAMP))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("unexpected network")))
        self.schedule = calendar(BASE, NOW)[0]
        self.review = dict(step=4, market="waiting", checked=STAMP - 3600, retry=STAMP)

    def setup_market(self, count=2):
        self.keys = [f"s:S{i:04}" for i in range(count)]
        self.directory = {k: dict(name=f"Sample Corporation {i}", category="equity_candidate", exchange_code="Q")
                          for i, k in enumerate(self.keys)}
        for day in (BASE, EARLIER, DAY, LATEST):
            self.book = ids.observe(self.path, day, self.directory)
        self.snap = SimpleNamespace(dbfile=self.path, data_dir=self.root, baseline={"s": BASE, "i": BASE},
                                    original={k: dict(last=BASE) for k in self.keys})
        remember(self.db, "directory_day", LATEST)
        with self.db:
            self.db.executemany("INSERT INTO runs VALUES(?,10,0,NULL,'',0)", [(x,) for x in (BASE, EARLIER, DAY)])
        close_review.save(self.db, DAY, self.review)

    def pack(self, day=DAY, keys=None):
        target = self.root / "sample.parquet"
        with duckdb.connect() as con:
            con.execute("""COPY (SELECT unnest(?) AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                         10 AS open, 15 AS high, 9 AS low, 11 AS close, 12345 AS volume)
                         TO ? (FORMAT PARQUET)""", [[k[2:] for k in keys or self.keys], day, str(target)])
        return target.read_bytes()

    def feed(self, *replies):
        stop = Mock()
        stop.wait.return_value = stop.is_set.return_value = False
        client = source.Feeds(stop, self.cache)
        client.client.get = Mock(side_effect=replies)
        self.addCleanup(client.close)
        return client

    def job(self, client):
        return DailyUpdater(self.snap, lambda: None, directory=self.directory, feeds=lambda *_: client)

    def probe(self, client, elapsed=0, *, job=None):
        job = job or self.job(client)
        self.clock.return_value = STAMP + elapsed
        runs = {r["day"]: r for r in self.db.execute("SELECT * FROM runs")}
        job.retry_market(self.db, client, self.schedule, LATEST, NOW + timedelta(seconds=elapsed), runs, [])
        self.assertEqual(job.next_tick, 0)
        return job

    def test_new_session_first_then_one_old_file_fills_a_large_transport_gap(self):
        self.setup_market(479)
        with self.db:
            self.db.execute("UPDATE runs SET retry=? WHERE day=?", (STAMP, DAY))
            self.db.executemany("INSERT INTO checked VALUES(?,?,?,?,0)", [
                (DAY, key, "quote_problem", "failed" if i < 270 else "blocked") for i, key in enumerate(self.keys)])
        client = self.feed(response(self.pack(LATEST)), response(self.pack()))
        job = self.job(client)
        self.assertTrue(job.run(NOW))
        self.assertEqual([call.args[0] for call in client.client.get.call_args_list],
                         [source.MARKET_URL.format(d) for d in (LATEST, DAY)])
        self.assertEqual(job.status()["stocks"], 479)
        self.assertEqual(job.status()["empty"], 0)
        self.assertFalse(job.gaps(self.db, DAY))
        self.assertEqual(close_review.read(self.db, DAY), self.review)
        self.assertFalse(self.db.execute("SELECT 1 FROM checked WHERE day=?", (DAY,)).fetchone())
        self.assertEqual(job.next_tick, utc("2027-01-04T23:00").timestamp())
        self.probe(self.feed(), 86400)

    def test_stopped_session_respects_retry_empty_failure_and_restart(self):
        self.setup_market()
        first = self.feed(response(b"", 404))
        self.probe(first)
        self.assertEqual(first.attempts, 1)
        self.probe(self.feed(), 3599)
        bad = self.feed(response(self.pack(EARLIER)))
        with self.assertLogs("daily", "WARNING"):
            self.probe(bad, 3600)
        self.assertEqual(bad.attempts, 1)
        job = self.probe(self.feed(), 86400)
        self.assertEqual(job.gaps(self.db, DAY), set(self.keys))
        self.assertEqual(json.loads(metadata(self.db, MARK))["attempt"], 2)
        self.assertIsNone(self.db.execute("SELECT retry FROM runs WHERE day=?", (DAY,)).fetchone()[0])
        self.assertFalse(self.db.execute("SELECT 1 FROM checked WHERE day=?", (DAY,)).fetchone())
        # A second reservation may have survived a crash after the local transfer.
        self.file.write_bytes(self.pack())
        job = self.probe(self.feed(), 86401)
        self.assertFalse(job.gaps(self.db, DAY))

    def test_unchanged_and_unreadable_files_never_trigger_another_download(self):
        self.setup_market()
        k = self.keys[0]
        store.append(self.db, DAY, [make_bar(k, DAY)], {k}, book=self.book)
        before = store.read_rows(k, path=self.path)
        self.file.write_bytes(b"not a market file")
        self.probe(self.feed())
        self.assertEqual(self.file.read_bytes(), b"not a market file")
        self.assertFalse(metadata(self.db, MARK))
        self.file.unlink()
        original = self.pack(keys=[k])
        client = self.feed(response(original))
        self.probe(client)
        self.assertEqual(client.attempts, 1)
        job = self.probe(self.feed(), 86400)
        self.assertEqual(self.file.read_bytes(), original)
        self.assertEqual(store.read_rows(k, path=self.path), before)
        self.assertEqual(job.gaps(self.db, DAY), {self.keys[1]})

    def test_multiple_days_share_one_slot_and_do_not_overwrite_each_other(self):
        self.setup_market()
        close_review.save(self.db, EARLIER, dict(self.review, retry=STAMP - 60))
        client = self.feed(response(b"", 404))
        self.probe(client)
        self.assertEqual(client.client.get.call_args.args[0], source.MARKET_URL.format(EARLIER))
        self.assertFalse(metadata(self.db, MARK))
        second = self.feed(response(self.pack()))
        job = self.probe(second, 3601)
        self.assertEqual(second.client.get.call_args.args[0], source.MARKET_URL.format(DAY))
        self.assertFalse(job.gaps(self.db, DAY))
        self.assertEqual(job.gaps(self.db, EARLIER), set(self.keys))
        job = self.probe(self.feed(response(self.pack(EARLIER))), 3602)
        self.assertFalse(job.gaps(self.db, EARLIER))

    def test_conflicts_stay_local_and_new_listings_or_confirmed_zeros_cost_no_call(self):
        self.setup_market(7)
        empty, new, disputed, wrong, quote, retained, good = self.keys
        sid = self.book[quote].sid
        with self.db:
            self.db.executemany("INSERT INTO checked VALUES(?,?,?,?,?)", [
                (DAY, empty, "quote", "empty", STAMP), (DAY, empty, "quote_sid", self.book[empty].sid, STAMP),
                (DAY, quote, "quote_rejection", json.dumps([sid, ["price_or_size"]]), 0)])
        close_review.save(self.db, DAY, dict(self.review, conflicts={disputed: "unresolved"}))
        job = self.job(client := self.feed(response(self.pack())))
        job.first_seen[new] = LATEST
        job.identities[wrong] = replace(job.identities[wrong], exchange_code="N")
        job._history_close(self.db, DAY, retained, self.book[retained].sid, [22, 12345], STAMP-3600)
        self.probe(client, job=job)
        self.assertEqual(job.gaps(self.db, DAY), set(self.keys) - {good, new})
        self.assertEqual(store.read_rows(good, path=self.path)[0][-1], "marketparquet")
        self.assertFalse(store.read_rows(new, path=self.path))
        self.assertTrue(metadata(self.db, MARK))
        self.assertEqual(job._history_close(self.db, DAY, retained, self.book[retained].sid, None, None), [22, 12345])

    def test_no_requests_for_ineligible_sessions_or_only_held_listings(self):
        self.setup_market(3)
        for changes in (dict(step=2), dict(market="ready"), dict(market="installed"),
                        dict(retry=STAMP + 1), dict(retry=0), dict(retry=True)):
            close_review.save(self.db, DAY, dict(self.review, **changes))
            self.probe(self.feed())
        close_review.save(self.db, DAY, self.review)
        self.probe(self.feed(), 31 * 86400)
        client = self.feed()
        job = self.job(client)
        halted, empty, new = self.keys
        job.first_seen[new] = LATEST
        with self.db:
            self.db.executemany("INSERT INTO checked VALUES(?,?,?,?,?)", [
                (DAY, empty, "quote", "empty", STAMP), (DAY, empty, "quote_sid", self.book[empty].sid, STAMP)])
        issue = self.book[halted]
        proof = dict(sid=issue.sid, name=issue.name, symbol=halted[2:], start=DAY, day=DAY, code="T12")
        remember(self.db, "halts:" + DAY, json.dumps(dict(proofs={halted: proof})))
        plan = SessionPlan(job, self.db, DAY, self.schedule[DAY], NOW, None)
        self.assertEqual(plan.halted, {halted})
        self.probe(client, job=job)
        self.assertFalse(metadata(self.db, MARK))
        self.assertFalse(client.attempts)

    def test_missing_original_directory_or_changed_review_cannot_authorize_rows(self):
        self.setup_market()
        job = self.job(client := self.feed())
        with patch("market_recovery.ids.directory", return_value=("", {})):
            self.probe(client, job=job)
        self.assertFalse(client.attempts)

        def changed(*args, **kwargs):
            close_review.save(self.db, DAY, dict(self.review, conflicts={self.keys[0]: "late objection"}))
            return response(self.pack())

        client.client.get.side_effect = changed
        self.probe(client, job=job)
        self.assertEqual(job.gaps(self.db, DAY), set(self.keys))
        job = self.probe(self.feed(), 1)
        self.assertEqual(job.gaps(self.db, DAY), {self.keys[0]})

    def test_http_limits_are_shared_with_market_only_and_survive_a_restart(self):
        self.setup_market()
        for i, status in enumerate((403, 429, 503)):
            elapsed = 1000 * i
            self.clock.return_value = STAMP + elapsed
            limited = response(b"", status)
            limited.headers["Retry-After"] = format_datetime(NOW + timedelta(seconds=elapsed + 600), usegmt=True)
            with self.assertRaises(source.Unavailable):
                self.feed(limited).stocks(LATEST, self.keys)
            held = self.feed(response(b"quote"), response(b"daily"))
            self.probe(held, elapsed + 599)
            self.assertEqual(held.attempts, 0)
            self.assertFalse(metadata(self.db, MARK))
            self.assertEqual(held.get("腾讯收盘", "unused")[0], b"quote")
            self.assertEqual(held.get("腾讯日线", "unused")[0], b"daily")
        self.probe(self.feed(response(self.pack())), 2600)
        self.assertEqual(json.loads(metadata(self.db, MARK))["attempt"], 1)

    def test_invalid_headers_do_not_delay_a_later_process(self):
        for value in ("9" * 12345, "not a timestamp", "9" * 100, "１８０", "-1", "1.0", True, None):
            self.assertEqual(source._retry_at(value), 0)
            limited = response(b"", 503)
            limited.headers["Retry-After"] = value
            with self.assertRaises(source.Unavailable):
                self.feed(limited).get("MarketParquet", "unused")
            self.assertEqual(self.feed().request_info("MarketParquet")["retryAt"], 0)

    def test_interruption_is_reserved_but_a_no_send_restores_the_first_attempt(self):
        self.setup_market()
        with self.assertRaises(source.Paused):
            self.probe(self.feed(source.Paused()))
        first = metadata(self.db, MARK)
        self.assertEqual(json.loads(first), {"at": STAMP, "attempt": 1})
        self.probe(self.feed(), 3599)
        client = self.feed()
        client.next_time["MarketParquet"] = 101
        limited = response(b"", 503)
        limited.headers["Retry-After"] = "600"

        def sibling_limit(_):
            with self.assertRaises(source.Unavailable):
                self.feed(limited).get("MarketParquet", "unused")
            return False

        client.stop.wait.side_effect = sibling_limit
        with patch("daily_sources.time.monotonic", return_value=100):
            self.probe(client, 3600)
        client.client.get.assert_not_called()
        self.assertEqual(metadata(self.db, MARK), first)
        self.probe(self.feed(), 4200)
        job = self.probe(self.feed(response(self.pack())), 4201)
        self.assertFalse(job.gaps(self.db, DAY))
        self.assertEqual(json.loads(metadata(self.db, MARK))["attempt"], 2)

    def test_cooldown_never_spends_market_expansion_or_preview_slots(self):
        case = expansion.LateFile()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.feed.blocked.add("MarketParquet")
        self.assertFalse(case.attempt())
        case.feed.get.assert_not_called()
        case.feed.blocked.clear()
        with patch.object(case.feed, "market_expansion", side_effect=source.BatchDeferred("MarketParquet")):
            self.assertFalse(case.attempt())
        self.assertFalse(metadata(case.f.db, "market_expansion_attempt:" + case.f.day))
        self.assertEqual(case.attempt(), 1)
        prev = preview.PreviousPrice()
        self.addCleanup(prev.doCleanups)
        prev.setUp()
        with patch.object(source.Feeds, "market_expansion", side_effect=source.BatchDeferred("MarketParquet")):
            prev.attempt()
        self.assertFalse(metadata(prev.db, "preview_price_attempt:" + preview.DAY))
        self.assertFalse(metadata(prev.db, "preview_price_result:" + preview.DAY))
        prev.attempt()
        self.assertEqual(prev.outcome()["attempt"], 1)

    def test_current_market_failure_or_preflight_disk_error_spends_no_old_slot(self):
        self.setup_market()
        client = self.feed(response(b"", 503))
        with self.assertRaises(source.Unavailable):
            client.stocks(LATEST, self.keys)
        self.probe(client)
        self.assertEqual(client.attempts, 1)
        self.assertFalse(metadata(self.db, MARK))
        client = self.feed()
        with patch.object(client, "stocks", side_effect=PermissionError("cache")):
            self.probe(client)
        self.assertFalse(client.attempts)
        self.assertFalse(metadata(self.db, MARK))
        job = self.probe(self.feed(response(self.pack())))
        self.assertFalse(job.gaps(self.db, DAY))

    def test_missing_former_comparison_file_and_malformed_reservations_are_not_new_opportunities(self):
        self.setup_market()
        for name in ("market_expansion:" + DAY, "market_expansion_attempt:" + DAY, "preview_price_attempt:" + DAY):
            remember(self.db, name, "1")
            self.probe(self.feed())
            self.assertFalse(metadata(self.db, MARK))
            with self.db:
                self.db.execute("DELETE FROM metadata WHERE name=?", (name,))
        for value in ("{}", '{"at":0,"attempt":1}', '{"at":0,"attempt":true}', '"old"'):
            remember(self.db, MARK, value)
            self.probe(self.feed())
            self.assertEqual(metadata(self.db, MARK), value)

    def test_invalid_base_refunds_only_the_local_read_not_a_bad_server_response(self):
        case = expansion.LateFile()
        self.addCleanup(case.doCleanups)
        case.setUp()
        f = case.f
        mark = "market_expansion_attempt:" + f.day
        case.main.write_bytes(b"not a parquet file")
        with self.assertRaises(ValueError):
            case.feed.market_expansion(f.day, f.job.universe["s"])
        plan = f.plan(finalizing=True)
        with self.assertLogs("daily", "WARNING"):
            market_recovery.supplement(plan, case.feed, case.step, 1)
        case.feed.get.assert_not_called()
        self.assertFalse(metadata(f.db, mark))
        case.main.write_bytes(case.original)
        del case.feed.get
        case.feed.client.get = Mock(return_value=response(b"PAR1not a valid responsePAR1"))
        with self.assertLogs("daily", "WARNING"):
            self.assertFalse(case.attempt())
        self.assertEqual(case.feed.attempts, 1)
        self.assertEqual(json.loads(metadata(f.db, mark))["attempt"], 1)
