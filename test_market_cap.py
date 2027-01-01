"""Offline market-cap tests against a small, pinned US stock snapshot."""
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb

import daily_store as store
import market_cap as market


DAY = "2026-12-24"
NOW = datetime(2026, 12, 27, 10, tzinfo=market.ET)  # Sunday after an early close and holiday.


def quote(symbol="ABC", name="Alpha Inc. Common Stock", price="$10.25", volume="2500", cap="45,678.90"):
    return dict(symbol=symbol, name=name, lastsale=price, volume=volume, marketCap=cap)


def feed(*rows, asof=DAY):
    return json.dumps(dict(status={"rCode": 200}, data={"asOf": asof, "rows": list(rows)})).encode()


class MarketCapFeedTests(unittest.TestCase):
    @patch.object(market.requests, "get")
    def test_http_failure_reports_status_without_following_or_reading_body(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 503
        with self.assertRaisesRegex(ValueError, r"^Nasdaq 市值抓取失败，HTTP 503$"):
            market._download()
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertTrue(get.call_args.kwargs["stream"])
        response.iter_content.assert_not_called()
        get.return_value.__exit__.assert_called_once()

    @patch.object(market, "MAX_FEED_BYTES", 6)
    @patch.object(market.requests, "get")
    def test_limit_applies_to_decoded_bytes_and_stops_at_first_excess(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.return_value = [b"abc", b"def"]
        self.assertEqual(market._download(), b"abcdef")
        chunks = iter([b"abc", b"defg", b"unread"])
        response.iter_content.return_value = chunks
        with self.assertRaisesRegex(ValueError, "Nasdaq 市值响应超过 6 字节"):
            market._download()
        self.assertEqual(list(chunks), [b"unread"])
        self.assertEqual(get.return_value.__exit__.call_count, 2)


class MarketCapTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.file = self.root / "quotes.parquet"
        self.snap = SimpleNamespace(
            dbfile=self.root / "updates" / "daily.sqlite3", files={"s": (self.file, "zero_volume")},
            items={}, version=0, issue_stamp=0, asof=DAY, directory_day=DAY,
        )
        clock = patch.object(market, "_now", return_value=NOW)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        provider = patch.object(market, "_download", return_value=feed(quote()))
        self.request = provider.start()
        self.addCleanup(provider.stop)
        self.item("ABC", "Alpha Inc. - Common Stock")
        self.bars([("ABC", DAY, 10.25, 2500)])

    def item(self, symbol, name, category="equity_candidate", kind="s", **extra):
        key = kind + ":" + symbol
        self.snap.items[key] = dict(id=key, name=name, symbol=symbol, category=category,
                                    last=DAY, close=10.25, securityId=key + "-issue", **extra)
        return self.snap.items[key]

    def bars(self, rows):
        with duckdb.connect() as conn:
            conn.execute("CREATE TABLE daily(symbol VARCHAR, date_et DATE, close DOUBLE, volume DOUBLE)")
            conn.executemany("INSERT INTO daily VALUES (?, ?, ?, ?)", rows)
            conn.execute("COPY daily TO ? (FORMAT PARQUET)", [str(self.file)])

    def caps(self):
        return market.catalog(self.snap)["caps"]

    def test_signed_snapshot_and_read_only_catalog(self):
        empty = market.revision(self.snap)
        self.assertEqual(self.caps(), {})
        self.request.assert_not_called()
        self.assertFalse(market._folder(self.snap).exists())
        self.assertEqual(market.refresh(self.snap), 1)
        published = market.revision(self.snap)
        original = market.screen_data.read_json(market._folder(self.snap) / "source.json")
        self.assertEqual(original["identityRevision"], str(self.snap.issue_stamp))
        self.assertEqual(original["volumeRevision"], getattr(self.snap, "volume_revision", 0))
        self.assertNotEqual(published, empty)
        self.assertEqual(market.catalog(self.snap), dict(day=DAY, version=0, identityRevision="0",
                                                        source="Nasdaq", asOf=DAY, caps={"s:ABC": 45679}))
        market.refresh(self.snap)
        self.assertEqual(published, market.revision(self.snap))
        self.request.assert_called_once_with()

    def test_empty_date_requires_both_coverage_and_a_large_matching_batch(self):
        raw = feed(quote(), asof=None)
        with self.assertRaisesRegex(ValueError, "匹配 1/1，可用市值 1"):
            market._validate(self.snap, DAY, raw)
        with patch.object(market, "MIN_UNDATED_MATCHES", 1):
            self.assertEqual(market._validate(self.snap, DAY, raw)["counts"]["matched"], 1)
            self.item("BB", "Another Inc. Common Stock")
            self.bars([("ABC", DAY, 10.25, 2500), ("BB", DAY, 10.25, 2500)])
            with self.assertRaises(ValueError):
                market._validate(self.snap, DAY, raw)

    def test_holiday_is_not_a_session_and_old_caps_expire_after_next_close(self):
        market.refresh(self.snap)
        previous = market.revision(self.snap)
        self.assertEqual(market._latest(NOW), DAY)
        self.assertEqual(market._latest(datetime(2026, 12, 24, 13, 29, tzinfo=market.ET)), "2026-12-23")
        self.assertEqual(market._latest(datetime(2026, 12, 24, 13, 30, tzinfo=market.ET)), DAY)
        self.now.return_value = datetime(2026, 12, 28, 16, 31, tzinfo=market.ET)
        self.assertNotEqual(previous, market.revision(self.snap))
        self.assertEqual(self.caps(), {})
        self.snap.asof = "2026-12-28"
        self.assertEqual(self.caps(), {})
        market.refresh(self.snap)
        self.request.assert_called_once()

    def test_prior_logo_eligibility_is_read_only_bound_to_the_last_session_and_issue(self):
        self.request.return_value = feed(quote(cap="10000000000"))
        self.assertEqual(market.refresh(self.snap), 1)
        today = "2026-12-28"
        self.snap.directory_day = self.snap.asof = today
        item = self.snap.items["s:ABC"]
        item.update(last=today, first="2024-02-08", close=12)
        self.snap.version = 42
        self.snap.issue_stamp = 33
        issue = SimpleNamespace(sid=item["securityId"], start=item["first"], status="")
        book = {"s:ABC": issue}
        directory = self.enterContext(patch.object(market.security_master, "directory", return_value=(DAY, book)))

        def marks(minimum=10**10):
            return market.previous_logo_ids(self.snap, self.snap.asof, minimum)

        self.assertEqual(marks(), (DAY, {"s:ABC": item["securityId"]}))
        directory.assert_called_once_with(self.snap.dbfile, DAY, exact=True)
        self.assertFalse(marks(10**10 + 1)[1])
        self.assertFalse(self.caps())
        self.assertEqual(market.screen_data_source(self.snap, today)[0], {})
        for change in (dict(securityId="reused"), dict(identityIssue=True), dict(first=today),
                       dict(issueStart=today), dict(name="New Company Inc. Common Stock"), dict(last=DAY)):
            self.snap.items["s:ABC"] = dict(item, **change)
            self.assertFalse(marks()[1], change)
        self.snap.items["s:ABC"] = item
        issue.status = "待核"
        self.assertFalse(marks()[1])
        issue.status = ""
        issue.sid = "retired"
        self.assertFalse(marks()[1])
        issue.sid = item["securityId"]
        self.snap.asof = self.snap.directory_day = item["last"] = "2026-12-29"
        self.assertFalse(marks()[1])
        self.snap.asof = self.snap.directory_day = item["last"] = today
        prior = market.cache_path(self.snap, DAY)
        data = json.loads(prior.read_bytes())
        for change in [dict(source="other"), dict(files=[]), dict(listingRules=-1),
                       dict(asOf=today), dict(sourceSHA256="0"*64),
                       dict(entries={"s:ABC": [item["securityId"], 10.25, 11_000_000_000]})]:
            prior.write_text(json.dumps(dict(data, **change)), encoding="utf8")
            self.assertFalse(marks()[1], change)
        prior.write_text(json.dumps(data), encoding="utf8")
        self.assertTrue(marks()[1])
        market.cache_path(self.snap, today).write_text("{}", encoding="utf8")
        self.assertFalse(marks()[1])
        self.request.assert_called_once_with()

    def test_undated_cache_requires_window_and_evidence_even_on_reuse(self):
        self.request.return_value = feed(quote(), asof=None)
        with patch.object(market, "MIN_UNDATED_MATCHES", 1):
            self.assertEqual(market.refresh(self.snap), 1)
            self.assertIsNone(market.catalog(self.snap)["asOf"])
            path = market.cache_path(self.snap, DAY)
            original = json.loads(path.read_bytes())
            for change in [dict(asOf="2026-12-23"), dict(captured="2026-12-24T11:00:00-05:00"),
                           dict(captured="2026-12-27T10:00:00"), dict(checked=2)]:
                path.write_text(json.dumps(dict(original, **change)), encoding="utf-8")
                self.assertFalse(self.caps())
            self.assertEqual(market.refresh(self.snap), 1)
            self.assertEqual(self.caps(), {"s:ABC": 45679})
            self.request.assert_called_once()

    def test_only_rounded_baseline_shares_with_same_id_and_no_conflict(self):
        self.snap.baseline = {"s": DAY}
        self.snap.items["s:ABC"]["first"] = DAY
        for raw, actual, source, expected in [(2500, 2450, "ayush", True), (2500, 2551, "ayush", False),
                                              (2501, 2525, "ayush", False), (2500, 2512, "other", False)]:
            with patch.object(market, "daily_observations", return_value={"s:ABC": (10.25, raw, source)}):
                batch = market._validate(self.snap, DAY, feed(quote(volume=actual)))
                self.assertEqual(bool(batch["volumes"]), expected)
                if expected:
                    market.screen_data.save_json(market.cache_path(self.snap, DAY), batch)
                    market._save_source(self.snap, dict(day=DAY, verified=True, captured=NOW.isoformat(),
                                        sha256=batch["sourceSHA256"], payload=feed(quote(volume=actual)).decode()), batch)
        self.enterContext(patch.object(market, "daily_observations", return_value={"s:ABC": (10.25, 2500, "ayush")}))
        self.assertEqual(market.base_volumes(self.snap)["s:ABC"], ["s:ABC-issue", 10.25, 2500, 2450])
        with patch("close_review.current", return_value={"conflicts": {"s:ABC": "日文件与本地成交量不符"}}):
            self.assertFalse(market.base_volumes(self.snap))
        self.snap.items["s:ABC"]["securityId"] = "new"
        self.assertFalse(market.base_volumes(self.snap))

    def test_explicit_asof_must_match_in_eastern_time(self):
        self.assertEqual(market._asof("2026-12-25T02:00:00+00:00"), DAY)
        self.assertEqual(market._asof("12/24/2026"), DAY)
        for asof in ("2026-12-25", "not a date", "2026-12-23", "2026-12-27"):
            with self.subTest(asof=asof), self.assertRaises(ValueError):
                market._validate(self.snap, DAY, feed(quote(), asof=asof))

    def test_no_share_class_substitution_or_aggregation(self):
        self.item("XY.A", "Example Corp Class A Common Stock")
        self.item("XY.B", "Example Corp Class B Common Stock")
        self.item("DEPO", "Acme Inc. - ADS, each representing two ordinary shares")
        self.bars([(key[2:], DAY, 10.25, 2500) for key in self.snap.items])
        self.request.return_value = feed(
            quote("XY/A", "Example Corp Class A Common Stock", cap="21000"),
            quote("XY/B", "Example Corp Class B Common Stock", cap="40000"),
            quote("DEPO", "Acme Inc. American Depositary Shares", cap="$4,500"),
            quote("ABC", "Unrelated Inc. Common Stock"),
        )
        market.refresh(self.snap)
        self.assertEqual(self.caps(), {"s:XY.A": 21000, "s:XY.B": 40000, "s:DEPO": 4500})
        self.assertFalse(market._same_listing("Acme Class A Common Stock", "Acme Class B Common Stock"))

    def test_market_cap_review_is_dated_and_bound_to_the_issuer(self):
        item = self.item("SMDS", "Sample American Depositary Shares", issuerCik=2145470)
        self.bars([("ABC", DAY, 10.25, 2500), ("SMDS", DAY, 10.25, 2500)])
        self.request.return_value = feed(quote(), quote("SMDS", item["name"], cap="12000000000"))
        market.refresh(self.snap)
        batch = market.catalog(self.snap)
        self.assertEqual(set(batch["caps"]), {"s:ABC"})
        self.assertNotIn("s:SMDS", market.screen_data_source(self.snap, DAY)[0])
        self.assertEqual(batch["capReview"]["s:SMDS"][0], item["securityId"])
        self.assertIn("存托股", batch["capReview"]["s:SMDS"][1])
        self.assertIsNone(market.basis_review(dict(item, issuerCik=9191), DAY))
        self.assertIn("存托股", market.basis_review(dict(item, id="s:RENAMED"), DAY))
        self.assertIn("存托股", market.basis_review(dict(item, issuerCik=None), DAY))
        self.assertIn("存托股", market.basis_review(dict(item, last="2026-12-28"), "2026-12-28"))
        self.assertIsNone(market.basis_review(dict(item, last="2026-12-23"), "2026-12-23"))
        with patch.dict(market.REVIEW_BASIS, {"s:SMDS":(2145470, DAY, "2026-12-28", "存托股")}):
            self.assertIsNone(market.basis_review(dict(item, last="2026-12-28"), "2026-12-28"))

    def test_lp_equity_units_require_matching_descriptions_and_same_day_prices(self):
        for symbol, name in (("LP1", "Example Energy, LP Common Units"),
                             ("LP2", "Alpha L.P. - Common Units representing Limited Partner Interests"),
                             ("PU", "Another LP Preferred Common Units"),
                             ("PAC", "Company LP Common Units and Warrants"),
                             ("BASK", "Issuer American Depositary Shares representing one unit"),
                             ("XX", "Holding Company Corporate Units")):
            self.item(symbol, name)
        self.bars([(key[2:], DAY, 10.25, 2500) for key in self.snap.items])
        self.request.return_value = feed(*(quote(t["symbol"], t["name"].replace(",", ""))
                                          for t in self.snap.items.values()))
        market.refresh(self.snap)
        self.assertEqual(set(self.caps()), {"s:ABC", "s:LP1", "s:LP2"})
        self.assertFalse(market._same_listing("Alpha LP Common Units", "Alpha LP Common Shares"))
        self.assertFalse(market._same_listing("Alpha LP Common Units", "Alpha LP Preferred Units"))
        path = market.cache_path(self.snap, DAY)
        old = json.loads(path.read_bytes())
        old.pop("listingRules")
        path.write_text(json.dumps(old), encoding="utf-8")
        self.assertFalse(self.caps())
        self.assertEqual(market.refresh(self.snap), 3)
        self.assertEqual(set(self.caps()), {"s:ABC", "s:LP1", "s:LP2"})
        self.request.assert_called_once()

    def test_nonstocks_identity_conflicts_and_known_funds_are_rejected(self):
        self.item("ETF", "Blue Harbor ETF")
        self.item("W", "Harbor Warrants")
        self.item("U", "Harbor Units", category="unit")
        self.item("P", "Harbor Preferred Shares")
        self.item("ADW", "Harbor Class C-1 ADS (ADW)")
        self.item("IX", "Harbor Common Stock", kind="i", category="index")
        self.item("BAD", "Harbor Common Stock", identityIssue="unresolved")
        self.item("CEF", "Harbor Common Stock")
        registry = self.root / "screening" / "sources" / "funds.csv"
        registry.parent.mkdir(parents=True)
        registry.write_text("symbol,name,evidence\nCEF,Harbor Common Stock,NPORT-P\n", encoding="utf-8")
        self.bars([(key[2:], DAY, 10.25, 2500) for key in self.snap.items])
        self.request.return_value = feed(*(quote(t["symbol"], t["name"]) for t in self.snap.items.values()))
        market.refresh(self.snap)
        self.assertEqual(self.caps(), {"s:ABC": 45679})

    def test_invalid_or_conflicting_quotes_have_no_value(self):
        for other in (
            quote(price="$10.50"), quote(price="10.25"), quote(volume="2800"), quote(volume="0"),
            quote(volume="2500.5"), quote(cap="0"), quote(cap="-10"), quote(cap=""), quote(cap=None),
            quote(cap="1.2B"), quote(cap="NaN"), quote(cap="1e200"), quote(cap="10000000000000000"),
            quote(name="Alpha Inc. Preferred Shares"), quote(name="Another issuer"),
        ):
            with self.subTest(row=other), self.assertRaises(ValueError):
                market._validate(self.snap, DAY, feed(other))
        with self.assertRaises(ValueError):
            market._validate(self.snap, DAY, feed(quote(), quote(cap=50000)))

    def test_reused_symbol_and_changed_identity_revision_are_not_read(self):
        market.refresh(self.snap)
        self.snap.items["s:ABC"]["securityId"] = "other"
        self.assertEqual(self.caps(), {})
        self.snap.items["s:ABC"]["securityId"] = "s:ABC-issue"
        self.snap.issue_stamp = 10
        self.assertEqual(self.caps(), {})
        self.snap.issue_stamp = 0
        self.snap.directory_day = "2026-12-23"
        self.assertEqual(self.caps(), {})

    def test_versioned_incremental_rows_are_revalidated_locally(self):
        self.bars([("ABC", "2026-12-23", 10.25, 2500)])
        self.item("SECOND", "Other Inc. Common Stock")
        self.request.return_value = feed(quote(), quote("SECOND", "Other Inc. Common Stock", cap=200))
        with store.connect(self.snap.dbfile, write=True) as db:
            for symbol in ("ABC", "SECOND"):
                bar = store.DailyBar("s:" + symbol, DAY, 10.25, 10.3, 10.1, 10.25, 2500, "test")
                store.append(db, DAY, [bar], {bar.ticker})
        self.snap.version = 1
        market.refresh(self.snap)
        self.assertEqual(self.caps(), {"s:ABC": 45679})
        self.snap.version = 2
        self.assertEqual(self.caps(), {})
        market.refresh(self.snap)
        self.assertEqual(self.caps(), {"s:ABC": 45679, "s:SECOND": 200})
        self.request.assert_called_once()

    def test_shares_have_the_same_units_in_live_cached_and_exact_checks(self):
        self.item("SECOND", "Other Inc. - Common Stock")
        self.bars([("ABC", DAY, 10.25, 2500), ("SECOND", DAY, 10.25, 2500)])
        good = quote("SECOND", "Other Inc. Common Stock")
        for shares in (2500, "2,500", "2500.00", "2,500.00", "$2,500", "$2500", "2,5", "2500.0001",
                       "2.5e3", True, None, "0", -2500, 2**53):
            with self.subTest(volume=shares):
                raw = feed(None, {}, quote(volume=shares), good)
                valid = shares in (2500, "2,500", "2500.00", "2,500.00")
                result = market._validate(self.snap, DAY, raw)
                self.assertEqual("s:ABC" in result["entries"], valid)
                self.assertIn("s:SECOND", result["entries"])
                for exact in (False, True):
                    closes = market._listed_closes(raw, DAY, self.snap.items, exact=exact)
                    self.assertEqual(closes["s:SECOND"], (10.25, 2500))
                    self.assertEqual("s:ABC" in closes, valid)

    def test_missing_invalid_or_duplicated_local_session(self):
        for rows in ([("ABC", DAY, 10.25, 0)], [("ABC", DAY, 10.25, 2500)] * 2,
                     [("ABC", "2026-12-23", 10.25, 2500)], [("ABC", DAY, 11, 2500)]):
            self.bars(rows)
            with self.assertRaises(ValueError):
                market._validate(self.snap, DAY, feed(quote()))

    def test_network_failure_does_not_remove_verified_prior_cache_or_retry(self):
        market.refresh(self.snap)
        file = market._folder(self.snap) / f"{DAY}.json"
        previous = file.read_bytes()
        self.now.return_value = datetime(2026, 12, 28, 17, 0, tzinfo=market.ET)
        self.snap.asof = self.snap.directory_day = self.snap.items["s:ABC"]["last"] = "2026-12-28"
        self.request.side_effect = TimeoutError("offline")
        with self.assertLogs("market_cap", level="WARNING"):
            self.assertIsNone(market.refresh(self.snap))
        self.assertIsNone(market.refresh(self.snap))
        self.assertEqual(self.request.call_count, 2)
        self.assertEqual(file.read_bytes(), previous)
        self.assertEqual(self.caps(), {})

    def test_damaged_publication_can_be_rebuilt_from_same_day_local_source(self):
        market.refresh(self.snap)
        path = market._folder(self.snap) / f"{DAY}.json"
        path.write_bytes(b"{")
        self.assertEqual(self.caps(), {})
        self.assertEqual(market.refresh(self.snap), 1)
        self.assertEqual(self.caps(), {"s:ABC": 45679})
        self.request.assert_called_once()

    def test_valid_numbers_must_reproduce_original_batch_before_screening(self):
        from screener import apply_market_cap

        self.item("DEF", "Second Inc. Common Stock")
        self.bars([("ABC", DAY, 10.25, 2500), ("DEF", DAY, 10.25, 2500)])
        self.request.return_value = feed(quote(cap="9999999999"),
                                         quote("DEF", "Second Inc. Common Stock", cap="10000000000"))
        self.assertEqual(market.refresh(self.snap), 2)
        path = market.cache_path(self.snap, DAY)
        original = path.read_bytes()
        expected = {"s:ABC": 9_999_999_999, "s:DEF": 10_000_000_000}
        self.assertEqual(self.caps(), expected)
        for field, amount in (("s:ABC", 19_999_999_999), ("s:DEF", 9_999_999_999)):
            with self.subTest(field=field):
                data = json.loads(original)
                data["entries"][field][2] = amount
                market.screen_data.save_json(path, data)
                self.assertEqual(self.caps(), {})
                self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
                self.assertEqual(market.refresh(self.snap), 2)
                self.assertEqual(self.caps(), expected)
                rows = [dict(symbol=s, status="pass", issues=[]) for s in ("ABC", "DEF")]
                apply_market_cap(rows, market.screen_data_source(self.snap, DAY)[0])
                self.assertEqual([r["status"] for r in rows], ["fail", "pass"])
        self.request.assert_called_once()

    def test_source_corruption_or_removal_invalidates_a_warm_cache(self):
        market.refresh(self.snap)
        self.assertEqual(self.caps(), {"s:ABC": 45679})
        revision = market.revision(self.snap)
        source = market._folder(self.snap) / "source.json"
        raw = source.read_bytes()
        rejected = json.dumps(dict(json.loads(raw), verified=False)).encode()
        for broken in (raw.replace(b"45,678.90", b"95,678.90"), rejected, b"{", None):
            with self.subTest(broken=bool(broken)):
                if broken is None:
                    source.unlink()
                else:
                    source.write_bytes(broken)
                self.assertEqual(self.caps(), {})
                self.assertNotEqual(market.revision(self.snap), revision)
                source.write_bytes(raw)
                self.assertEqual(self.caps(), {"s:ABC": 45679})
        self.request.assert_called_once()

    def test_verified_cache_replays_only_once_per_pair_of_contents(self):
        market.refresh(self.snap)
        path = market.cache_path(self.snap, DAY)
        with patch.object(market, "daily_observations", wraps=market.daily_observations) as inspect:
            for _ in range(3):
                self.assertEqual(self.caps(), {"s:ABC": 45679})
            self.assertEqual(inspect.call_count, 1)
            path.write_bytes(path.read_bytes().replace(b"45679", b"45678"))
            self.assertFalse(self.caps())
            self.assertEqual(inspect.call_count, 2)

    def test_legacy_publication_implicitly_has_only_volume_revision_zero(self):
        self.assertEqual(market.refresh(self.snap), 1)
        path = market.cache_path(self.snap, DAY)
        data = json.loads(path.read_bytes())
        self.assertEqual(data.pop("volumeRevision"), 0)
        market.screen_data.save_json(path, data)
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {"s:ABC": 45679})
        self.snap.volume_revision = 1
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
        self.snap.volume_revision = 0
        data["entries"]["s:ABC"][2] += 1
        market.screen_data.save_json(path, data)
        self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
        self.request.assert_called_once()

    def test_regular_session_does_not_fetch_a_live_quote_for_prior_close(self):
        for hour, minute in ((9, 30), (15, 45), (16, 20)):
            self.now.return_value = datetime(2026, 12, 28, hour, minute, tzinfo=market.ET)
            self.assertIsNone(market.refresh(self.snap))
        self.request.assert_not_called()
        self.now.return_value = NOW
        self.assertEqual(market.refresh(self.snap), 1)
        self.now.return_value = datetime(2026, 12, 28, 15, 40, tzinfo=market.ET)
        self.assertEqual(self.caps(), {"s:ABC": 45679})
        self.request.assert_called_once()

    def test_request_crossing_the_open_does_not_cache_the_intraday_batch(self):
        self.now.return_value = datetime(2026, 12, 28, 9, 29, 55, tzinfo=market.ET)

        def crossing_open():
            self.now.return_value += timedelta(seconds=6)
            return feed(quote())

        self.request.side_effect = crossing_open
        with self.assertLogs("market_cap", level="WARNING"):
            self.assertIsNone(market.refresh(self.snap))
        self.assertFalse((market._folder(self.snap) / "source.json").exists())
        self.assertEqual(self.caps(), {})

    def test_unmatched_undated_payload_is_not_published_and_only_retries_after_30_minutes(self):
        self.request.side_effect = [feed(quote(price="$11"), asof=None), feed(quote(), asof=None)]
        with patch.object(market, "MIN_UNDATED_MATCHES", 1):
            with self.assertLogs("market_cap", level="WARNING"):
                self.assertIsNone(market.refresh(self.snap))
            self.assertFalse((market._folder(self.snap) / "source.json").exists())
            self.now.return_value += timedelta(minutes=29, seconds=59)
            self.assertIsNone(market.refresh(self.snap))
            self.request.assert_called_once()
            self.now.return_value += timedelta(seconds=1)
            self.assertEqual(market.refresh(self.snap), 1)
            self.snap.version += 1
            self.now.return_value += timedelta(hours=2)
            self.assertEqual(market.refresh(self.snap), 1)
            self.assertEqual(self.request.call_count, 2)
            self.assertEqual(self.caps(), {"s:ABC": 45679})

    def test_failed_requests_are_bounded_per_session(self):
        self.request.side_effect = TimeoutError("offline")
        with self.assertLogs("market_cap", level="WARNING"):
            for _ in range(7):
                self.assertIsNone(market.refresh(self.snap))
                self.now.return_value += timedelta(minutes=40)
        self.assertEqual(self.request.call_count, 3)
        self.assertEqual(self.caps(), {})

    def test_incomplete_volume_batch_can_only_be_promoted_by_a_new_full_check(self):
        self.item("DEF", "Delta Inc. - Common Stock")
        raw = feed(quote(), quote("DEF", "Delta Inc. Common Stock", volume=3100), asof=None)
        self.bars([("ABC", DAY, 10.25, 2500), ("DEF", DAY, 10.25, 2500)])
        self.request.return_value = raw
        folder = market._folder(self.snap)
        with patch.object(market, "MIN_UNDATED_MATCHES", 1):
            with self.assertLogs("market_cap", level="WARNING"):
                self.assertIsNone(market.refresh(self.snap))
            self.assertIsNone(market._stored_batch(folder, DAY))
            self.assertFalse((folder / "source.json").exists())
            self.assertEqual(self.caps(), {})
            path = folder / "pending-volume.json"
            batch = json.loads(path.read_bytes())
            self.assertFalse(batch["verified"])
            self.assertEqual(batch["payload"].encode(), raw)
            with patch.object(store, "volume_cutoff", return_value=1):
                self.snap.volume_revision = 1
                self.assertIsNone(market.refresh(self.snap))
                self.assertEqual(self.caps(), {})
                self.bars([("ABC", DAY, 10.25, 2500), ("DEF", DAY, 10.25, 3100)])
                for fault in (dict(sha256="0"*64), dict(day="2026-12-23"),
                              dict(captured=NOW.replace(tzinfo=None).isoformat()),
                              dict(captured=(NOW+timedelta(hours=2)).isoformat()),
                              dict(identityRevision="other"), dict(volumeRevision=1)):
                    path.write_text(json.dumps(dict(batch, **fault)))
                    self.assertIsNone(market.refresh(self.snap))
                    self.assertEqual(self.caps(), {})
                path.write_text(json.dumps(batch))
                self.assertEqual(market.refresh(self.snap), 2)
                self.assertEqual(market._stored_batch(folder, DAY), raw)
                self.assertEqual(self.caps(), {"s:ABC": 45679, "s:DEF": 45679})
                result = json.loads(market.cache_path(self.snap, DAY).read_bytes())
                self.assertEqual(result["captured"], batch["captured"])
                self.assertEqual(result["volumeRevision"], 1)
                self.assertEqual(result["counts"]["matched"], result["checked"])
                self.snap.volume_revision = 2
                self.assertEqual(market.screen_data_source(self.snap, DAY)[0], {})
        self.request.assert_called_once()

    def test_bad_price_and_wrong_day_do_not_become_volume_candidates(self):
        folder = market._folder(self.snap)
        with patch.object(market, "MIN_UNDATED_MATCHES", 1), self.assertLogs("market_cap", level="WARNING"):
            for payload in (feed(quote(), asof="2026-12-23"), feed(quote(price="$40"), asof=None)):
                self.request.return_value = payload
                self.assertIsNone(market.refresh(self.snap))
                self.now.return_value += timedelta(hours=1)
        self.request.assert_has_calls([unittest.mock.call(), unittest.mock.call()])
        self.assertFalse((folder / "pending-volume.json").exists())

    def test_repeated_updates_cannot_spend_every_attempt_before_the_late_window(self):
        # XNYS closes at 13:00 ET on this date.
        self.request.side_effect = [TimeoutError(), TimeoutError(), feed(quote(), asof=None)]
        with patch.object(market, "MIN_UNDATED_MATCHES", 1), self.assertLogs("market_cap", level="WARNING"):
            for clock, count in [("13:30", 1), ("14:01", 1), ("14:59", 1),
                                 ("15:00", 2), ("16:50", 2), ("17:59", 2), ("18:00", 3), ("19:00", 3)]:
                self.now.return_value = datetime.fromisoformat(DAY + "T" + clock).replace(tzinfo=market.ET)
                result = market.refresh(self.snap)
                self.assertEqual(self.request.call_count, count, clock)
                self.assertEqual(result, 1 if count == 3 else None, clock)

    def test_legacy_early_exhaustion_allows_one_late_check_and_preserves_preopen(self):
        folder = market._folder(self.snap)
        folder.mkdir(parents=True)
        retry = datetime.fromisoformat(DAY+"T15:40").replace(tzinfo=market.ET)
        path = folder / "attempt.json"
        path.write_text(json.dumps(dict(day=DAY, count=3, final=False, retryAfter=retry.timestamp())))
        self.request.side_effect = [TimeoutError(), feed(quote())]
        self.now.return_value = retry + timedelta(hours=2)
        self.assertIsNone(market.refresh(self.snap))
        self.request.assert_not_called()
        self.now.return_value += timedelta(minutes=20)
        with self.assertLogs("market_cap", level="WARNING"):
            self.assertIsNone(market.refresh(self.snap))
        self.assertEqual(json.loads(path.read_bytes())["count"], 4)
        self.now.return_value += timedelta(hours=5)
        self.assertIsNone(market.refresh(self.snap))
        self.request.assert_called_once()
        with patch.object(market.close_review, "current", return_value={"step": 4}):
            self.now.return_value = datetime(2026, 12, 28, 8, 30, tzinfo=market.ET)
            self.assertEqual(market.refresh(self.snap), 1)
            self.assertEqual(market.refresh(self.snap), 1)
        self.assertEqual(self.request.call_count, 2)
        self.assertTrue(json.loads(path.read_bytes())["final"])

    def test_late_window_respects_normal_close_and_daylight_saving(self):
        for day, utc in [("2026-06-15", "2026-06-16T01:00:00+00:00"),
                         ("2026-12-28", "2026-12-29T02:00:00+00:00")]:
            late = datetime.fromisoformat(utc).timestamp()
            self.assertFalse(market._retry_allowed(day, late - 1, {}, 2, 0, False))
            self.assertTrue(market._retry_allowed(day, late, {}, 2, 0, False))
            self.assertFalse(market._retry_allowed(day, late, {}, 2, late + 1, False))
            self.assertFalse(market._retry_allowed(day, late, {}, 3, 0, False))
            self.assertFalse(market._retry_allowed(day, late, {"final": True}, 1, 0, True))

    def pending_transport(self, **record):
        folder = market._folder(self.snap)
        folder.mkdir(parents=True, exist_ok=True)
        attempt = dict(day=DAY, count=3, final=False, retryAfter=NOW.timestamp(), relay=False, unavailable=True)
        attempt.update(record)
        path = folder / "attempt.json"
        path.write_text(json.dumps(attempt))
        return path

    def test_one_late_cloud_download_uses_the_same_checks_and_preserves_the_original_bytes(self):
        path = self.pending_transport()
        raw = feed(quote(), asof=None)
        relay = Mock(return_value=raw)
        self.now.return_value -= timedelta(seconds=1)
        self.assertIsNone(market.refresh(self.snap, secondary=relay))
        relay.assert_not_called()
        self.now.return_value = NOW
        with patch.object(market, "MIN_UNDATED_MATCHES", 1):
            self.assertEqual(market.refresh(self.snap, secondary=relay), 1)
            self.snap.version += 1
            self.assertEqual(market.refresh(self.snap, secondary=relay), 1)
            self.assertEqual(market._stored_batch(path.parent, DAY), raw)
        self.request.assert_not_called()
        relay.assert_called_once_with()
        self.assertEqual(json.loads(path.read_bytes())["count"], 3)
        self.assertTrue(json.loads(path.read_bytes())["relay"])

    def test_one_final_transport_after_confirmed_volume_change_has_no_fallback_loop(self):
        path = self.pending_transport(count=4, relay=True, unavailable=False)
        relay = Mock(return_value=feed(quote(price="$22.50"), asof=None))
        review = dict(step=4, market="ready", volumeConfirmed=52)
        with patch.object(market.close_review, "current", return_value=review):
            with self.assertLogs("market_cap", level="WARNING"):
                self.assertIsNone(market.refresh(self.snap, secondary=relay))
            self.now.return_value += timedelta(hours=2)
            self.assertIsNone(market.refresh(self.snap, secondary=relay))
        relay.assert_called_once_with()
        self.request.assert_not_called()
        self.assertEqual(self.caps(), {})
        record = json.loads(path.read_bytes())
        self.assertTrue(record["final"])
        self.assertTrue(record["relay"])
        self.assertEqual(record["count"], 5)

    def test_relay_does_not_bypass_an_invalid_direct_response_or_use_final_time(self):
        relay = Mock(return_value=feed(quote()))
        for state in (dict(unavailable=False), dict(final=True), dict(relay=True)):
            self.pending_transport(**state)
            self.assertIsNone(market.refresh(self.snap, secondary=relay))
        self.pending_transport(count=2)
        self.assertEqual(market.refresh(self.snap, secondary=relay), 1)
        self.request.assert_called_once()
        relay.assert_not_called()

    def test_only_a_provider_outage_enables_the_cloud_retry(self):
        relay = Mock(return_value=feed(quote(), asof=None))
        self.request.side_effect = [ValueError("HTTP 403"), market.FeedUnavailable("HTTP 503")]
        with self.assertLogs("market_cap", level="WARNING"):
            for allowed in [False, True]:
                path = self.pending_transport(count=2, retryAfter=self.now.return_value.timestamp())
                self.assertIsNone(market.refresh(self.snap, secondary=relay))
                self.assertEqual(json.loads(path.read_bytes()).get("unavailable", False), allowed)
                self.now.return_value += timedelta(minutes=30)
                self.assertIsNone(market.refresh(self.snap, secondary=relay))
                self.assertEqual(relay.call_count, int(allowed))
        self.assertFalse((path.parent/"source.json").exists())

    def test_legacy_transport_rejects_stale_market_and_keeps_final_opportunity(self):
        path = self.pending_transport()
        path.write_text(json.dumps(dict(day=DAY, count=4, final=False, retryAfter=NOW.timestamp())))
        relay = Mock(return_value=feed(quote(), asof="2026-12-23"))
        with self.assertLogs("market_cap", level="WARNING"):
            self.assertIsNone(market.refresh(self.snap, secondary=relay))
        self.assertFalse((path.parent / "source.json").exists())
        self.now.return_value += timedelta(hours=2)
        self.assertIsNone(market.refresh(self.snap, secondary=relay))
        with patch.object(market.close_review, "current", return_value={"step": 4}):
            self.assertEqual(market.refresh(self.snap, secondary=relay), 1)
        relay.assert_called_once()
        self.request.assert_called_once()

    def test_legacy_batch_without_successful_price_checks_does_not_prevent_recovery(self):
        folder = market._folder(self.snap)
        folder.mkdir(parents=True)
        rejected = feed(quote(volume=10), asof=None)
        (folder / "source.json").write_text(json.dumps(dict(day=DAY, captured=NOW.isoformat(),
            sha256=hashlib.sha256(rejected).hexdigest(), payload=rejected.decode("utf-8"))))
        self.assertEqual(market.refresh(self.snap), 1)
        self.request.assert_called_once()
        self.assertTrue(json.loads((folder / "source.json").read_bytes())["verified"])


if __name__ == "__main__":
    unittest.main()
