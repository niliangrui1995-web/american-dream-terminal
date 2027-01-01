"""Today's isolated price must not extend the frozen chart or its returns."""
from dataclasses import replace
from decimal import Decimal
import hashlib
import json
import unittest
from unittest.mock import patch

import duckdb

import close_preview
import close_review
import cloud_once as once
import daily_store as store
from market_sessions import DELAY, session_close
import preview_precision
from screen_data import save_json
import security_master as ids
from test_market_cap import feed, quote
from test_preview_rebuild import packet
import test_preview_trail as trail
from test_screen_data import save_events
from test_updates import utc


K, BASE, DAY = "s:FISK", trail.BASE, trail.MIDDLE
NAME = "Example Trust Series 250 Units Representing Limited Partnership Interests"


class IsolatedCloses(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(trail.BOOK, {K: dict(name=NAME, category="other", exchange_code="P")}))
        self.f = f = trail.PreviewTrailTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.screen.mkdir()
        save_events(f.screen, end=BASE)
        self.book = once.Actions(f.screen)
        old = "2026-12-16"
        self.sid = ids.observe(f.path, old, trail.BOOK)[K].sid
        f.add(old, (K,), 5)
        f.stage(BASE, (trail.A, trail.I), 12)
        prior = close_review.read(f.db, BASE)
        prior["cta"] = dict(day=BASE, previous={K: dict(securityId=self.sid, previous=old)})
        close_review.save(f.db, BASE, prior)
        self.before = dict(asof=BASE, version=store.bar_versions(f.path)[0], layout=2, source="a" * 40,
                           identity="frozen", update=dict(deadlines=[]))
        self.stage(DAY, 5.04, "2026-12-31T06:30")
        self.enterContext(patch.object(once.market_cap, "_now", side_effect=lambda: self.now))

    def stage(self, day, close, now):
        f = self.f
        f.stage(day, (trail.A, trail.I, K), close)
        f.reload()
        self.before["update"]["deadlines"].append([day, int((session_close(day) + DELAY).timestamp())])
        self.review = close_review.read(f.db, day)
        self.pending = once.screener.ActionsPending(day, BASE, {})
        self.status = dict(day=day, step=3, stages=[])
        self.now = utc(now)
        self.expected = [self.sid, day, close, "tencent_close"]

    def build(self, **options):
        options.setdefault("book", self.book)
        return close_preview.build(self.f.snap, self.status, self.pending, self.before, self.now, **options)

    def check(self, allowed, **fields):
        close_review.save(self.f.db, self.pending.day, dict(self.review, **fields))
        summary, blob, _ = self.build()
        body = packet(blob)
        self.assertEqual(body.get("isolatedCloses", {}).get(K), self.expected if allowed else None)
        self.assertFalse(body["rows"].keys() & body.get("isolatedCloses", {}).keys())
        self.assertEqual(summary["stocks"], sum(k.startswith("s:") for k in body["rows"]))
        for field in ("rows", "moves", "sourceMoves", "preciseMoves"):
            self.assertNotIn(K, body.get(field, {}))
        return body

    def test_last_actual_trade_can_predate_the_frozen_day(self):
        self.assertEqual(self.f.snap.trades[K][0][0], "2026-12-16")
        body = self.check(True)
        self.assertEqual(body.pop("isolatedCloses"), {K: self.expected})
        for options in (dict(book=None), dict(moves=False)):
            old = packet(self.build(**options)[1])
            self.assertNotIn("isolatedCloses", old)
            self.assertEqual(old["rows"], body["rows"])
        self.assertEqual(body["sourceMoves"][trail.A][1:], [BASE, 12, DAY, 5.04])
        self.assertEqual(self.build()[1], self.build()[1])

    def test_a_late_historical_fill_cannot_enter_the_frozen_history(self):
        f = self.f
        f.add(BASE, (K,), 4.89)
        close_review.save(f.db, BASE, dict(close_review.read(f.db, BASE), cta={"day": BASE}))
        f.reload()
        self.assertEqual(f.snap.trades[K][0][:2], (BASE, 4.89))
        self.check(True)
        with f.db as db:
            db.execute("DELETE FROM bars WHERE day=? AND ticker=?", (DAY, K))
            self.review["seq"] = db.execute(
                "SELECT max(seq) FROM bars WHERE day=? AND ticker LIKE 's:%'", (DAY,)).fetchone()[0]
        f.reload()
        self.pending.quotes["FISK"] = dict(asof=DAY, price=5.04, volume=200, securityId=self.sid,
                                           time=DAY+" 16:00:00", source="tencent_us")
        self.check(False)

    def test_day_requires_a_real_eligible_bar_and_a_matching_positive_print_if_present(self):
        q = dict(asof=DAY, time=DAY+" 16:00:00", price=5.04, volume=700,
                 securityId=self.sid, source="tencent_us")
        for update, allowed in (({}, True), (dict(volume=0), False), (dict(price=5.05), False),
                                (dict(asof=BASE), False), (dict(time=DAY+" 15:00:00"), False),
                                (dict(securityId="old", price=8), True)):
            with self.subTest(update=update):
                self.pending.quotes["FISK"] = dict(q, **update)
                self.check(allowed)
        self.pending.quotes["FISK"] = q
        for column, value in (("volume", 0), ("volume", 1.5), ("source", "cta_nyse"),
                              ("source", "unknown"), ("close", 5.05)):
            with self.subTest(column=column, value=value):
                with self.f.db as db:
                    db.execute("UPDATE bars SET volume=500,source='tencent_close',close=5.04 WHERE day=? AND ticker=?",
                               (DAY, K))
                    db.execute(f"UPDATE bars SET {column}=? WHERE day=? AND ticker=?", (value, DAY, K))
                self.check(False)

    def test_holds_obey_the_day_issue_and_disputed_fields(self):
        for field in ("priorCloseDays", "missingTradeDays"):
            with patch.dict(self.f.snap.items[K], {field: [DAY]}):
                self.check(False)
        self.check(False, empty=[K])
        self.check(False, checked=int(session_close(DAY).timestamp()))
        self.check(False, checked=int(self.now.timestamp())+1)
        for stamp in (dict(identity=0), dict(seq=self.review["seq"]-1)):
            with self.assertRaises(ValueError):
                self.check(True, **stamp)
        for close, volume, allow in (("5.04", "600.412", True), ("5.00", "500", False), ("5.04", "0", False)):
            proof = dict(securityId=self.sid, close=close, volume=volume)
            self.check(allow, cta=dict(day=DAY, regular={K: proof}))
        for sid in (self.sid, "other"):
            self.check(sid != self.sid, zeroPending={K: dict(securityId=sid)})
            self.check(sid != self.sid, cta=dict(day=DAY, previous={K: dict(securityId=sid, previous=BASE)}))
            for fields in (["o", "h", "l"], ["c"], ["c", "v"], [], ["?"]):
                self.check(sid != self.sid or fields == ["o", "h", "l"], conflicts={K: "review"},
                           conflictIds={K: sid}, conflictFields={K: fields})

    def test_disputed_shares_must_not_conceal_a_zero_or_close_objection(self):
        info = dict(conflicts={K: "review"}, conflictFields={K: ["v"]}, conflictIds={K: self.sid})
        for values in ([5.04, 1000], [5.04, 0], [5.03, 1000], [5.04], None):
            with self.subTest(values=values):
                self.check(values == [5.04, 1000], **info, nasdaqDisputes={K: values},
                           sourceFields={K: {"nasdaq": ["v"]}})
        folder = self.f.path.parent / "incoming"
        folder.mkdir()
        for volume in (0, 1000):
            with duckdb.connect() as con:
                con.execute("""COPY (SELECT 'FISK' AS symbol, ?::DATE AS date, 'Stock' AS asset_type,
                             4 AS open, 7 AS high, 3 AS low, 5.04 AS close, ? AS volume)
                             TO ? (FORMAT PARQUET)""", [DAY, volume, str(folder / (DAY + ".parquet"))])
            self.check(bool(volume), **info, sourceFields={K: {"market": ["v"]}})

    def test_unsettled_late_close_retires_only_with_the_matching_issue(self):
        path = close_review.late_path(self.f.screen, DAY)
        for sid, field, price, allowed in ((self.sid, "v", 800, True), (self.sid, "v", 0, False),
                                            ("other", "c", 8, True), (self.sid, "c", 8, False)):
            entry = dict(securityId=sid, captured=self.review["checked"]-1, **{field: [5.04, price]})
            entries = {K: entry}
            save_json(path, dict(day=DAY, entries=entries, digest=close_review.evidence_digest([DAY, entries])))
            self.check(allowed)
        for sid in ("other", self.sid):
            receipt = dict(securityId=sid, captured=self.review["checked"],
                           proof=close_review.evidence_digest([DAY, K, entry]),
                           quote=close_review.evidence_digest((5.04, 500)))
            self.check(sid == self.sid, screenReceipts={K: receipt})

    def test_rejected_range_and_damaged_receipt_are_isolated_per_security(self):
        self.stage(trail.END, 6.01, "2027-01-01T06:30")
        f = self.f
        f.add(trail.END, (trail.B,), 6.01)
        f.reload()
        self.review["seq"] = f.snap.version
        data = self.check(False, conflicts={trail.B: "range"}, conflictFields={trail.B: ["h"]},
                          screenReceipts={K: "broken"})
        self.assertEqual(data["isolatedCloses"], {
            trail.B: [f.snap.issues[trail.B].sid, trail.END, 6.01, "tencent_close"]})
        self.assertIn(trail.A, data["rows"])

    def test_batch_can_veto_the_sale_but_never_supply_it_or_require_a_return(self):
        folder = self.f.path.parent / "market_caps"
        for pending in (False, True):
            for name, price, amount, allow in ((NAME, "$5.04", "800", True), (NAME, "$5.04", "0", False),
                                               (NAME, "$9", "500", False), ("Other Inc.", "$9", "500", True)):
                raw = feed(dict(quote("FISK", name, price, amount), netchange="9", pctchange="3%"), asof=DAY)
                save_json(folder / ("pending-volume.json" if pending else "source.json"),
                          dict(day=DAY, captured="2026-12-30T22:10:00+00:00", verified=not pending,
                               identityRevision=str(self.f.snap.issue_stamp), volumeRevision=0, transport="direct",
                               sha256=hashlib.sha256(raw).hexdigest(), payload=raw.decode()))
                with self.subTest(pending=pending, name=name, price=price, amount=amount):
                    self.check(allow)

    def test_same_decimal_print_is_not_a_price_objection_for_market_bars(self):
        # A binary approximation of the database value need not equal Decimal.
        for text in (".0102", ".01", ".004", "5.39", "24.08", "93.17", "10.450000"):
            numeric = float(text)
            for source in ("marketparquet", "market_history", "tencent_close"):
                with self.subTest(text=text, source=source):
                    self.assertTrue(preview_precision._supported(numeric, Decimal(text), source, subdollars=True))
            self.assertFalse(preview_precision._supported(numeric, Decimal(text) + Decimal(".000001"),
                                                          "marketparquet", subdollars=True))
        for invalid in (0, -1, True, float("nan"), float("inf"), Decimal("NaN"), "1", None):
            self.assertFalse(preview_precision._supported(invalid, invalid, "marketparquet"))
        self.assertFalse(preview_precision._supported(.395, Decimal(".3955"), "tencent_close", subdollars=True))
        self.assertTrue(preview_precision._supported(.396, Decimal(".3955"), "tencent_close", subdollars=True))

    def test_non_rounded_same_price_survives_volume_dispute_and_rebuilds_old_digest(self):
        with self.f.db as db:
            db.execute("UPDATE bars SET source='marketparquet' WHERE day=? AND ticker=?", (DAY, K))
        self.expected[-1] = "marketparquet"
        self.f.reload()
        path = self.f.path.parent / "market_caps" / "source.json"
        def publish(price, amount):
            raw = feed(quote("FISK", NAME, price, amount), asof=DAY)
            save_json(path, dict(day=DAY, captured="2026-12-30T22:10:00+00:00", verified=True,
                                 identityRevision=str(self.f.snap.issue_stamp), volumeRevision=0, transport="direct",
                                 sha256=hashlib.sha256(raw).hexdigest(), payload=raw.decode()))
        publish("$5.0400", "800")
        self.check(True, conflicts={K: "review"}, conflictIds={K: self.sid}, conflictFields={K: ["v"]},
                   sourceFields={K: {"nasdaq": ["v"]}}, nasdaqDisputes={K: [5.04, 800]})
        original = self.build(original_pricing=True)
        self.assertNotIn(K, packet(original[1]).get("isolatedCloses", {}))
        summary, payload, review = self.build()
        self.assertEqual(review["conflictFields"][K], ["v"])
        self.assertTrue(once._only_display_additions(summary, payload, original[0], original))
        self.assertFalse(once._only_display_additions(original[0], original[1], summary, self.build()))
        for price, amount in (("$5.04", "0"), ("$5.040001", "800"), ("$5.039999", "800")):
            with self.subTest(price=price, amount=amount):
                publish(price, amount)
                self.check(False)

    def test_volume_only_receipt_cannot_excuse_a_newer_close_or_borrow_an_older_batch(self):
        captured = utc("2026-12-30T22:10").timestamp()
        receipt = dict(securityId=self.sid, captured=captured, quote=close_review.evidence_digest((5.04, 800)))
        signed = dict(screenReceipts={K: receipt})
        dispute = dict(conflicts={K: "review"}, conflictFields={K: ["v"]}, conflictIds={K: self.sid},
                       sourceFields={K: {"nasdaq": ["v"]}}, nasdaqDisputes={K: [5.04, 800]})
        self.check(True, **dispute, **signed)
        for stamp, price in (("22:09", "$7"), ("22:11", "$7"), ("22:11", "$5.04")):
            raw = feed(quote("FISK", NAME, price, "1000"), asof=DAY)
            save_json(self.f.path.parent / "market_caps/source.json",
                      dict(day=DAY, captured=DAY+"T"+stamp+":00+00:00", verified=True,
                           sha256=hashlib.sha256(raw).hexdigest(), payload=raw.decode()))
            self.check(stamp == "22:09" or price == "$5.04", **dispute, **signed)
            self.check(price == "$5.04", **signed)

    def test_multi_day_checks_every_identity_but_only_todays_price(self):
        self.check(False, conflicts={K: "other"}, conflictFields={K: ["c"]})
        self.stage(trail.END, 6.01, "2027-01-01T06:30")
        data = self.check(True)
        self.assertNotIn(K, data["trail"][0]["rows"])
        self.assertEqual(data["trail"][0]["day"], DAY)
        directory = ids.directory
        for changed in (BASE, DAY):
            def different(path, day, **opts):
                stamp, entries = directory(path, day, **opts)
                if day == changed:
                    entries[K] = replace(entries[K], sid="retired")
                return stamp, entries
            with patch.object(ids, "directory", side_effect=different):
                self.check(False)
        with patch.dict(self.f.snap.items[K], dict(identityIssue="pending")):
            self.check(False)
        self.assertEqual(set(self.check(True)["rows"]), {trail.A, trail.I})

    def missing_session(self, *, local=133, verified=134):
        # Prior sale and today's confirmed closing prints, but no OHLCV.
        with self.f.db as db:
            db.execute("DELETE FROM bars WHERE day=? AND ticker=?", (DAY, K))
            self.review["seq"] = db.execute(
                "SELECT max(seq) FROM bars WHERE day=? AND ticker LIKE 's:%'", (DAY,)).fetchone()[0]
        self.f.reload()
        self.expected = [self.sid, DAY, 5.04, "paired_close"]
        self.status.update(missingSymbols=[K], gapReasons={"positive" if verified in (local, local+1)
                                                          else "conflict": [K]})
        self.tencent = dict(asof=DAY, price=5.04, volume=local, securityId=self.sid,
                            time=DAY+" 16:00:01", source="tencent_us")
        self.archive = self.f.screen / "closing_quotes" / (DAY + ".json")
        self.pending.quotes["FISK"] = self.tencent
        save_json(self.archive, self.pending.quotes)
        self.remote = quote("FISK", NAME, "$5.04", str(verified))
        self.capture = utc("2026-12-30T22:10").timestamp()
        self.feed_pair()
        self.checked("history_close", json.dumps([self.sid, self.capture, [5.04, verified]]))

    def checked(self, source, value):
        with self.f.db as db:
            db.execute("INSERT OR REPLACE INTO checked VALUES(?,?,?,?,0)", (DAY, K, source, value))

    def feed_pair(self, *, approved=True, pending=False, duplicate=False, **changes):
        record = dict(self.remote, **changes)
        raw = feed(*([record] * (2 if duplicate else 1)), asof=DAY)
        save_json(self.f.path.parent / "market_caps" / ("pending-volume.json" if pending else "source.json"),
                  dict(day=DAY, captured="2026-12-30T22:10:00+00:00", verified=approved and not pending,
                       identityRevision=str(self.f.snap.issue_stamp), volumeRevision=0, transport="direct",
                       sha256=hashlib.sha256(raw).hexdigest(), payload=raw.decode()))

    def test_missing_candle_shows_two_agreeing_closes_without_filling_the_gap(self):
        self.missing_session()
        data = self.check(True)
        self.assertEqual(data["coverage"]["missingSymbols"], [K])
        self.assertEqual(data["coverage"]["gapReasons"], {"positive": [K]})
        self.assertEqual(self.f.snap.items[K]["last"], "2026-12-16")
        self.assertEqual(set(data["rows"]), {trail.A, trail.I})
        self.assertNotIn(K, data.get("pendingAdjustments", {}))
        self.pending.quotes.clear()
        self.check(False)

    def test_only_the_share_totals_disagree_and_remain_disputed(self):
        self.missing_session(local=89, verified=95)
        self.checked("quote", "mismatch")
        self.checked("daily", "close_conflict")
        self.assertEqual(self.check(True)["coverage"]["gapReasons"], {"conflict": [K]})
        self.checked("daily", "mismatch")
        self.check(False)
        self.checked("daily", "absent")
        self.checked("quote", "empty")
        self.check(False)
        self.checked("quote", "absent")
        self.check(True)
        with patch.dict(self.status, gapReasons={"positive": [K]}):
            self.check(False)

    def test_rejected_print_with_only_a_volume_difference_needs_the_exact_same_receipt(self):
        self.missing_session(local=89, verified=95)
        self.checked("quote", "mismatch")
        self.checked("daily", "close_conflict")
        self.checked("quote_rejection", json.dumps([self.sid, ["price_or_size"]]))
        self.checked("quote_difference", json.dumps([self.sid, ["archive_volume"]]))
        self.check(False)
        for exact in (["older", self.capture, [5.04, 95]], [self.sid, self.capture - 1, [5.04, 95]],
                      [self.sid, self.capture, [5.04, 89]]):
            with self.subTest(exact=exact):
                self.checked("history_exact", json.dumps(exact))
                self.check(False)
        raw = json.dumps([self.sid, self.capture, [5.04, 95]])
        self.checked("history_exact", raw)
        original = self.archive.read_bytes()
        for fields in (["archive_volume"], ["batch_volume"], ["archive_volume", "batch_volume"]):
            with self.subTest(fields=fields):
                self.checked("quote_difference", json.dumps([self.sid, fields]))
                result = self.check(True)
                self.assertEqual(result["coverage"]["gapReasons"], {"conflict": [K]})
                self.assertNotIn(K, result.get("priceMoves", {}))
        self.assertEqual(self.archive.read_bytes(), original)
        receipts = dict(self.f.db.execute("""SELECT source,result FROM checked WHERE day=? AND ticker=?
            AND source IN ('history_close','history_exact')""", (DAY, K)))
        self.assertEqual(receipts, {"history_close": raw, "history_exact": raw})
        self.assertFalse(self.f.db.execute("SELECT 1 FROM bars WHERE day=? AND ticker=?", (DAY, K)).fetchone())

    def test_no_price_for_an_unclassified_conflict_or_a_confirmed_price_or_zero_objection(self):
        self.missing_session(local=89, verified=95)
        self.checked("history_exact", json.dumps([self.sid, self.capture, [5.04, 95]]))
        self.checked("quote_rejection", json.dumps([self.sid, ["price_or_size"]]))
        self.check(False)  # An older refusal need not identify the disputed field.
        for details in (None, ["retired", ["archive_volume"]], [self.sid, []],
                        [self.sid, ["archive_volume", "unclassified"]], [self.sid, ["archive_close"]],
                        [self.sid, ["batch_close", "archive_volume"]]):
            with self.subTest(details=details):
                self.checked("quote_difference", json.dumps(details))
                self.assertIn(trail.A, self.check(False)["rows"])
        self.checked("quote_rejection", json.dumps([self.sid, ["zero_conflict"]]))
        self.checked("quote_difference", json.dumps([self.sid, ["archive_volume"]]))
        self.check(False)

    def test_ordinary_or_other_issue_refusals_do_not_invalidate_two_dated_prices(self):
        self.missing_session()
        self.checked("quote", "mismatch")
        self.checked("quote_rejection", json.dumps([self.sid, ["market", "name_or_class"]]))
        self.check(True)
        self.checked("quote_rejection", json.dumps(["retired", ["price_or_size", "zero_conflict"]]))
        self.checked("quote_difference", json.dumps(["retired", ["archive_close"]]))
        self.check(True)
        self.checked("quote_difference", json.dumps([self.sid, ["archive_close"]]))
        self.check(False)

    def test_pair_rejects_disputed_price_unconfirmed_batch_and_duplicate_listing(self):
        self.missing_session()
        for update in (dict(approved=False), dict(duplicate=True), dict(lastsale="$5.041"),
                       dict(volume="0"), dict(volume="134.1"), dict(name="Other Issuer Class B"),
                       dict(lastsale="5.04"), dict(symbol="NEW")):
            with self.subTest(**update):
                self.feed_pair(**update)
                self.check(False)
        self.feed_pair(netchange="2", pctchange="99%")
        self.check(True)  # The net change cannot certify or invalidate today's price.
        self.feed_pair(pending=True, netchange="1", pctchange="24.75%")
        self.check(True)
        self.feed_pair(pending=True, lastsale="$5.02")
        self.check(False)

    def test_bad_or_stale_receipt_cannot_be_bypassed_by_matching_prices(self):
        self.missing_session()
        for data in (None, [], [self.sid, self.capture, []], ["wrong", self.capture, [5.04, 134]],
                     [self.sid, self.capture+2, [5.04, 134]], [self.sid, self.capture, [5.03, 134]],
                     [self.sid, self.capture, [5.04, 135]]):
            with self.subTest(receipt=data):
                self.checked("history_close", json.dumps(data))
                self.assertIn(trail.A, self.check(False)["rows"])
        self.checked("history_close", json.dumps([self.sid, self.capture, [5.04, 134]]))
        for changes in (dict(asof=BASE), dict(securityId="old"), dict(volume=0),
                        dict(price=5.04001), dict(time=DAY+" 15:59:59"), dict(source="unverified")):
            with self.subTest(**changes), patch.dict(self.tencent, changes):
                save_json(self.archive, self.pending.quotes)
                self.check(False)
        save_json(self.archive, self.pending.quotes)
        self.check(True)
        save_json(self.archive, {"FISK": dict(self.tencent, price=5.05)})
        self.check(False)

    def test_a_confirmed_hold_vetoes_even_two_equal_closing_prints(self):
        self.missing_session()
        for name in ("emptySymbols", "haltedSymbols"):
            with patch.dict(self.status, {name: [K]}):
                self.check(False)
        self.check(False, cta=dict(day=DAY, previous={K: dict(previous=BASE, securityId=self.sid)}))
        self.check(False, zeroPending={K: dict(securityId=self.sid)})
        self.check(False, conflicts={K: "close"}, conflictIds={K: self.sid})
        for captured in (self.capture+60, 0, None, True, float("nan")):
            self.check(False, screenReceipts={K: dict(securityId=self.sid, captured=captured)})
        for price, shares in ((5.01, 134), (5.04, 0)):
            self.check(False, cta=dict(day=DAY, regular={K: dict(securityId=self.sid, close=price, volume=shares)}))
        with patch.dict(self.f.snap.items[K], dict(identityIssue="held")):
            self.check(False)
        self.check(True)
