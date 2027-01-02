"""Synthetic US close packets. No network, live data or workspace credentials."""
from datetime import datetime, timedelta
import json
import unittest
from unittest.mock import patch

import company_logos
import market_cap as market
import security_master
import tencent_caps as tc
from test_support import start_case
import test_market_cap as fixture
import test_screen_boundaries as boundaries

DAY = fixture.DAY  # XNYS 13:00 early close


def packet(code="ABC", **changes):
    x = [""] * 73
    fields = {0: f'v_us{code}="200', 2: code + ".OQ", 3: "10.25", 6: "2500",
              30: DAY + " 13:00:01", 35: "USD", 36: "2500", 44: "3.50000",
              45: "102.50000", 46: "Alpha Inc.", 53: "102.50000", 56: "GP",
              62: "1000000000", 63: "40000000", 72: '";'}
    for i, value in {**fields, **{int(k): v for k, v in changes.items()}}.items():
        x[i] = value
    return ("~".join(x) + "\n").encode()


class BackupTests(unittest.TestCase):
    def setUp(self):
        case = start_case(self, fixture.MarketCapTests())
        self.case = case
        self.snap = case.snap
        self.snap.issues = {}
        self.issue("ABC")
        self.case.now.return_value = datetime(2026, 12, 24, 13, 35, tzinfo=market.ET)
        get = patch.object(tc.Feeds, "get", side_effect=AssertionError("unexpected request"))
        self.get = get.start()
        self.addCleanup(get.stop)
        self.path = market.backup_path(self.snap, DAY)

    def issue(self, code):
        key = "s:" + code
        item = self.snap.items[key]
        self.snap.issues[key] = security_master.Security(
            key, item["securityId"], item["name"], item["category"], "Q", None, DAY, "")

    def fail(self):
        self.case.request.side_effect = market.FeedUnavailable("HTTP 503")
        with self.assertLogs("market_cap", "WARNING"):
            self.assertIsNone(market.refresh(self.snap))

    def test_outage_reuse_recovery_and_evidence_separation(self):
        self.fail()
        self.assertEqual(market.ensure_backup(self.snap, [packet()]), 1)
        before = market.revision(self.snap)
        batch = market.catalog(self.snap)
        self.assertEqual(batch["source"], "Tencent")
        self.assertEqual(batch["asOf"], DAY)
        self.assertEqual(batch["caps"], {"s:ABC": 10_250_000_000})
        self.assertEqual(market.screen_data_source(self.snap, DAY), (batch["caps"], DAY, "Tencent"))
        self.assertEqual(market.cap_basis({"capSource": batch["source"]}), "腾讯美股收盘")
        self.assertNotIn("volumes", batch)
        self.assertFalse((self.path.parent / "source.json").exists())
        self.assertEqual(market.cached_closes(self.path.parent, DAY, self.snap.items), {})
        self.assertEqual(company_logos._eligible(self.snap, batch)[1], {"s:ABC": None})
        self.assertEqual(company_logos._eligible(self.snap, dict(batch, asOf=None))[1], {})
        market.ensure_backup(self.snap, ())
        self.get.assert_not_called()
        self.case.request.side_effect = None
        self.case.now.return_value = self.case.now.return_value.replace(hour=15)
        self.assertEqual(market.refresh(self.snap), 1)
        market.ensure_backup(self.snap, [packet()])
        self.assertEqual(market.catalog(self.snap)["source"], "Nasdaq")
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {"s:ABC": 45679})
        self.assertNotEqual(market.revision(self.snap), before)
        self.assertEqual(self.case.request.call_count, 2)
        self.get.assert_not_called()

    def test_no_request_before_primary_or_if_already_valid(self):
        market.ensure_backup(self.snap, ())
        self.assertFalse(self.path.exists())
        market.refresh(self.snap)
        market.ensure_backup(self.snap, ())
        self.get.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_truncated_or_empty_market_caps_cannot_displace_good_backup(self):
        items = {f"A{i}":dict(self.snap.items["s:ABC"], id=f"s:A{i}", symbol=f"A{i}") for i in range(1000)}
        daily = {item["id"]:(10.25, 2500, None) for item in items.values()}
        quotes = [fixture.quote(symbol=s, cap="1234" if s == "A0" else "0") for s in items]
        with patch.object(market, "daily_observations", return_value=daily), \
                patch.object(market.screen_data, "stock_listings", return_value=items):
            for body in (fixture.feed(quotes[0]), fixture.feed(*quotes, asof=None)):
                with self.assertRaisesRegex(ValueError, "当日可用市值不足"):
                    market._validate(self.snap, DAY, body)

    def test_missing_only_and_untrusted_primary_date(self):
        self.case.item("BCD", "Bravo Corp. Common Stock")
        self.issue("BCD")
        self.case.bars([("ABC", DAY, 10.25, 2500), ("BCD", DAY, 10.25, 2500)])
        self.case.request.return_value = fixture.feed(fixture.quote(), asof="2026-12-23")
        with self.assertLogs("market_cap", "WARNING"):
            market.refresh(self.snap)
        self.get.side_effect = None
        self.get.return_value = packet("BCD", **{"46":"Bravo Corp."}), {}
        self.assertEqual(market.ensure_backup(self.snap, [packet()]), 2)
        self.assertEqual(self.get.call_args.args[1], tc.URL + "usBCD")
        self.assertEqual(market.ensure_backup(self.snap, ()), 2)
        self.get.assert_called_once()

    def test_invalid_evidence_does_not_enter_screen(self):
        self.fail()
        for changes in ({"2":"ABC.N"}, {"2":"OTHER.OQ"}, {"3":"10.41"}, {"6":"2400"},
                        {"6":"2200","36":"2200"}, {"30":DAY+" 12:59:59"}, {"30":DAY+" 16:01:00"},
                        {"35":"CNY"}, {"45":"0.00001"}, {"46":"Other Corp."}, {"56":"GP-ETF"},
                        {"30":DAY+" 13:58:59"},
                        {"62":"1000000"}, {"53":"NaN"}, {"45":"-1.00"}, {"42":"1:5"},
                        {"45":"102.50","53":"102.50"}, {"62":"0"}, {"35":""}, {"46":""}):
            with self.subTest(changes=changes), self.assertLogs("market_cap", "WARNING"):
                self.assertEqual(market.ensure_backup(self.snap, [packet(**changes)]), 0)
                self.assertFalse(self.path.exists())
                self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
        self.get.assert_not_called()

    def test_code_collision_and_conflicting_prints(self):
        self.fail()
        with self.assertLogs("market_cap", "WARNING"):
            self.assertEqual(market.ensure_backup(self.snap, [packet(), packet(**{"45":"104.00000"})]), 0)
        self.assertFalse(self.path.exists())
        with patch.object(tc, "qq_code", return_value="ABC"):
            self.snap.issues["s:X"] = self.snap.issues["s:ABC"]
            self.assertFalse(tc.listings(self.snap, DAY, self.snap.items))
        self.get.assert_not_called()

    def test_new_day_new_sid_conflict_and_tampered_cache(self):
        self.fail()
        market.ensure_backup(self.snap, [packet()])
        self.assertTrue(market.screen_data_source(self.snap, DAY)[0])
        self.assertEqual(market.screen_data_source(self.snap, "2026-12-23")[0], {})
        with patch.object(market.close_review, "current", return_value={"conflicts":{"s:ABC":"disputed"}}):
            self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
        self.snap.items["s:ABC"]["securityId"] = "other"
        self.snap.issue_stamp += 1
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
        self.snap.issue_stamp -= 1
        self.snap.items["s:ABC"]["securityId"] = "s:ABC-issue"
        self.assertTrue(market.screen_data_source(self.snap, DAY)[0])
        data = json.loads(self.path.read_bytes())
        data["rows"]["s:ABC"][9] = "Wrong"
        market.screen_data.save_json(self.path, data)
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})

    def test_repeated_outage_obeys_backoff(self):
        self.fail()
        self.get.side_effect = tc.Unavailable()
        with self.assertLogs("market_cap", "WARNING"):
            market.ensure_backup(self.snap, ())
            market.ensure_backup(self.snap, ())
        self.get.assert_called_once()
        self.assertFalse(self.path.exists())
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})

    def test_bounded_session_and_no_future_rows(self):
        self.fail()
        self.case.now.return_value = datetime(2026, 12, 28, 10, tzinfo=market.ET)
        market.ensure_backup(self.snap, [packet()])
        self.get.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_new_listing_has_independent_retry_budget_and_partial_batch_stays_pending(self):
        self.fail()
        self.case.item("BCD", "Bravo Corp. Common Stock")
        self.issue("BCD")
        self.case.bars([("ABC", DAY, 10.25, 2500), ("BCD", DAY, 10.25, 2500)])
        self.get.side_effect = tc.Unavailable()
        with self.assertLogs("market_cap", "WARNING"):
            self.assertEqual(market.ensure_backup(self.snap, [packet()]), 0)
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
        self.assertIn("s:ABC", tc.read(self.path, DAY))
        self.assertEqual(self.get.call_count, 1)
        budget = self.path.with_name("tencent-attempt.json")
        market.screen_data.save_json(budget, {"day":DAY, "securities":{"s:XYZ-issue":[4, 0]}})
        self.get.side_effect = None
        self.get.return_value = packet("BCD", **{"46":"Bravo Corp."}), {}
        self.assertEqual(market.ensure_backup(self.snap, ()), 2)
        self.assertEqual(self.get.call_args.args[1], tc.URL + "usBCD")

    def test_later_contradiction_removes_cached_cap_until_rechecked(self):
        self.fail()
        self.assertEqual(market.ensure_backup(self.snap, [packet()]), 1)
        different = packet(**{"45":"123.00000","53":"123.00000","62":"1200000000"})
        with self.assertLogs("market_cap", "WARNING"):
            self.assertEqual(market.ensure_backup(self.snap, [different]), 0)
            self.assertEqual(market.ensure_backup(self.snap, ()), 0)
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
        self.assertFalse(tc.read(self.path, DAY))
        self.get.assert_not_called()

    def test_wrong_issuer_or_class_in_the_display_label_never_binds_an_amount(self):
        self.fail()
        for name in ("Other Corp.", "Alpha Inc. Class B"):
            with self.subTest(name=name), self.assertLogs("market_cap", "WARNING"):
                self.assertEqual(market.ensure_backup(self.snap, [packet(**{"1": name})]), 0)
                self.assertFalse(market.screen_data_source(self.snap, DAY)[0])
        for name in ("阿尔法公司", "Alpha Inc."):
            body = packet(**{"1": name}).decode().encode("gb18030")
            self.assertEqual(market.ensure_backup(self.snap, [body]), 1)
        self.get.assert_not_called()

    def test_cached_amount_is_withdrawn_after_new_same_day_identity_or_price_evidence(self):
        for fields in ({"1": "Other Corp."}, {"46": "Other Corp."}, {"56": "ETF"},
                       {"2": "ABC.N"}, {"3": "25.45"}, {"6": "5000", "36": "5000"},
                       {"45": "123.00000", "53": "123.00000", "62": "1200000000"}):
            with self.subTest(fields=fields):
                case = BackupTests()
                case.setUp()
                try:
                    case.fail()
                    self.assertEqual(market.ensure_backup(case.snap, [packet()]), 1)
                    before = market.revision(case.snap)
                    with self.assertLogs("market_cap", "WARNING"):
                        self.assertEqual(market.ensure_backup(case.snap, [packet(**fields)]), 0)
                        self.assertEqual(market.ensure_backup(case.snap, [packet(**fields)]), 0)
                        self.assertEqual(market.ensure_backup(case.snap, [packet()]), 0)
                    self.assertNotEqual(market.revision(case.snap), before)
                    self.assertFalse(market.screen_data_source(case.snap, DAY)[0])
                    case.get.assert_not_called()
                    case.case.now.return_value += timedelta(minutes=31)
                    case.get.side_effect = None
                    case.get.return_value = packet(), {}
                    self.assertEqual(market.ensure_backup(case.snap, ()), 1)
                    case.get.assert_called_once()
                finally:
                    case.doCleanups()

    def test_existing_legacy_packet_can_be_read_without_a_new_request(self):
        self.fail()
        columns = (0, 2, 3, 6, 30, 35, 36, 45, 46, 53, 56, 62, 42)
        parts = packet().decode().split("~")
        rows = {"s:ABC": ["s:ABC-issue", *(parts[i] for i in columns)]}
        def save():
            market.screen_data.save_json(self.path, dict(
                source="Tencent", day=DAY, schema=1, sha256=tc.fingerprint(rows), rows=rows))
        save()
        original = self.path.read_bytes()
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {"s:ABC": 10_250_000_000})
        self.assertEqual(self.path.read_bytes(), original)
        rows["s:ABC"][9] = "Other Corp."
        save()
        self.assertFalse(market.screen_data_source(self.snap, DAY)[0])
        self.get.assert_not_called()

    def test_live_price_conflict_alone_invalidates_a_backup_revision(self):
        self.fail()
        self.assertEqual(market.ensure_backup(self.snap, [packet()]), 1)
        before = market.revision(self.snap)
        issue = {"conflicts": {"s:ABC": "price"}, "conflictFields": {"s:ABC": ["c"]}}
        with patch.object(market.close_review, "current", return_value=issue):
            self.assertFalse(market.catalog(self.snap)["caps"])
            self.assertNotEqual(before, market.revision(self.snap))
        self.assertEqual(market.revision(self.snap), before)
        self.assertTrue(market.catalog(self.snap)["caps"])

    def test_another_issue_cannot_revoke_the_current_cap_or_change_its_revision(self):
        self.fail()
        self.assertEqual(market.ensure_backup(self.snap, [packet()]), 1)
        before = market.revision(self.snap)
        key = "s:ABC"
        current = self.snap.items[key]["securityId"]
        for identity in ("former", current, None):
            for proof in (dict(conflicts={key: "price"}, conflictIds={key: identity}),
                          dict(zeroPending={key: {"securityId": identity}})):
                with self.subTest(proof=proof), patch.object(market.close_review, "current", return_value=proof):
                    self.assertEqual(bool(market.catalog(self.snap)["caps"]), identity == "former")
                    self.assertEqual(market.revision(self.snap) == before, identity == "former")
        mixed = dict(conflicts={key: "price"}, conflictIds={key: "former"},
                     zeroPending={key: {"securityId": current}})
        self.assertIn(key, market.close_review.conflicts(mixed, items=self.snap.items))
        mixed["conflictIds"][key] = current
        mixed["zeroPending"][key]["securityId"] = "former"
        self.assertEqual(market.close_review.conflicts(mixed, items=self.snap.items), {key: "price"})

    def test_wait_for_the_actual_print_time_on_a_warm_cache(self):
        self.fail()
        moment = self.case.now.return_value
        self.case.now.return_value = moment.replace(minute=55)
        self.assertEqual(market.ensure_backup(self.snap, [packet(**{"30": DAY+" 13:45:00"})]), 1)
        self.case.now.return_value = moment
        self.assertFalse(market.catalog(self.snap)["caps"])
        self.case.now.return_value = moment.replace(minute=45)
        self.assertTrue(market.catalog(self.snap)["caps"])
        self.get.assert_not_called()

    def test_rounded_price_and_correct_cap_field(self):
        self.fail()
        self.assertEqual(market.ensure_backup(self.snap, [packet(**{"45":"102.47000","53":"102.47000"})]), 1)
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0]["s:ABC"], 10_247_000_000)

    def test_depositary_ratio_is_a_check_not_a_multiplier(self):
        name = "Alpha Inc. American Depositary Shares each representing eight Ordinary Shares"
        self.assertTrue(tc._depositary_matches(name, "1:8"))
        self.assertFalse(tc._depositary_matches(name, "1:5"))
        self.assertFalse(tc._depositary_matches(name, "8:1"))
        self.snap.items["s:ABC"]["name"] = name
        self.issue("ABC")
        self.fail()
        self.assertEqual(market.ensure_backup(self.snap, [packet(**{"42":"1:8"})]), 1)
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0]["s:ABC"], 10_250_000_000)

    def test_basis_review_blocks_vendor_number(self):
        self.fail()
        self.snap.items["s:ABC"]["issuerCik"] = 2003292
        with self.assertLogs("market_cap", "WARNING"):
            self.assertEqual(market.ensure_backup(self.snap, [packet()]), 0)
        self.assertFalse(market.screen_data_source(self.snap, DAY)[0])


class BackupScreenTests(unittest.TestCase):
    def test_wrong_issuer_is_excluded_at_three_quarters_coverage_but_valid_peers_can_pass(self):
        f = start_case(self, boundaries.DatedEvidenceTests())
        snap, day = f.snap, f.case.day
        snap.issues = {k: security_master.Security(
            k, item["securityId"], item["name"], item["category"], "Q", None, f.case.days[0], "")
            for k, item in snap.items.items()}
        f.formula("C>0;")
        for key in (day, "source", "base-source"):
            market.cache_path(snap, key).unlink(missing_ok=True)
        (f.root / "closing_quotes" / (day + ".json")).unlink(missing_ok=True)
        now = market.session_close(day) + timedelta(minutes=35)
        self.enterContext(patch.object(market, "_now", return_value=now))
        self.enterContext(patch.object(market, "_download", side_effect=market.FeedUnavailable("503")))
        self.enterContext(patch.object(tc.Feeds, "get", side_effect=AssertionError("unexpected request")))
        with self.assertLogs("market_cap", "WARNING"):
            market.refresh(snap)
        packets = [packet(item["symbol"], **{
            "1": "Other Corp." if key == "s:ZZXA" else item["name"], "46": item["name"],
            "3": format(item["close"], ".2f"), "6": "4000", "36": "4000", "30": day + " 16:00:01",
            "45": format(item["close"], ".5f"), "53": format(item["close"], ".5f"), "62": "100000000"})
            for key, item in snap.items.items()]
        self.assertEqual(market.ensure_backup(snap, packets), 3)
        report = f.case.run_case()
        self.assertEqual(report["meta"]["capSource"], "Tencent")
        self.assertEqual(report["audit"]["checked"], 9)
        rows = {r["symbol"]: r for r in report["rows"]}
        self.assertNotIn("ZZXA", rows)
        self.assertEqual(rows["ZZXC"]["status"], "pass")
