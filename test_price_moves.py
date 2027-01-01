"""Authenticated price-only returns must leave every published source bar intact."""
from copy import deepcopy
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import duckdb

import close_preview
import close_review
import cloud_once as once
import preview_nasdaq
import preview_trail
from screen_data import save_json
import security_master as ids
from test_support import start_case
import test_preview_nasdaq as nasdaq
from test_preview_nasdaq import AWP, DAY, KEY, OTHER, PRIOR, tick
from test_preview_rebuild import packet
from test_screen_data import save_events
from test_updates import utc


class PriceMoves(unittest.TestCase):
    def pair(self, base=.235, close=.247, source="tencent_close"):
        f = self.f = start_case(self, nasdaq.PreviewNasdaq())
        # Four real SQLite series, including a directly confirmed return and
        # a cent-rounded one whose volumes already meet the older, stricter rule.
        f.rows[KEY][3:] = [base, close, close, close, close, 2500, source]
        f.precision_packet()
        self.sid = f.snap.items[KEY]["securityId"]
        f.home.mkdir(exist_ok=True)
        save_events(f.home, end=PRIOR)
        self.book = once.Actions(f.home)
        self.pending = SimpleNamespace(day=DAY, through=PRIOR, quotes={})
        self.now = utc("2026-12-31T06:00")
        self.folder = f.snap.dbfile.parent / "incoming"
        self.raw = [self.sid, PRIOR, 1, base, close, close, close, close, 2500, source]
        self.evidence()

    def market(self, day, price, shares, *, dated=None):
        peer, qty = (9.995, 850) if day == PRIOR else (10.245, 2500)
        with duckdb.connect() as con:
            con.execute("""COPY (SELECT symbol, ?::DATE AS date, 'Stock' AS asset_type,
                       x AS open, x AS high, x AS low, x AS close, volume
                       FROM (VALUES ('EX.A', ?, ?), ('EXB', ?, ?)) t(symbol,x,volume))
                       TO ? (FORMAT PARQUET)""",
                        [dated or day, price, shares, peer, qty, str(self.folder / (day + ".parquet"))])

    def publish(self, *, pending=False, **changes):
        f = self.f
        data = tick(**dict(self.quote, **changes))
        peer = tick("EXB", f.snap.issues[OTHER].name, lastsale="$10.245", netchange="0.25", pctchange="2.501%")
        fund = tick("AWP", f.snap.issues[AWP].name, lastsale="$10.26", volume="242842",
                    netchange="-0.17", pctchange="-1.63%")
        f.publish(data, peer, fund, asof=DAY, pending=pending, volumeRevision=0)

    def evidence(self, base=.2345, close=.2465):
        # Both local counts differ from the market file. Only the two
        # independent observations of today's traded shares agree.
        self.market(PRIOR, base, 905)
        self.market(DAY, close, 2490)
        a, b = Decimal(str(base)), Decimal(str(close))
        delta = b - a
        pct = (100 * delta / a).quantize(Decimal(".001"), rounding=ROUND_HALF_UP)
        self.quote = dict(lastsale=f"${b}", netchange=str(delta), pctchange=f"{pct}%", volume="2491")
        self.expected = [self.sid, self.raw[3], base, close, float(delta), float(pct), 1, PRIOR, "tencent_close"]
        self.publish()

    def review(self, day, **changes):
        row = close_review.read(self.f.db, day)
        close_review.save(self.f.db, day, dict(row, **changes))

    def read(self, *, moves=True, original_pricing=False):
        f = self.f
        status = dict(day=DAY, step=close_review.read(f.db, DAY)["step"], stages=[])
        _, blob, _ = close_preview.build(f.snap, status, self.pending, f.before, self.now,
                                         moves=moves, book=self.book, original_pricing=original_pricing)
        return packet(blob)

    def check(self, admitted):
        data = self.read()
        self.assertEqual(data["rows"][KEY], self.raw)
        self.assertEqual(data.get("priceMoves", {}).get(KEY), self.expected if admitted else None)
        if admitted:
            self.assertFalse(any(KEY in data.get(k, {}) for k in ("moves", "preciseMoves", "sourceMoves")))
        return data

    def test_thousandths_separate_price_evidence_and_leave_older_paths_intact(self):
        self.pair()
        old = self.read(moves=False)
        saved = deepcopy((self.f.snap.items, self.f.snap.trades))
        self.assertEqual(self.expected, [self.sid, .235, .2345, .2465, .012, 5.117, 1, PRIOR, "tencent_close"])
        for step, shares in ((3, "2491"), (4, "2490")):
            with self.subTest(step=step, shares=shares):
                self.review(DAY, step=step)
                self.publish(volume=shares)
                current = self.check(True)
                self.assertEqual(set(current["priceMoves"]), {KEY})
                self.assertEqual(set(current["moves"]), {AWP})
                self.assertEqual(set(current["preciseMoves"]), {OTHER})
                self.assertEqual(old["rows"], current["rows"])
                self.assertEqual((self.f.snap.items, self.f.snap.trades), saved)
                self.assertEqual(self.read(moves=False), old)

    def test_one_dollar_boundary_and_round_half_up_do_not_accept_truncation(self):
        self.pair(.999, 1.01, "tencent")
        self.evidence(.9994, 1.005)
        self.check(True)
        for previous, current in ((.9995, 1.005), (.9994, 1.015), (.9984, 1.005), (.9994, 1.0049)):
            with self.subTest(previous=previous, current=current):
                self.evidence(previous, current)
                self.check(False)

    def test_non_tencent_price_requires_equality_even_if_rounding_would_match(self):
        self.pair(source="market_history")
        self.check(False)
        self.evidence(.2345, .247)
        self.check(True)
        self.evidence(.235, .247)
        self.assertIn(KEY, self.check(False)["sourceMoves"])

    def test_both_market_sessions_positive_and_ready_are_required(self):
        self.pair()
        for step, market in ((1, "ready"), (2, "ready"), (3, "waiting"), (4, "unavailable")):
            with self.subTest(step=step, market=market):
                self.review(DAY, step=step, market=market)
                self.check(False)
        self.review(DAY, step=3, market="ready")
        for day, price, qty, wrong in ((PRIOR, .2345, 905, DAY), (DAY, .2465, 2490, PRIOR)):
            with self.subTest(day=day):
                (self.folder / (day + ".parquet")).unlink()
                self.check(False)
                self.market(day, price, qty, dated=wrong)
                self.check(False)
                self.market(day, price, 0)
                self.check(False)
                self.market(day, price, qty)
                self.check(True)

    def retain_append(self, day):
        path = self.folder / (day + ".parquet")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        saved = self.folder / "expansions" / f"{day}.{digest}.parquet"
        saved.parent.mkdir(exist_ok=True)
        saved.write_bytes(path.read_bytes())
        with duckdb.connect() as con:
            con.execute("COPY (SELECT * FROM read_parquet(?) WHERE symbol='EXB') TO ? (FORMAT PARQUET)",
                        [str(saved), str(path)])
        record = dict(at=close_review.read(self.f.db, day)["checked"], attempt=1, expanded=digest,
                      base=hashlib.sha256(path.read_bytes()).hexdigest(), candidates=0)
        return path, saved, record

    def save_append(self, day, record):
        with self.f.db as db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES(?,?)", ("market_expansion:" + day,
                       json.dumps(record) if isinstance(record, dict) else record))

    def test_new_rows_in_verified_expansion_are_for_comparison_only(self):
        self.pair()
        self.review(DAY, step=4)
        expected = self.check(True)
        bases = {}
        for day in (PRIOR, DAY):
            base, saved, record = self.retain_append(day)
            bases[base] = base.read_bytes()
            bases[saved] = saved.read_bytes()
            self.check(False)
            self.save_append(day, record)
            self.assertEqual(self.check(True), expected)
            old = self.read(original_pricing=True)
            self.assertNotIn(KEY, old.get("priceMoves", {}))
            self.assertEqual(old["rows"], expected["rows"])
            self.assertEqual(old["preciseMoves"], expected["preciseMoves"])
            self.assertEqual(old["moves"], expected["moves"])
        self.review(DAY, step=3)
        self.check(False)
        self.review(DAY, step=4)
        for changes in (dict(lastsale="$0.2464"), dict(volume="2492"), dict(name="Wrong issuer")):
            self.publish(**changes)
            self.check(False)
        self.publish()
        self.assertEqual(self.check(True), expected)
        for path, content in bases.items():
            self.assertEqual(path.read_bytes(), content)

    def test_damaged_or_future_supplement_does_not_poison_base_comparisons(self):
        self.pair()
        self.review(DAY, step=4)
        before = self.check(True)
        base, saved, record = self.retain_append(DAY)
        for bad in ("not JSON", None, dict(record, at=record["at"]+1), dict(record, at=1),
                    dict(record, attempt=True), dict(record, base="1"*64), dict(record, expanded="../invalid"),
                    dict(record, expanded=record["base"])):
            self.save_append(DAY, "null" if bad is None else bad)
            with self.subTest(record=bad):
                self.assertEqual(self.check(False)["preciseMoves"], before["preciseMoves"])
        self.save_append(DAY, record)
        self.check(True)
        content = saved.read_bytes()
        saved.write_bytes(b"broken")
        self.check(False)
        saved.write_bytes(content)
        # Even a matching digest cannot authorize an expansion that changed
        # another symbol already present in the first edition.
        with duckdb.connect() as con:
            con.execute("COPY (SELECT * REPLACE (volume+1 AS volume) FROM read_parquet(?) WHERE symbol='EXB')"
                        " TO ? (FORMAT PARQUET)", [str(saved), str(base)])
        self.save_append(DAY, dict(record, base=hashlib.sha256(base.read_bytes()).hexdigest()))
        self.check(False)

    def test_verified_nasdaq_identity_price_change_and_volume_are_independent_requirements(self):
        self.pair()
        for change in (dict(name="Other Issuer Inc. Class A Common Stock"),
                       dict(name="Example Inc. Class B Common Stock"), dict(symbol="EX/B"),
                       dict(lastsale="$0.2466"), dict(netchange="0.0119"), dict(pctchange="5.118%"),
                       dict(volume="2489"), dict(volume="2492"), dict(volume="0")):
            with self.subTest(change=change):
                self.publish(**change)
                self.assertIn(OTHER, self.check(False)["preciseMoves"])
        self.publish()
        self.check(True)
        self.publish(pending=True, pctchange="5.116%")
        self.check(False)
        self.f.path.unlink()
        self.publish(pending=True)
        self.check(False)

    def test_reused_listing_and_split_cannot_authorize_an_ordinary_return(self):
        self.pair()
        current = self.f.snap.items[KEY]
        for change in (dict(identityIssue="held"), dict(securityId="another-issue")):
            with self.subTest(change=change), patch.dict(current, change):
                data = self.read()
                self.assertNotIn(KEY, data.get("priceMoves", {}))
                self.assertNotIn(KEY, data["rows"])
        save_events(self.f.home, splits=[("EX-A", DAY, "5:6")], end=PRIOR)
        self.book = once.Actions(self.f.home)
        self.check(False)

    def late(self, day, stamp, **fields):
        entry = dict(securityId=self.sid, captured=stamp, **fields)
        entries = {KEY: entry}
        save_json(close_review.late_path(self.f.home, day), dict(
            day=day, entries=entries, digest=close_review.evidence_digest([day, entries])))
        return close_review.evidence_digest([day, KEY, entry])

    def test_each_preview_reads_originals_once_but_rechecks_the_next_build(self):
        self.pair()
        for day, stamp, price, volume in ((PRIOR, 1798599600, .2345, 905), (DAY, 1798686000, .2465, 2491)):
            proof = self.late(day, stamp - 1, c=[price, .34])
            receipt = dict(securityId=self.sid, proof=proof, captured=stamp,
                           quote=close_review.evidence_digest((price, volume)))
            self.review(day, screenReceipts={KEY: receipt})
        save_json(self.f.home / "closing_quotes" / (PRIOR + ".json"), {})
        with (patch.object(ids, "directory", wraps=ids.directory) as directory,
              patch.object(duckdb, "connect", wraps=duckdb.connect) as market,
              patch.object(close_review, "read_late", wraps=close_review.read_late) as late,
              patch.object(preview_trail, "loads", wraps=preview_trail.loads) as quotes):
            packet = self.check(True)
        self.assertEqual(set(packet["moves"]), {AWP})
        self.assertEqual(set(packet["preciseMoves"]), {OTHER})
        self.assertEqual((directory.call_count, market.call_count, late.call_count, quotes.call_count),
                         (1, 2, 2, 1))
        self.assertCountEqual([call.args[0].stem for call in late.call_args_list], [PRIOR, DAY])
        self.late(PRIOR, 1798599601, c=[.2345, .34])
        self.assertEqual(self.check(False)["rows"], packet["rows"])

    def test_rotation_during_preview_restarts_with_one_consistent_edition(self):
        self.pair()
        self.late(PRIOR, 1798599500, v=[850, 1200])
        read = close_review.read_late

        def rotate(path, **kwargs):
            saved = read(path, **kwargs)
            if "v" in saved["entries"][KEY]:
                self.late(PRIOR, 1798599601, c=[.2345, .34])
            return saved

        with patch.object(close_review, "read_late", side_effect=rotate) as reads:
            packet = self.check(False)
        self.assertEqual(reads.call_count, 2)
        self.assertEqual(packet, self.read())

    def test_restored_price_objection_cannot_be_parsed_as_a_volume_objection(self):
        self.pair()
        self.late(PRIOR, 1798599601, c=[.2345, .34])
        read = close_review.read_late
        replaced = []

        def replace_during_parse(path, **kwargs):
            if replaced:
                return read(path, **kwargs)
            replaced.append(path.stem)
            original = path.read_bytes()
            try:
                self.late(PRIOR, 1798599600, v=[850, 1200])
                return read(path, **kwargs)
            finally:
                path.write_bytes(original)

        with patch.object(close_review, "read_late", side_effect=replace_during_parse):
            packet = self.check(False)
        self.assertEqual(replaced, [PRIOR])
        self.assertEqual(packet, self.read())

    def test_retry_after_a_failed_parse_cannot_mix_two_editions(self):
        self.pair()
        self.late(PRIOR, 1798599601, c=[.2345, .34])
        inputs = preview_trail.Inputs(self.f.snap, self.f.db)
        path = close_review.late_path(self.f.home, PRIOR)
        original = path.read_bytes()
        with (patch.object(close_review, "read_late", side_effect=OSError("busy")),
              self.assertRaises(OSError)):
            inputs.late(self.f.home, PRIOR, {})
        self.late(PRIOR, 1798599600, v=[850, 1200])
        self.assertIn("v", inputs.late(self.f.home, PRIOR, {})[KEY])
        path.write_bytes(original)
        self.assertFalse(inputs.stable(self.f.db))

    def test_rotating_live_or_new_pending_nasdaq_batch_restarts_preview(self):
        self.pair()
        read = preview_nasdaq.read_batch

        def scenario(pending):
            self.publish()
            self.f.path.with_name("pending-volume.json").unlink(missing_ok=True)
            self.check(True)
            seen = []

            def rotate(*args, **kwargs):
                batch = read(*args, **kwargs)
                if not seen:
                    self.publish(pending=pending, lastsale="$0.2466")
                seen.append(batch)
                return batch

            with self.subTest(pending=pending):
                with patch.object(preview_nasdaq, "read_batch", side_effect=rotate):
                    packet = self.check(False)
                self.assertEqual(len(seen), 2)
                self.assertEqual(packet, self.read())

        for pending in (False, True):
            scenario(pending)

    def test_temporary_parquet_replacement_is_not_cached_under_restored_file(self):
        self.pair()
        self.market(PRIOR, .2325, 905)
        read = preview_trail.market_rows
        replaced = []

        def rotate(path, day):
            if day == PRIOR and not replaced:
                replaced.append(day)
                source = self.folder / path.name
                original = source.read_bytes()
                info = source.stat()
                try:
                    self.market(day, .2345, 905)
                    return read(path, day)
                finally:
                    source.write_bytes(original)
                    os.utime(source, ns=(info.st_atime_ns, info.st_mtime_ns))
            return read(path, day)

        with patch.object(preview_trail, "market_rows", side_effect=rotate):
            packet = self.check(False)
        self.assertEqual(replaced, [PRIOR])
        self.assertEqual(packet, self.read())

    def test_unavailable_file_identity_uses_and_cleans_a_private_parquet_copy(self):
        self.pair()
        read = preview_trail.market_rows
        copies = []

        def parse(path, day):
            copies.append(path)
            self.assertNotEqual(path.parent, self.folder)
            self.assertEqual(path.read_bytes(), (self.folder / path.name).read_bytes())
            return read(path, day)

        with (patch.object(preview_trail.store, "file_identity", return_value=None),
              patch.object(preview_trail, "market_rows", side_effect=parse)):
            self.check(True)
        self.assertCountEqual([path.stem for path in copies], [PRIOR, DAY])
        self.assertTrue(all(not path.parent.exists() for path in copies))

    def test_repeated_batch_rotation_cannot_publish_an_outdated_return(self):
        self.pair()
        read = preview_nasdaq.read_batch
        prices = iter(("$0.2466", "$0.2465"))

        def rotate(*args, **kwargs):
            batch = read(*args, **kwargs)
            self.publish(lastsale=next(prices))
            return batch

        with (patch.object(preview_nasdaq, "read_batch", side_effect=rotate),
              self.assertRaisesRegex(ValueError, "持续变化")):
            self.read()
        self.check(True)

    def test_market_read_failure_cannot_poison_an_independent_price_check(self):
        self.pair()
        reader = preview_trail.market_rows
        attempts = []

        def retry(path, day):
            attempts.append(day)
            if len(attempts) == 1:
                raise OSError("temporarily unavailable")
            return reader(path, day)

        with patch.object(preview_trail, "market_rows", side_effect=retry):
            packet = self.check(True)
        self.assertEqual(attempts, [PRIOR, PRIOR, DAY])
        self.assertEqual(set(packet["moves"]), {AWP})
        self.assertNotIn("preciseMoves", packet)
        self.assertEqual(set(self.read()["preciseMoves"]), {OTHER})

    def test_concurrent_market_or_review_edit_discards_earlier_comparisons(self):
        self.pair()
        reader = preview_trail.market_rows

        def scenario(source):
            self.market(PRIOR, .2345, 905)
            changed = []

            def rotate(path, day):
                original = reader(path, day)
                if day == DAY and not changed:
                    changed.append(day)
                    if source == "parquet":
                        self.market(PRIOR, .2325, 905)
                    else:
                        self.review(PRIOR, zeroPending={KEY: dict(securityId=self.sid)})
                return original

            with self.subTest(source=source), patch.object(preview_trail, "market_rows", side_effect=rotate):
                packet = self.check(False)
                self.assertEqual(changed, [DAY])
            self.assertEqual(packet, self.read())

        for source in ("parquet", "review"):
            scenario(source)

    def test_exact_price_receipt_can_settle_only_its_own_issue_and_observation(self):
        self.pair()
        # Only yesterday was rounded. The bar, the market file and the
        # resolution receipt intentionally do not have the same precision.
        self.evidence(.2345, .247)
        for day, stamp, price, shares in ((PRIOR, 1798599600, .2345, 905), (DAY, 1798686000, .247, 2491)):
            proof = self.late(day, stamp - 1, c=[price, .34])
            receipt = dict(securityId=self.sid, captured=stamp, proof=proof,
                           quote=close_review.evidence_digest((price, shares)))
            self.check(False)
            for change in (dict(securityId="other"), dict(proof="0" * 64),
                           dict(quote=close_review.evidence_digest((price + .0001, shares))),
                           dict(quote=close_review.evidence_digest((price, 0))),
                           dict(quote=close_review.evidence_digest((price, shares + 3)))):
                with self.subTest(day=day, change=change):
                    self.review(day, screenReceipts={KEY: dict(receipt, **change)})
                    self.check(False)
            self.review(day, screenReceipts={KEY: receipt})
            self.check(True)

    def test_receipt_before_objection_never_retires_that_objection(self):
        self.pair()
        for day, stamp, price, volume in ((PRIOR, 1798599600, .2345, 905), (DAY, 1798686000, .2465, 2491)):
            proof = self.late(day, stamp - 1, c=[price, .34])
            receipt = dict(securityId=self.sid, proof=proof, quote=close_review.evidence_digest((price, volume)))
            for at, expected in ((stamp - 2, False), (stamp, True)):
                with self.subTest(day=day, captured=at):
                    self.review(day, screenReceipts={KEY: dict(receipt, captured=at)})
                    self.check(expected)

    def test_prior_positive_share_dispute_requires_the_actual_price_and_positive_volume(self):
        self.pair()
        self.market(PRIOR, .2345, 1150)
        f = self.f
        owner = SimpleNamespace(baseline=f.snap.baseline, identities=f.snap.issues,
                                blocked=lambda *_: False)
        quote = {KEY: (.2345, 1150)}
        result = close_review.compare(owner, f.db, PRIOR, [], secondary=quote,
                                      fresh_late=(quote, 1798599600, {}))
        self.assertEqual(result["conflictFields"][KEY], ["v"])
        self.assertEqual(result["conflictIds"][KEY], self.sid)
        self.review(PRIOR, **result)
        for observation in ([.2345, 1150], [.2346, 1150], [.2345], [.2345, None],
                            [.2345, 0], [.2345, -1], [.2345, True], [.2345, 2.5], [None, 1150]):
            with self.subTest(observation=observation):
                self.review(PRIOR, nasdaqDisputes={KEY: observation})
                self.check(observation == [.2345, 1150])
        self.review(PRIOR, **result)
        self.review(PRIOR, conflictFields={KEY: ["c", "v"]})
        self.check(False)

    def test_only_the_affected_security_loses_an_unresolved_price_or_zero_trade_check(self):
        self.pair()
        for day in (PRIOR, DAY):
            for fields, admitted in ((dict(v=[850, 1200]), True), (dict(v=[850, 0]), False),
                                     (dict(c=[.235, .31]), False)):
                with self.subTest(day=day, fields=fields):
                    self.late(day, 1798599500 if day == PRIOR else 1798685900, **fields)
                    self.assertIn(OTHER, self.check(admitted)["preciseMoves"])
            close_review.late_path(self.f.home, day).unlink()
        self.review(PRIOR, zeroPending={KEY: dict(securityId=self.sid)})
        self.check(False)
        self.review(PRIOR, zeroPending={KEY: dict(securityId="former")})
        self.check(True)

    def test_dated_local_print_cannot_contradict_either_market_close(self):
        self.pair()
        for day, raw, exact in ((PRIOR, .235, .2345), (DAY, .247, .2465)):
            for price, allowed in ((raw, True), (exact, True), (exact + .0001, False)):
                with self.subTest(day=day, price=price):
                    quote = {KEY[2:]: dict(asof=day, time=day + " 16:01:01", price=price,
                                           volume=850 if day == PRIOR else 2500,
                                           source="tencent_us", securityId=self.sid)}
                    if day == PRIOR:
                        save_json(self.f.home / "closing_quotes" / (day + ".json"), quote)
                    else:
                        self.pending.quotes = quote
                    self.check(allowed)
            if day == PRIOR:
                (self.f.home / "closing_quotes" / (day + ".json")).unlink()

    def test_cta_regular_close_is_bound_to_each_traded_day_and_current_issue(self):
        self.pair()
        for day, exact in ((PRIOR, "0.234500"), (DAY, "0.246500")):
            for sid, close, expected in ((self.sid, "0.400000", False), ("other", "0.400000", True),
                                         (self.sid, exact, True)):
                with self.subTest(day=day, current=sid == self.sid, close=close):
                    trade = dict(securityId=sid, symbol="EX.A", market="NYSE", line=8,
                                 high="0.500000", low="0.200000", close=close, volume="2000.000000")
                    tape = dict(day=day, sha256="1" * 64, previous={}, whenIssued={}, regular={KEY: trade})
                    self.review(day, cta=tape)
                    self.assertIn(OTHER, self.check(expected)["preciseMoves"])
