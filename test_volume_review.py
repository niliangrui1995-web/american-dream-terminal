"""Recovery, point-in-time reads and source separation without using a live feed."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import close_review
import cloud_blocks
import daily_store as store
from daily_sources import Unavailable
from daily_update import DailyUpdater, SessionPlan
import market_cap
from market_sessions import session_close
from market_snapshot import Snapshot
import price_basis
from read_daily import bars
from screen_data import save_json
from screen_inputs import check_cutoff, market_rows, save_late
import security_master as ids
from test_market_cap import feed as nasdaq_feed, quote as nasdaq_quote
from test_screen_data import feed_line
from test_updates import BASE, NEXT, fixture, utc
import volume_review


def observation(volume=12345, **fields):
    data = {0: 'v_usAAPL="200', 2: "AAPL.OQ", 3: "11", 5: "10", 6: str(volume),
            30: NEXT + " 16:00:01", 33: "12", 34: "9", 36: str(volume)}
    return feed_line(**{**{str(k): v for k, v in data.items()}, **fields})


class VolumeReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.price = fixture(self.root)["s"][0]
        self.path = self.root / "updates/daily.sqlite3"
        self.key = "s:AAPL"
        self.db = self.enterContext(store.connect(self.path, write=True))
        directory = {self.key: dict(name="Apple Inc.", category="equity_candidate", exchange_code="Q"),
                     "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")}
        ids.observe(self.path, BASE, directory)
        self.book = ids.observe(self.path, NEXT, directory)
        self.early = store.DailyBar(self.key, NEXT, 10, 12, 9, 11, 10000, "tencent_close")
        self.ref = replace(self.early, volume=12345, source="marketparquet")
        self.assertEqual(store.append(self.db, NEXT, [self.early], {self.key}), 1)
        self.snap = Snapshot(self.path, data_dir=self.root)
        self.owner = DailyUpdater(self.snap, lambda: None)
        self.feed = Mock(cache=self.root, blocked=set())
        self.feed.get.return_value = (observation(), {})
        self.quote = dict(asof=NEXT, time=NEXT + " 16:00:01", source="tencent_us",
                          price=11, volume=10000, securityId=self.book[self.key].sid)

    def confirm(self, *refs):
        return volume_review.reconcile(self.owner, self.db, NEXT, refs or [self.ref], self.feed, 100)

    def test_projection_keeps_early_evidence_and_agrees_in_all_consumers(self):
        prior = cloud_blocks.history_keys(self.snap)
        self.assertEqual(self.confirm(), 1)
        self.assertEqual(self.confirm(), 0)
        self.assertEqual(self.feed.get.call_count, 1)
        self.assertEqual(self.feed.get.call_args.args[1], "https://qt.gtimg.cn/q=usAAPL")
        self.assertEqual(self.db.execute("SELECT volume FROM bars").fetchone()[0], 10000)
        self.assertEqual(store.volume_version(self.db), 1)
        updated = self.snap.refreshed()
        self.assertIs(updated.refreshed(), updated)
        self.assertEqual(updated.version, self.snap.version)
        self.assertEqual(cloud_blocks.history_keys(updated), prior)
        with self.assertRaisesRegex(ValueError, "成交量"):
            check_cutoff(self.snap)
        check_cutoff(updated)
        for s, vol in ((self.snap, 10000), (updated, 12345)):
            self.assertEqual(json.loads(s.bars(self.key)[0])["volumeRevision"], s.volume_revision)
            self.assertEqual(json.loads(s.bars(self.key)[0])["rows"][-1][5], vol)
            self.assertEqual(market_cap.daily_observations(s, NEXT)[self.key][:2], (11, vol))
            self.assertEqual(price_basis.histories(s, [self.key])[self.key][-1][-1], vol)
            self.assertEqual(market_rows(s, {"AAPL":s.items[self.key]}, self.price)["v"].tolist(), [42, vol])
            data = {k: a+b for k,a,b in cloud_blocks.histories(s)}
            self.assertEqual([r[5] for r in data[self.key]], [42, vol])
            self.assertEqual(volume_review.confirmed_quotes(s, NEXT, {"AAPL":self.quote})["AAPL"]["volume"], vol)
        self.assertEqual(self.quote["volume"], 10000)
        self.assertEqual(bars("AAPL", dbfile=self.path, data_dir=self.root)[1][-1][6], 12345)
        self.assertEqual(close_review.local_day(self.owner, self.db, NEXT)[self.key][4], 12345)
        self.assertFalse(close_review.compare(self.owner, self.db, NEXT, [self.ref])["conflicts"])

    def test_reject_distinct_security_or_mismatched_early_quote(self):
        self.assertEqual(self.confirm(), 1)
        updated = self.snap.refreshed()
        for fields in (dict(time=NEXT+" 16:00:03"), dict(securityId="new_issue"), dict(volume=9999),
                       dict(asof=BASE), dict(source="other"), dict(price=10)):
            quotes = {"AAPL":dict(self.quote, **fields)}
            self.assertEqual(volume_review.confirmed_quotes(updated, NEXT, quotes), quotes)
        other = {self.key: replace(self.book[self.key], sid="different")}
        self.assertEqual(store.read_rows(self.key, path=self.path, book=other)[0][5], 10000)
        self.db.execute("UPDATE bars SET volume=10001")
        self.db.commit()
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][5], 10001)

    def test_skip_ineligible_and_already_matching_without_network(self):
        for ref in (replace(self.ref, volume=10000), replace(self.ref, volume=9000),
                    replace(self.ref, close=10.95), replace(self.ref, high=12.02),
                    replace(self.ref, volume=12345.5), replace(self.ref, source="tencent"),
                    replace(self.ref, ticker="s:ABR$D")):
            self.assertEqual(self.confirm(ref), 0)
        with self.assertRaisesRegex(ValueError, "错日"):
            self.confirm(replace(self.ref, day=BASE))
        with self.assertRaisesRegex(ValueError, "重复"):
            self.confirm(self.ref, self.ref)
        self.owner.identities[self.key] = replace(self.book[self.key], status="pending")
        self.assertEqual(self.confirm(), 0)
        self.feed.get.assert_not_called()

    def test_no_update_unless_rechecked_prices_day_and_exact_volume_agree(self):
        for raw in (observation(12344), observation(10000), observation()+b"\n"+observation(),
                    observation(**{"2":"AAPL.N"}), observation(**{"30":BASE+" 16:00:01"}),
                    observation(**{"30":NEXT+" 15:59:59"}), observation(**{"3":"11.01"}),
                    observation(**{"5":"10.02"}), observation(**{"36":"12346"}), b""):
            self.feed.get.return_value = (raw, {})
            self.assertEqual(self.confirm(), 0)
        self.feed.get.side_effect = Unavailable("timeout")
        self.assertEqual(self.confirm(), 0)
        self.assertEqual(store.volume_version(self.db), 0)
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][5], 10000)

    def widen(self, *, raw=None, review=None, **fields):
        ref = replace(self.ref, **{"low": 8.95, **fields})
        self.feed.get.return_value = (raw if raw is not None else observation(**{"34": "8.95"}), {})
        ranges = volume_review.PendingRanges(review if review is not None else {})
        result = volume_review.reconcile(self.owner, self.db, NEXT, [ref], self.feed, 100, ranges=ranges)
        return result + ranges.confirm(self.owner, self.db, NEXT)

    def test_legacy_volume_proof_must_not_supply_either_extreme(self):
        self.assertEqual(self.confirm(replace(self.ref, high=12.01, low=8.99)), 1)
        proof = json.loads(self.db.execute("SELECT proof FROM volume_proofs").fetchone()[0])
        self.assertEqual(proof["ohlc"], [10, 12.01, 8.99, 11])
        self.assertNotIn("range", proof)
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][1:6], (10, 12, 9, 11, 12345))

    def test_no_range_request_for_changed_open_close_shrink_or_untrusted_reference(self):
        for fields in (dict(open=10.005), dict(close=11.001), dict(high=11.99), dict(low=9.1),
                       dict(volume=10000), dict(volume=9999), dict(volume=12345.25),
                       dict(source="tencent"), dict(ticker="s:ABR$D")):
            with self.subTest(fields=fields):
                self.assertEqual(self.widen(**fields), 0)
        previous = {"cta": {"previous": {self.key: {"securityId": self.book[self.key].sid}}}}
        self.assertEqual(self.widen(review=previous), 0)
        self.feed.get.assert_not_called()

    def test_late_reference_and_quote_must_agree_exactly_on_all_five_fields(self):
        for fields in ({"5": "10.001"}, {"3": "11.005"}, {"33": "12.001"}, {"34": "8.949"},
                       {"34": "9"}, {"36": "12346"}, {"2": "AAPL.N"}, {"1": "Other Corp."},
                       {"30": BASE+" 16:00:01"}, {"30": NEXT+" 15:59:59"}, {"56": "ETF"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.widen(raw=observation(**{"34": "8.95", **fields})), 0)
        quote = observation(**{"34": "8.95"})
        for raw in (quote+b"\n"+quote, observation(12344, **{"34": "8.95"}), b""):
            self.assertEqual(self.widen(raw=raw), 0)
        self.assertEqual(store.volume_version(self.db), 0)
        # A sub-cent extension must also be independently confirmed.
        self.assertEqual(self.widen(low=8.995, raw=quote), 0)
        self.assertEqual(self.widen(low=8.995, raw=observation(**{"34": "8.995"})), 1)
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][1:6], (10, 12, 8.995, 11, 12345))

    def test_dated_archive_protects_time_identity_and_quantity(self):
        path = self.root / "screening/closing_quotes" / (NEXT + ".json")
        path.parent.mkdir(exist_ok=True, parents=True)
        for change in (dict(time=NEXT+" 16:00:02"), dict(time=BASE+" 16:00:01"), dict(asof=BASE),
                       dict(securityId="former"), dict(price=11.01), dict(volume=12344)):
            with self.subTest(change=change):
                path.write_text(json.dumps({"AAPL": dict(self.quote, **change)}), encoding="utf8")
                self.assertEqual(self.widen(), 0)
        for bad in ("{", "[]"):
            path.write_text(bad, encoding="utf8")
            with self.assertLogs("feeds", "WARNING"):
                self.assertEqual(self.widen(), 0)
        path.write_text(json.dumps({"AAPL": self.quote}), encoding="utf8")
        self.assertEqual(self.widen(), 1)  # same timestamp, two agreeing later sources

    def test_current_and_retained_independent_objections_block_range(self):
        review = dict(nasdaqDisputes={self.key: [11, 12344]}, conflictIds={self.key: self.book[self.key].sid})
        self.assertEqual(self.widen(review=review), 0)
        with patch.object(self.owner, "secondary_closes") as secondary:
            for disallowed in ([], (11, 12346), (11.01, 12345)):
                secondary.return_value = ({self.key: disallowed}, None)
                self.assertEqual(self.widen(), 0)
            secondary.return_value = ({self.key: (11, 12345)}, None)
            self.assertEqual(self.widen(review=review), 1)

    def test_late_screen_objection_survives_source_rollover_and_acknowledgement(self):
        home = self.root / "screening"
        saved = {self.key: dict(securityId=self.quote["securityId"], v=[10000, 10325],
                                captured=int(session_close(NEXT).timestamp())+1100)}
        save_late(home, NEXT, {}, saved, {})
        self.assertEqual(self.widen(volume=10050, raw=observation(10050, **{"34": "8.95"})), 0)
        # The official receipt retires the old objection. Its own quantity
        # must still be checked, even when both fall inside normal tolerances.
        quotes = {self.key: (11., 10051)}
        review = close_review.compare(self.owner, self.db, NEXT, [], secondary=quotes,
                                      fresh_late=(quotes, saved[self.key]["captured"]+1, saved))
        self.assertFalse(review["conflicts"])
        self.assertIn(self.key, review["screenReceipts"])
        self.assertEqual(self.widen(review=review, volume=10050, raw=observation(10050, **{"34": "8.95"})), 0)
        path = close_review.late_path(home, NEXT)
        path.write_text("{}", encoding="utf8")
        with self.assertLogs("feeds", "WARNING"):
            self.assertEqual(self.widen(), 0)
        saved[self.key]["securityId"] = "other"
        save_late(home, NEXT, {}, saved, {})
        self.assertEqual(self.widen(), 1)

    def check_final(self, shares, review):
        now = utc("2026-12-29T13:30")
        plan = SessionPlan(self.owner, self.db, NEXT, session_close(NEXT), now, None, checkpoint=True)
        plan.references = [replace(self.ref, low=8.95, volume=10050)]
        self.feed.get.return_value = (observation(10050, **{"34": "8.95"}), {})
        self.owner.prepare_closes = lambda: market_cap.refresh(self.snap, checkpoint=self.owner.checkpoint)
        payload = nasdaq_feed(nasdaq_quote("AAPL", "Apple Inc.", price="$11", volume=str(shares)), asof=NEXT)
        with patch.object(market_cap, "_now", return_value=now), \
                patch.object(market_cap, "_download", return_value=payload) as fetch:
            self.owner.review_day(self.db, NEXT, 4, review, int(now.timestamp()), False, plan, self.feed, live=True)
            fetch.assert_called_once()
        self.feed.get.assert_called_once()
        self.assertIsNone(self.owner.checkpoint)
        self.assertEqual(self.owner.secondary_closes(NEXT, review)[0][self.key], (11., shares))

    def test_final_recheck_sees_one_share_objection_arriving_in_the_same_pass(self):
        review = dict(step=3, market="ready")
        self.check_final(10051, review)
        self.assertEqual(review["volumeConfirmed"], 0)
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][1:6], (10, 12, 9, 11, 10000))

    def test_newer_matching_batch_can_clear_older_objection_in_the_same_pass(self):
        review = dict(step=3, market="ready", nasdaqDisputes={self.key: [11, 11000]},
                      conflictIds={self.key: self.quote["securityId"]})
        saved = {self.key: dict(securityId=self.quote["securityId"], v=[10000, 11000],
                                captured=int(session_close(NEXT).timestamp())+1100)}
        save_late(self.root / "screening", NEXT, {}, saved, {})
        self.check_final(10050, review)
        self.assertEqual(review["volumeConfirmed"], 1)
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][1:6], (10, 12, 8.95, 11, 10050))

    def test_pending_cap_batch_can_veto_but_cannot_qualify_itself(self):
        now = utc("2026-12-29T06:00")
        path = self.path.parent / "market_caps" / "pending-volume.json"
        raw = nasdaq_feed(nasdaq_quote("AAPL", "Apple Inc.", price="$11", volume="12346"), asof=None)
        batch = dict(day=NEXT, verified=False, captured=now.isoformat(), volumeRevision=0,
                     identityRevision=str(ids.stamp(self.path)), transport="direct",
                     sha256=hashlib.sha256(raw).hexdigest(), payload=raw.decode())
        with patch.object(market_cap, "_now", return_value=now):
            save_json(path, batch)
            self.assertEqual(self.widen(), 0)
            self.assertFalse(path.with_name("source.json").exists())
            save_json(path, dict(batch, identityRevision="other"))
            self.assertEqual(self.widen(), 1)
            self.assertFalse(path.with_name("source.json").exists())

    def test_reviewed_venue_change_uses_market_of_original_trade(self):
        self.assertEqual(self.widen(), 1)
        later = "2026-12-29"
        ids.observe(self.path, later, {
            self.key: dict(name="Apple Inc.", category="equity_candidate", exchange_code="N"),
            "s:ABR$D": dict(name="Example D", category="preferred", exchange_code="N")})
        sid = self.book[self.key].sid
        self.assertEqual(ids.resolve(self.path, self.key, expected_id=sid, expected_name="Apple Inc.",
                                     effective=later, new_issue=False, evidence="https://example.com/transfer"), sid)
        current = ids.directory(self.path)[1]
        self.assertEqual(current[self.key].exchange_code, "N")
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][1:6], (10, 12, 8.95, 11, 12345))
        with store.connect(ids.path_for(self.path), write=False) as master:
            self.assertEqual(master.execute("SELECT observed_exchange FROM observations WHERE day=? AND ticker=?",
                                            (NEXT, self.key)).fetchone()[0], "Q")
        with self.db:
            raw = json.loads(self.db.execute("SELECT proof FROM volume_proofs").fetchone()[0])
            raw["range"]["market"], raw["exchange"] = "A", "AM"
            self.db.execute("UPDATE volume_proofs SET proof=?", (json.dumps(raw),))
        self.assertEqual(store.read_rows(self.key, path=self.path)[0][1:6], (10, 12, 9, 11, 10000))

    def test_corrupt_range_receipt_invalidates_high_low_volume_and_quote_together(self):
        self.assertEqual(self.widen(), 1)
        updated = self.snap.refreshed()
        raw = self.db.execute("SELECT proof FROM volume_proofs").fetchone()[0]
        proof = json.loads(raw)
        data = proof["range"]
        edits = [dict(original=[10, 12, 9.1, 11, 10000]), dict(late=[10, 12, 8.94, 11, 12345]),
                 dict(reference=[10, 12, 8.95, 11, 12346]), dict(securityId="different"),
                 dict(seq=True), dict(day=BASE), dict(market="N"), dict(ticker="s:OTHER"),
                 dict(version=2), dict(version=True), dict(original=None)]
        for row in ([10, 11.9, 8.95, 11, 12345], [10, 12, 9, 11, 12345], [10, 12, 8.95, 11, 12345.0],
                    [10, 12, True, 11, 12345], [10, 12, 0, 11, 12345], [10, 12, 8.95, 11, 12344]):
            edits.append(dict(late=row, reference=row))
        broken = [json.dumps(dict(proof, range=dict(data, **e))) for e in edits]
        broken += [json.dumps(dict(proof, **e)) for e in (dict(source="tencent"), dict(exchange="N"),
                   dict(time=BASE+" 16:00:00"), dict(time=NEXT+" 15:59:59"), dict(range=None))]
        broken += [raw[:-1], raw.replace('"seq":', '"seq": 1, "seq":'), "{}", "null", "1", "[]"]
        for text in broken:
            with self.subTest(text=text):
                with self.db:
                    self.db.execute("UPDATE volume_proofs SET proof=?", (text,))
                self.assertEqual(store.read_rows(self.key, path=self.path)[0][1:6], (10, 12, 9, 11, 10000))
                quotes = {"AAPL": self.quote}
                self.assertEqual(volume_review.confirmed_quotes(updated, NEXT, quotes), quotes)

    def test_changed_raw_bar_cannot_rebind_an_earlier_closing_print(self):
        self.assertEqual(self.widen(), 1)
        updated = self.snap.refreshed()
        for high, shares in ((12.01, 10000), (12, 12345)):
            with self.db:
                self.db.execute("UPDATE bars SET high=?,volume=?", (high, shares))
            self.assertEqual(store.read_rows(self.key, path=self.path)[0][1:6], (10, high, 9, 11, shares))
            quotes = {"AAPL": self.quote}
            self.assertEqual(volume_review.confirmed_quotes(updated, NEXT, quotes), quotes)

    def test_identity_change_during_request_cancels_batch(self):
        with patch.object(ids, "stamp", side_effect=["before","after"]):
            with self.assertRaisesRegex(ValueError, "身份"):
                self.confirm()
        self.assertEqual(store.volume_version(self.db), 0)

    def test_recheck_cannot_bind_another_issuer_share_class_or_instrument_type(self):
        for fields in ({"1": "Other Corp."}, {"1": "Apple Inc. Class B"}, {"56": "ETF"}):
            with self.subTest(fields=fields):
                self.feed.get.return_value = (observation(**fields), {})
                self.assertEqual(self.confirm(), 0)
                self.assertEqual(store.volume_version(self.db), 0)
        self.feed.get.return_value = (observation(**{"1": "Apple Inc."}), {})
        self.assertEqual(self.confirm(), 1)

    def test_only_live_overnight_check_can_fetch_and_confirm_volume(self):
        review = {}
        plan = SessionPlan(self.owner, self.db, NEXT, session_close(NEXT), utc("2026-12-29T06:00"),
                           None, checkpoint=True)
        plan.references = [self.ref]
        self.owner.review_day(self.db, NEXT, 3, review, 100, True, plan, self.feed)
        self.feed.get.assert_not_called()
        self.assertIn(self.key, review["conflicts"])
        self.owner.review_day(self.db, NEXT, 3, review, 101, True, plan, self.feed, live=True)
        self.assertEqual(review["volumeConfirmed"], 1)
        self.assertNotIn(self.key, review["conflicts"])
        self.assertEqual(review["compared"], 1)
        self.owner.review_day(self.db, NEXT, 4, review, 102, False, plan, self.feed, live=True)
        self.assertEqual(self.feed.get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
