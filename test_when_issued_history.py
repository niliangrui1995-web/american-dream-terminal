"""Two synthetic when-issued sessions, from dated exchange receipts to screen inputs."""
from decimal import Decimal
import gzip
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import close_preview
import close_review
import cta_review
import cta_summary
import daily_store as store
from daily_update import DailyUpdater, SessionPlan
from market_sessions import session_close
from market_snapshot import Snapshot
import point_in_time
from price_basis import QuoteBasis
from screener import ActionsPending
import screen_data
import screen_inputs
import security_master as ids
from test_cta_summary import file, group
from test_screen_data import save_events
from test_updates import fixture, utc


FIRST, DAY = "2026-12-29", "2026-12-30"
KBR, TZIC = "s:KBR.V", "s:TZIC.V"
EXPECTED = {KBR: (7, 9, 7, 8, 108), TZIC: (11, 13, 10, 12, 209)}
PREVIOUS = {KBR: 6, TZIC: 11.5}


def tape():
    lines = []
    for key, (opening, high, low, close, volume) in EXPECTED.items():
        for i, line in enumerate(group(cta_review.WI[key][2], previous=False)):
            fields = line.split(",")
            if i % 3 == 0:
                fields[7:10] = [f"{n:.6f}" for n in (close, high, low)]
                fields[11] = f"{volume:.6f}"
            elif i % 3 == 1 and key == KBR:
                # The same positive-volume venue corroborates the daily open in all four batches.
                fields[5] = "ARCA"
                fields[7:11] = ["7.000000"] * 4
            elif i % 3 == 2:
                venue_low, venue_open = (6.75, 6.75) if key == KBR else (low, opening)
                fields[7:12] = [f"{n:.6f}" for n in (close, high, venue_low, venue_open, volume - 2)]
            lines.append(",".join(fields))
    return file(lines, "Wed Dec 30 20:45:00 EST 2026 prod")


def nyse(key):
    name, _, _, symbol, cusip = cta_review.WI[key]
    opening, high, low, close, volume = map(str, EXPECTED[key])
    row = dict(date=DAY.replace("-", "/"), open=opening, high=high, low=low, close=close, volume=volume)
    quote = dict(desc=name.replace(",", "").replace(".", "").upper(), exchg="NYSE", dispname=symbol,
                 cusip=cusip, time="Wednesday, December 30, 2026 07:00:00 PM ET",
                 open=opening, high=high, low=low, last=close, volume="0")
    if key == TZIC:
        quote.update(open=None, high=None, low=None)
    return dict(quote=quote, quoteHistory=dict(symbol=symbol, historyList=[row]))


class DatedOpeningTests(unittest.TestCase):
    targets = {"KBRw": "NYSE", "TZICw": "NYSE"}

    def parse(self, data):
        return cta_summary.parse(data, DAY, self.targets, history_symbols=set(self.targets))

    def verify(self, key, data):
        mark = self.parse(tape())[cta_review.WI[key][2]]
        return cta_review.confirm_nyse(json.dumps(data).encode(), key, DAY, mark)

    def test_opt_in_is_not_an_open_or_permission_to_use_a_primary_low(self):
        self.assertEqual(set(cta_summary.parse(tape(), DAY, self.targets)), {"TZICw"})
        record = self.parse(tape())["KBRw"]
        self.assertIsNone(record.open)
        self.assertEqual(record.opening_witnesses, (("ARCA", Decimal(7)),))
        self.assertEqual(self.verify(KBR, nyse(KBR)), (Decimal(7), "quote_and_history", "ARCA"))
        self.assertEqual(self.verify(TZIC, nyse(TZIC)), (Decimal(11), "history", "NYSE"))
        for val in ("6.75", "7.00001", "8"):
            data = nyse(KBR)
            data["quote"]["open"] = val
            data["quoteHistory"]["historyList"][0]["open"] = val
            self.assertIsNone(self.verify(KBR, data))

    def test_only_stable_same_venue_positive_current_open_can_corroborate(self):
        # Keep the file valid and the other security independent of every edit.
        for edits in (
            [(1, 5, "FINRA")], [(4, 10, "7.001000")], [(8, 9, "6.740000")],
            [(11, 8, "9.010000")], [(5, 7, "8.010000")], [(2, 6, "_12/29/2026")],
            [(i, 6, "_12/29/2026") for i in (1, 4, 7, 10)],
            [(i, 10, "6.750000") for i in (1, 4, 7, 10)],
            [(i, 9, "6.740000") for i in (2, 5, 8, 11)],
            [(i, 7, "7.990000") for i in (2, 5, 8, 11)],
            [(i, 8, "9.010000") for i in (2, 5, 8, 11)],
            [(i, 11, "0.000000" if i % 3 == 1 else "108.000000") for i in range(12) if i % 3],
        ):
            lines = tape().decode().splitlines()
            for i, col, value in edits:
                row = lines[i+2].split(",")
                row[col] = value
                lines[i+2] = ",".join(row)
            with self.subTest(edits=edits):
                self.assertEqual(set(self.parse("\n".join(lines).encode())), {"TZICw"})

    def test_missing_duplicate_wrong_day_or_mismatched_history(self):
        for key in EXPECTED:
            entry = nyse(key)["quoteHistory"]["historyList"][0]
            for rows in ([], [dict(entry, date=FIRST)], [entry, dict(entry, date=DAY)],
                         [dict(entry, open="7.1")], [dict(entry, low="6")], [dict(entry, high="19")],
                         [dict(entry, close="7.99")], [dict(entry, volume="108.000001")]):
                src = nyse(key)
                src["quoteHistory"]["historyList"] = rows
                with self.subTest(key=key, rows=rows):
                    self.assertIsNone(self.verify(key, src))

    def test_quote_presence_and_temporal_identity_cannot_be_relaxed(self):
        for key in EXPECTED:
            for edit in (dict(time="Wednesday, December 30, 2026 03:59:59 PM ET"),
                         dict(time="Thursday, December 31, 2026 07:00:00 PM ET"),
                         dict(cusip="wrong"), dict(exchg="ARCA"), dict(last="8.1"), dict(volume="1")):
                obj = nyse(key)
                obj["quote"].update(edit)
                self.assertIsNone(self.verify(key, obj))
            for index, field in enumerate(("open", "high", "low")):
                obj = nyse(key)
                del obj["quote"][field]
                self.assertIsNone(self.verify(key, obj))
                obj = nyse(key)
                obj["quote"][field] = str(EXPECTED[key][index]) if key == TZIC else None
                self.assertIsNone(self.verify(key, obj))
        data = nyse(KBR)
        data["quote"].update(open=None, high=None, low=None)
        self.assertIsNone(self.verify(KBR, data))
        data = nyse(TZIC)
        data["quote"]["volume"] = "209"
        self.assertIsNone(self.verify(TZIC, data))


class WhenIssuedHistory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = fixture(self.root)["s"][0]
        self.home = self.root / "screening"
        self.home.mkdir()
        path = self.root / "updates/daily.sqlite3"
        self.db = self.enterContext(store.connect(path, write=True))
        directory = {
            "s:AAPL": dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
            "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N"),
            "s:KBR": dict(name="KBR, Inc. Common Stock", category="equity_candidate", exchange_code="N"),
        }
        ids.observe(path, "2026-12-28", directory)
        for key in EXPECTED:
            directory[key] = dict(name=cta_review.WI[key][0] + " Common Stock When-Issued",
                                  category="equity_candidate", exchange_code="N")
        self.first = ids.observe(path, FIRST, directory)
        initial = [store.DailyBar(key, FIRST, c, c, c, c, 100, "cta_nyse") for key, c in PREVIOUS.items()]
        self.assertEqual(store.append(self.db, FIRST, initial, set(EXPECTED)), 2)
        ids.observe(path, DAY, directory)
        self.old = Snapshot(path, data_dir=self.root)
        self.job = DailyUpdater(self.old, lambda: None, directory=directory)
        self.job._apply_directory()
        self.responses = {"KBR/I": nyse(KBR), "TZIC/I": nyse(TZIC)}
        self.client = SimpleNamespace(
            consolidated=Mock(return_value=tape()), closing_batches=[],
            nyse_when_issued=Mock(side_effect=lambda s: json.dumps(self.responses[s]).encode()))
        self.plan(3).record(EXPECTED, "daily", "absent", 3600)

    def plan(self, step):
        now = utc("2026-12-31T06:00" if step == 3 else "2026-12-31T13:30")
        return SessionPlan(self.job, self.db, DAY, session_close(DAY), now, None,
                           checkpoint=True, finalizing=step == 4)

    def check(self, step, added):
        plan = self.plan(step)
        cta_review.check(plan, self.client, close_review.read(self.db, DAY), step)
        self.assertEqual(plan.added, added)
        return close_review.read(self.db, DAY)["cta"]

    def gaps(self, snap):
        pool = {k[2:]: snap.items[k] for k in EXPECTED}
        with patch("market_cap.screen_closes", return_value={}):
            return point_in_time.membership_gaps(snap, DAY, pool, root=self.home)

    def test_both_daily_histories_feed_the_same_issues_and_screen(self):
        self.assertEqual(self.gaps(self.old), ["KBR.V", "TZIC.V"])
        receipt = self.check(3, 2)
        self.assertFalse(receipt["retry"])
        self.assertEqual(set(receipt["whenIssued"]), set(EXPECTED))
        for key, basis, venue in ((KBR, "quote_and_history", "ARCA"), (TZIC, "history", "NYSE")):
            proof = receipt["whenIssued"][key]
            self.assertEqual((proof["openingBasis"], proof["openingParticipant"]), (basis, venue))
            self.assertEqual(proof["nyseSHA256"], hashlib.sha256(json.dumps(nyse(key)).encode()).hexdigest())
        self.assertEqual(self.check(4, 0), receipt)
        self.client.consolidated.assert_called_once_with(DAY)
        self.assertCountEqual(self.client.nyse_when_issued.call_args_list, [call("KBR/I"), call("TZIC/I")])
        snap = self.old.refreshed()
        self.assertEqual(self.gaps(snap), [])
        self.assertEqual(snap.version, self.old.version + 2)
        self.assertFalse(store.read_rows("s:KBR", path=self.job.path))
        save_events(self.home, end=DAY)
        quotes = QuoteBasis(self.home).quotes(snap)["quotes"]
        pool = {key[2:]: snap.items[key] for key in EXPECTED}
        x = screen_inputs.market_rows(snap, pool, self.source)
        self.assertEqual(x["slot"].tolist(), [0, 0, 1, 1])
        for i, (key, values) in enumerate(EXPECTED.items()):
            sid = self.first[key].sid
            self.assertEqual(receipt["whenIssued"][key]["securityId"], sid)
            self.assertEqual(snap.items[key]["securityId"], sid)
            payload = json.loads(snap.bars(key)[0])
            self.assertEqual(payload["securityId"], sid)
            self.assertEqual(payload["rows"][-1], [DAY, *values, "cta_nyse", False])
            self.assertEqual(quotes[key], [DAY, values[3], PREVIOUS[key], PREVIOUS[key], ""])
            self.assertEqual(tuple(x[f][2*i+1] for f in "ohlcv"), values)

    def test_preview_requires_both_dated_when_issued_receipts(self):
        # The first day's receipts predate openingBasis and openingParticipant.
        legacy = {key: dict(securityId=self.first[key].sid, symbol=cta_review.WI[key][2],
                            line=12 * n, nyseSHA256=str(n) * 64)
                  for n, key in enumerate(EXPECTED, 1)}
        first = dict(day=FIRST, sha256="a" * 64, whenIssued=legacy, previous={}, retry=False)
        self.job.review_day(self.db, FIRST, 4, dict(cta=first), int(utc("2026-12-30T13:30").timestamp()),
                            False, None, self.client)
        self.check(3, 2)
        now = self.plan(3).now
        self.job.review_day(self.db, DAY, 3, close_review.read(self.db, DAY), int(now.timestamp()),
                            False, None, self.client)
        times = close_review.timetable(session_close(DAY), utc("2026-12-31T14:30"))
        status = dict(day=DAY, step=3, stages=[dict(name=n, at=t) for n, t in zip(close_review.STEPS, times)])
        before = dict(asof=FIRST, layout=2, source="b" * 40, version=self.old.version,
                      identity=self.old.issue_stamp, update=dict(deadlines=[[DAY, times[0]]]))
        pending = ActionsPending(DAY, FIRST, {})

        def preview():
            summary, blob, _ = close_preview.build(self.old.refreshed(), status, pending, before, now)
            rows = json.loads(gzip.decompress(blob[4 + int.from_bytes(blob[:4], "big"):]))["rows"]
            self.assertEqual(summary["stocks"], len(rows))
            return rows

        expected = {k: [self.first[k].sid, FIRST, 1, PREVIOUS[k], *values, "cta_nyse"]
                    for k, values in EXPECTED.items()}
        self.assertEqual(preview(), expected)
        remaining = {TZIC: expected[TZIC]}
        quote = dict(asof=DAY, time=DAY + " 16:00:01", source="tencent_us", securityId=self.first[KBR].sid,
                     price=EXPECTED[KBR][3], volume=EXPECTED[KBR][4])
        pending.quotes["KBR.V"] = quote
        self.assertEqual(preview(), expected)
        for mismatch in (dict(quote, volume=quote["volume"] + 1), dict(quote, price=quote["price"] + .03)):
            pending.quotes["KBR.V"] = mismatch
            self.assertEqual(preview(), remaining)
        pending.quotes.clear()
        for day in (FIRST, DAY):
            review = close_review.read(self.db, day)
            for step in (1, 2):
                close_review.save(self.db, day, dict(review, step=step))
                status["step"] = step if day == DAY else 3
                with self.assertRaisesRegex(ValueError, "没有可核实"):
                    preview()
            status["step"] = 3
            cta = review["cta"]
            proof = cta["whenIssued"][KBR]
            invalid = [None, dict(proof, securityId="other"), dict(proof, symbol="KBR"),
                       dict(proof, nyseSHA256="bad")]
            if day == DAY:
                invalid.extend((legacy[KBR], dict(proof, openingParticipant="NYSE")))
                for field in ("openingBasis", "openingParticipant"):
                    invalid.append({k: v for k, v in proof.items() if k != field})
            for bad in invalid:
                with self.subTest(day=day, proof=bad):
                    proofs = {TZIC: cta["whenIssued"][TZIC]}
                    if bad:
                        proofs[KBR] = bad
                    close_review.save(self.db, day, dict(review, cta=dict(cta, whenIssued=proofs)))
                    self.assertEqual(preview(), remaining)
            prior = {KBR: dict(securityId=self.first[KBR].sid, previous=FIRST if day == DAY else "2026-12-28")}
            close_review.save(self.db, day, dict(review, cta=dict(cta, previous=prior)))
            self.assertEqual(preview(), remaining)
            close_review.save(self.db, day, dict(review, conflicts={KBR: "价量待核"}))
            self.assertEqual(preview(), remaining)
            close_review.save(self.db, day, dict(review, cta=dict(cta, whenIssued={})))
            with self.assertRaisesRegex(ValueError, "没有可核实"):
                preview()
            close_review.save(self.db, day, review)
        with self.db:
            self.db.execute("UPDATE bars SET source='tencent' WHERE day=? AND ticker=?", (FIRST, KBR))
        self.assertEqual(preview(), remaining)

    def check_retry(self, rejected, repair):
        receipt = self.check(3, 1)
        self.assertTrue(receipt["retry"])
        self.assertEqual(set(receipt["whenIssued"]), set(EXPECTED) - {rejected})
        self.assertEqual(self.gaps(self.old.refreshed()), [rejected[2:]])
        self.assertIn((rejected, "daily"), self.plan(4).checked)
        self.assertEqual(self.check(3, 0), receipt)
        repair()
        confirmed = self.check(4, 1)
        self.assertFalse(confirmed["retry"])
        self.assertEqual(set(confirmed["whenIssued"]), set(EXPECTED))
        for key, proof in receipt["whenIssued"].items():
            self.assertEqual(confirmed["whenIssued"][key], proof)
        self.assertEqual(self.gaps(self.old.refreshed()), [])
        self.assertNotIn((rejected, "daily"), self.plan(4).checked)
        self.assertEqual(self.client.consolidated.call_count, 2)
        calls = [call("KBR/I"), call("TZIC/I"), call(cta_review.WI[rejected][3])]
        self.assertCountEqual(self.client.nyse_when_issued.call_args_list, calls)

    def test_wrong_history_open_keeps_only_that_issue_pending(self):
        row = self.responses["KBR/I"]["quoteHistory"]["historyList"][0]
        row["open"] = "7.25"
        self.check_retry(KBR, lambda: row.update(open="7"))

    def test_no_retry_legacy_receipt_rechecks_only_at_final_and_only_same_file(self):
        # A legacy parser could miss the WI completely before checking NYSE.
        tag = "cta_attempt:" + DAY
        digest = hashlib.sha256(tape()).hexdigest()
        legacy = dict(day=DAY, sha256=digest, whenIssued={}, previous={}, retry=False)
        close_review.save(self.db, DAY, dict(step=3, cta=legacy))
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", (tag, "3"))
        self.assertEqual(self.check(3, 0), legacy)
        self.client.consolidated.assert_not_called()
        self.client.consolidated.return_value = tape().replace(b"20:45:00", b"20:45:01")
        with self.assertLogs("daily", level="WARNING"):
            self.assertEqual(self.check(4, 0), legacy)
        self.client.nyse_when_issued.assert_not_called()
        self.assertEqual(self.check(4, 0), legacy)
        self.client.consolidated.assert_called_once_with(DAY)

    def test_legacy_final_with_identical_tape_still_checks_nyse(self):
        legacy = dict(day=DAY, sha256=hashlib.sha256(tape()).hexdigest(), whenIssued={}, previous={}, retry=False)
        close_review.save(self.db, DAY, dict(step=3, cta=legacy))
        self.assertEqual(set(self.check(4, 2)["whenIssued"]), set(EXPECTED))
        self.assertEqual(self.gaps(self.old.refreshed()), [])

    def test_conflicting_bound_print_blocks_even_a_complete_history(self):
        def archive(volume):
            trade = dict(price=12, volume=volume, time=DAY + " 16:00:01", asof=DAY,
                         source="tencent_us", securityId=self.first[TZIC].sid)
            screen_data.save_json(self.home / "closing_quotes" / (DAY + ".json"), {"TZIC.V": trade})

        archive(208)
        self.check_retry(TZIC, lambda: archive(209))
