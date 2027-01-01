"""The second MarketParquet batch may append rows, never replace earlier evidence."""
from datetime import date
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb

import close_review
from daily_sources import Feeds, Unavailable, market_file
import security_master as ids
from test_updates import NEXT


def row(code, *, day=NEXT, kind="Stock", close=11., volume=12345.):
    return date.fromisoformat(day), code, kind, 10., 13., 9., close, volume


class MarketExpansion(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.cache = self.root / "incoming"
        self.cache.mkdir()
        self.feed = Feeds(Event(), self.cache)
        self.addCleanup(self.feed.close)
        self.feed.get = Mock()
        self.old = [row("AAPL"), row("OUT")]
        self.keys = {"s:AAPL", "s:ABR$D", "s:BETA", "i:BETA"}
        self.db = self.enterContext(duckdb.connect(config={"threads": 1}))
        self.db.execute("""CREATE TABLE quotes AS SELECT * FROM (VALUES
             (DATE '2000-01-03', 'X', 'Stock', 1::DOUBLE, 1::DOUBLE, 1::DOUBLE, 1::DOUBLE, 1::DOUBLE))
             AS q(date,symbol,asset_type,open,high,low,close,volume) LIMIT 0""")
        self.base = self.cache / (NEXT + ".parquet")
        self.original = self.pack(self.old)
        self.base.write_bytes(self.original)

    def pack(self, rows, select="*"):
        path = self.root / "reply.parquet"
        self.db.execute("DELETE FROM quotes")
        self.db.executemany("INSERT INTO quotes VALUES(?,?,?,?,?,?,?,?)", rows)
        self.db.execute(f"COPY (SELECT {select} FROM quotes) TO ? (FORMAT PARQUET)", [str(path)])
        return path.read_bytes()

    def fetch(self, data):
        self.feed.get.return_value = data, {}
        return self.feed.market_expansion(NEXT, self.keys)

    def test_alias_collision_keeps_cached_neighbors_and_never_retries_the_mapping(self):
        keys = {"s:ABR.D", "s:ABR$D", "s:AAPL"}
        raw = self.pack([*self.old, row("ABR.D")])
        self.base.write_bytes(raw)
        self.feed.get.return_value = b"", {}
        owner = SimpleNamespace(data_root=self.root, identity_day=NEXT, identities=dict.fromkeys(keys))
        for download in (True, False):
            for wanted in (keys, {"s:ABR$D", "s:AAPL"}, {"s:ABR.D"}, {"s:ABR$D"}):
                with self.subTest(download=download, wanted=wanted):
                    bars = close_review.references(owner, self.feed, NEXT, wanted, download=download)
                    self.assertEqual({b.ticker for b in bars}, wanted & {"s:AAPL"})
                    self.feed.get.assert_not_called()
                    self.assertEqual(self.base.read_bytes(), raw)
        del owner.identities["s:ABR.D"]
        bars = close_review.references(owner, self.feed, NEXT, {"s:ABR$D"}, download=True)
        self.assertEqual([b.ticker for b in bars], ["s:ABR$D"])
        self.feed.get.assert_not_called()

    def test_primary_feed_separates_aliases_before_cache_or_network(self):
        aliases = {"s:ABR.D", "s:ABR$D"}
        keys = aliases | {"s:AAPL"}
        raw = self.pack([*self.old, row("ABR.D")])
        self.feed.get.return_value = raw, {}
        self.assertEqual([b.ticker for b in self.feed.stocks(NEXT, keys)], ["s:AAPL"])
        self.feed.get.assert_not_called()
        self.assertEqual(self.base.read_bytes(), self.original)
        self.base.unlink()
        self.assertEqual(self.feed.stocks(NEXT, aliases), [])
        self.feed.get.assert_not_called()
        self.assertEqual([b.ticker for b in self.feed.stocks(NEXT, keys)], ["s:AAPL"])
        self.feed.get.assert_called_once()
        self.assertEqual(self.base.read_bytes(), raw)

    def test_historical_alias_needs_its_own_dated_directory(self):
        wanted = {"s:AAPL", "s:ABR$D"}
        owner = SimpleNamespace(data_root=self.root, path=self.root / "daily.sqlite3", full_directory=True,
                                identity_day="2026-12-29", identities=dict.fromkeys(wanted))
        raw = self.pack([*self.old, row("ABR.D")])
        self.base.write_bytes(raw)

        def read():
            bars = close_review.references(owner, self.feed, NEXT, wanted, download=True)
            self.assertEqual(self.base.read_bytes(), raw)
            self.feed.get.assert_not_called()
            return {b.ticker for b in bars}

        self.assertEqual(read(), {"s:AAPL"})  # No dated directory for dotted aliases.
        with patch.object(ids, "directory", side_effect=AssertionError("unnecessary full-directory read")):
            bars = close_review.references(owner, self.feed, NEXT, {"s:AAPL"}, download=False)
            self.assertEqual([b.ticker for b in bars], ["s:AAPL"])
        stock = dict(name="Sample Inc.", category="equity_candidate", exchange_code="N")
        ids.observe(owner.path, NEXT, dict.fromkeys(wanted | {"s:ABR.D"}, stock))
        self.assertEqual(read(), {"s:AAPL"})
        owner.path = self.root / "other" / "daily.sqlite3"
        ids.observe(owner.path, NEXT, dict.fromkeys(wanted, stock))
        owner.identities["s:ABR.D"] = None
        self.assertEqual(read(), wanted)

    def test_invalid_daily_cache_is_replaced_only_after_valid_download(self):
        self.base.write_bytes(b"invalid")
        self.feed.get.side_effect = [(b"", {}), (self.original, {})]
        self.assertEqual(self.feed.stocks(NEXT, self.keys), [])
        self.assertEqual(self.base.read_bytes(), b"invalid")
        self.assertEqual([b.ticker for b in self.feed.stocks(NEXT, self.keys)], ["s:AAPL"])
        self.assertEqual(self.base.read_bytes(), self.original)
        self.assertEqual(self.feed.get.call_count, 2)

    def test_a_late_download_preserves_the_batch_restored_in_the_meantime(self):
        later = self.pack([row("AAPL", close=12.)])

        def restore(provider, url, **_kwargs):
            self.assertEqual(provider, "MarketParquet")
            self.assertTrue(url.endswith("/" + NEXT + ".parquet"))
            self.base.write_bytes(self.original)
            return later, {}

        self.feed.get.side_effect = restore
        for damaged in (False, True):
            self.base.unlink()
            if damaged:
                self.base.write_bytes(b"invalid")
            rows = self.feed.stocks(NEXT, self.keys)
            self.assertEqual([(r.ticker, r.close) for r in rows], [("s:AAPL", 11.)])
            self.assertEqual(self.base.read_bytes(), self.original)
            self.assertFalse(list(self.cache.glob("*.part")))

    def test_append_only_full_universe_preferred_mapping_and_verified_reuse(self):
        raw = self.pack([row("BETA"), *reversed(self.old), row("ABR.D"), row("NOTINBOOK")])
        old, new, additions = self.fetch(raw)
        self.feed.get.assert_called_once_with(
            "MarketParquet", f"https://marketparquet.com/api/data/download/stock_daily/{NEXT}.parquet",
            limit=8_388_608, delay=1.15)
        self.assertEqual((old, new), (hashlib.sha256(self.original).hexdigest(), hashlib.sha256(raw).hexdigest()))
        self.assertIsInstance(additions, tuple)
        self.assertEqual([r.ticker for r in additions], ["s:ABR$D", "s:BETA"])
        saved = self.cache / "expansions" / f"{NEXT}.{new}.parquet"
        self.assertEqual(saved.read_bytes(), raw)
        self.assertEqual(set(additions), set(market_file(saved, NEXT, self.keys - {"s:AAPL"})))
        with patch.object(Path, "replace", side_effect=AssertionError("rewrote existing archive")):
            self.assertEqual(self.fetch(raw), (old, new, additions))
        saved.write_bytes(b"corrupt")
        with self.assertRaises((ValueError, Unavailable)):
            self.fetch(raw)
        self.assertEqual(self.base.read_bytes(), self.original)
        self.assertFalse(list(self.cache.rglob("*.part")))

    def test_identical_table_or_no_eligible_addition_is_not_a_trade(self):
        for payload in (self.original, self.pack(list(reversed(self.old))),
                        self.pack(self.old + [row("UNLISTED"), row("BETA", volume=0)])):
            old, new, bars = self.fetch(payload)
            self.assertEqual((old, new, bars), (hashlib.sha256(self.original).hexdigest(),
                                                 hashlib.sha256(payload).hexdigest(), ()))
        self.assertEqual(list(self.cache.rglob("*.parquet")), [self.base])

    def test_reject_deletion_changed_unmapped_row_or_structural_ambiguity(self):
        extra = row("BETA")
        for raw in (b"", b"bad file", b"PAR1brokenPAR1", b"PAR1" + bytes(8_388_608) + b"PAR1",
                    self.pack([self.old[0], extra]),
                    self.pack([self.old[0], row("OUT", close=11.0000000001), extra]),
                    self.pack([self.old[0], row("OUT", volume=12344), extra]),
                    self.pack(self.old + [extra, extra]),
                    self.pack(self.old + [extra, row("OTHER", day="2026-12-29")]),
                    self.pack(self.old + [extra, row("OTHER", kind="ETF")]),
                    self.pack(self.old + [extra, row("OTHER", volume=0), row("OTHER", volume=1)]),
                    self.pack(self.old + [extra], "* EXCLUDE (high)"),
                    self.pack(self.old + [extra], "* REPLACE (date::TIMESTAMP AS date)"),
                    self.pack(self.old + [extra], "* REPLACE (volume::VARCHAR AS volume)")):
            with self.subTest(size=len(raw)), self.assertRaises((ValueError, Unavailable)):
                self.fetch(raw)
            self.assertEqual(self.base.read_bytes(), self.original)
            self.assertFalse(list(self.cache.rglob("*.part")))
        self.assertEqual(list(self.cache.rglob("*.parquet")), [self.base])

    def test_invalid_new_quote_does_not_mask_a_valid_neighbor(self):
        for bad in (row("BETA", close=None), row("BETA", close=14), row("BETA", volume=1.5),
                    row("BETA", volume=float("nan")), row("BETA", volume=2**53)):
            with self.subTest(row=bad):
                _, _, bars = self.fetch(self.pack(self.old + [bad, row("ABR.D")]))
                self.assertEqual([r.ticker for r in bars], ["s:ABR$D"])

    def test_decimal_and_double_must_describe_the_same_prices_without_rounding(self):
        old = [row("AAPL", close=11.1), row("OUT", close=9.3)]
        decimal = "* REPLACE (CAST(close AS DECIMAL(19,6)) AS close)"
        for initial, retry in (("*", decimal), (decimal, "*")):
            with self.subTest(initial=initial):
                self.base.write_bytes(self.pack(old, initial))
                _, _, bars = self.fetch(self.pack(old + [row("BETA")], retry))
                self.assertEqual([r.ticker for r in bars], ["s:BETA"])
                with self.assertRaises(ValueError):
                    self.fetch(self.pack([row("AAPL", close=11.100001), old[1], row("BETA")], retry))

    def test_ambiguous_codes_or_missing_original_cannot_start_a_request(self):
        with self.assertRaises(ValueError):
            self.feed.market_expansion("2026-12-27", self.keys)
        self.keys.add("s:ABR.D")
        with self.assertRaises(ValueError):
            self.fetch(self.original)
        self.keys.remove("s:ABR.D")
        self.base.unlink()
        with self.assertRaises((ValueError, Unavailable)):
            self.fetch(self.original)
        self.base.write_bytes(self.pack([row("OUT", close=17)]))
        with self.assertRaises((ValueError, Unavailable)):
            self.fetch(self.original)
        self.feed.get.assert_not_called()

    def test_rotation_during_request_and_failed_atomic_write_leave_no_partial_evidence(self):
        raw = self.pack(self.old + [row("BETA")])

        def rotated(*args, **kwargs):
            self.base.write_bytes(b"changed")
            return raw, {}

        self.feed.get.side_effect = rotated
        with self.assertRaises((ValueError, Unavailable)):
            self.fetch(raw)
        self.assertEqual(self.base.read_bytes(), b"changed")
        self.feed.get.side_effect = None
        self.base.write_bytes(self.original)
        with patch.object(Path, "replace", side_effect=OSError("write failed")), self.assertRaises(OSError):
            self.fetch(raw)
        self.assertEqual(self.base.read_bytes(), self.original)
        self.assertEqual(list(self.cache.rglob("*.parquet")), [self.base])
        self.assertFalse(list(self.cache.rglob("*.part")))
