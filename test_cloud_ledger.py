"""The incremental publisher must produce the full reader's exact bytes."""
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import duckdb

import cloud_blocks as blocks
import cloud_once as once
from cloud_ledger import LedgerCache
from corporate_actions import Actions
import daily_store as store
from price_basis import QuoteBasis, version


class IncrementalLedgerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / "cache.gz"
        stocks = ["s:" + chr(65 + i) for i in range(16)]
        original = {k: dict(first="2026-03-30", last="2026-03-31", count=2) for k in stocks + ["i:SPX"]}
        items = {k: dict(v, id=k, securityId="issue-" + k) for k, v in original.items()}
        files = {"s": (root / "stocks.parquet", "zero_volume"), "i": (root / "index.parquet", "review_close")}
        self.snap = SimpleNamespace(original=original, items=items, files=files, version=0, issues={},
                                    issue_stamp=12, dbfile=root / "daily.sqlite3", baseline={"s": "2026-03-31"})
        with duckdb.connect() as db:
            for kind, (path, flag) in files.items():
                symbols = [key[2:] for key in original if key[0] == kind]
                db.execute(f"""COPY (SELECT unnest(?) symbol, date_et, 10.0::DOUBLE AS open,
                             11 AS high, 9 AS low, 10.0::DOUBLE AS close, 125 AS volume,
                             'source' AS source, false AS {flag} FROM
                             (VALUES (DATE '2026-03-30'), (DATE '2026-03-31')) d(date_et))
                             TO ? (FORMAT PARQUET)""", [symbols, str(path)])
        self.pricing = QuoteBasis(root)
        self.pricing.generation = version(root)
        self.book = self.pricing.book = Actions(root)
        self.book.through = "2026-07-31"
        self.marks = blocks.history_keys(self.snap)
        self.first = self.build(self.cache())

    def cache(self, builder="version"):
        return LedgerCache(self.path, builder, self.snap, self.book)

    def test_review_points_follow_issue_only_and_leave_the_action_cache_clean(self):
        points = [["2026-03-30", 2, 990, 978, None, 1774933200]]
        signals = {"issue-s:A": points, "old-id": [["2026-03-30", 3, 911, 911, 911, 1774933200]]}
        cache = self.cache()
        marked = {slot: blob for slot, blob, _ in blocks.market_blocks(
            self.snap, self.pricing, self.marks, marks=self.marks, cache=cache, signals=signals)}
        cache.save()
        for key in ("s:A", "s:B"):
            block = marked["d"+str(blocks.bucket(key, blocks.RECENT_PARTS))]
            entry = json.loads(gzip.decompress(blocks.extract(block, "a:"+key)))
            self.assertEqual(entry.get("reviewSignals"), points if key=="s:A" else None)
        self.assertEqual(self.first, self.build(self.cache()))

    def build(self, cache=None, *, marks=None, check=None):
        result = {slot: (blob, stamp) for slot, blob, stamp in blocks.market_blocks(
            self.snap, self.pricing, self.marks, marks=marks or self.marks, cache=cache, check=check)}
        if cache and not check:
            cache.save()
        return result

    def add(self, key="s:A", day="2026-04-01", close=11, volume=120):
        with store.connect(self.snap.dbfile, write=True) as db:
            cursor = db.execute("""INSERT INTO bars(ticker,day,open,high,low,close,volume,source)
                                VALUES(?,?,?,?,?,?,?,?)""", (key, day, close, close, close, close, volume, "new"))
            self.snap.version = cursor.lastrowid
            db.commit()
        self.snap.items[key]["last"] = max(day, self.snap.items[key]["last"])
        self.snap.items[key]["count"] += 1

    def compare(self, expected, **options):
        reference = self.build(**options)
        with patch.object(self.pricing, "ledger", wraps=self.pricing.ledger) as replay:
            self.assertEqual(self.build(self.cache(), **options), reference)
            self.assertEqual({call.args[1] for call in replay.call_args_list}, expected)

    def published(self):
        self.add()
        self.add(day="2026-07-01", close=11.25)
        self.add("s:B")
        cache = self.cache()
        blobs = {k: b for k, b, _ in blocks.market_blocks(
            self.snap, self.pricing, marks=self.marks, cache=cache)}
        cache.save({k: blocks.digest(b) for k, b in blobs.items()})
        return blobs

    def remote(self, blobs):
        active = {k: blocks.digest(b) for k, b in blobs.items()}
        inventory = [dict(slot=k, digest=v, stamp=self.marks[int(k[1:])] if k.startswith("h") else "")
                     for k, v in active.items()]
        return dict(info=None, active=active, inventory=inventory)

    def test_new_changed_and_withdrawn_signals_match_full_build_byte_for_byte(self):
        blobs = self.published()
        points = [["2026-03-30", 2, 990, 978, None, 1774933200]]
        other = [["2026-03-31", 1, 920, 965, None, 1775019600]]
        for signals, changed in (({"issue-s:A": points}, "A"),
                                 ({"issue-s:A": other, "issue-s:B": points}, "AB"),
                                 ({"issue-s:B": points}, "A"),
                                 ({"issue-s:B": points, "old-issue": other}, ""),
                                 (None, "B")):
            with self.subTest(signals=signals):
                state, cache = self.remote(blobs), self.cache()
                with patch.object(blocks, "_base_rows", side_effect=AssertionError("unexpected scan")), \
                        patch.object(blocks, "pack", wraps=blocks.pack) as pack:
                    jobs = blocks.signal_changes(self.snap, self.pricing, self.marks, cache, signals, state)
                    self.assertEqual(pack.call_count, len(changed))
                self.assertEqual({k for k, _, _ in jobs},
                                 {f"d{blocks.bucket('s:' + s, blocks.RECENT_PARTS)}" for s in changed})
                sender = Mock()
                sender.block.side_effect = lambda slot, body, mark: blocks.digest(body)
                once.upload(sender, state, dict(asof="2026-07-01", count=len(self.snap.items)), jobs,
                            committed=cache.save)
                blobs.update((k, b) for k, b, _ in jobs)
                self.assertEqual(sender.publish.call_args.args[2], self.remote(blobs)["active"])
                self.assertEqual(blobs, {k: b for k, b, _ in blocks.market_blocks(
                    self.snap, self.pricing, marks=self.marks, signals=signals)})
                self.assertNotIn("reviewSignals", self.cache().before["s:A"][-1])

    def test_signal_reuse_requires_complete_verified_private_index_and_active_inventory(self):
        legacy = self.cache()
        state = self.remote(self.published())
        modified = self.cache()
        modified.index["signals"][0] = "0" * 64
        missing = next(k for k in state["active"] if k.startswith("q"))
        staged = dict(state, inventory=[v for v in state["inventory"] if v["slot"] != missing])
        moved = dict(state, active=dict(state["active"], d2="0" * 64),
                     inventory=state["inventory"] + [dict(slot="d2", digest="0" * 64)])
        for cache, remote in ((legacy, state), (self.cache("other-builder"), state), (modified, state),
                              (self.cache(), staged), (self.cache(), moved)):
            with patch.object(blocks, "_publication_rows", side_effect=AssertionError("unexpected probe")):
                self.assertIsNone(blocks.signal_changes(self.snap, self.pricing, self.marks, cache, None, remote))
        # Independently staged content does not invalidate the active release.
        state["inventory"].append(dict(slot="d2", digest="0" * 64))
        self.assertEqual(blocks.signal_changes(self.snap, self.pricing, self.marks, self.cache(), None, state), [])

    def test_same_sequence_correction_or_changed_issue_cannot_reuse_a_signal_partition(self):
        state = self.remote(self.published())
        original = self.path.read_bytes()

        def rejected(cache):
            self.assertIsNone(blocks.signal_changes(self.snap, self.pricing, self.marks, cache, None, state))
            self.assertFalse(cache.after)
            self.assertEqual(self.path.read_bytes(), original)

        cache = self.cache()
        cache.before["s:A"][-1]["pair"][1] = 100
        rejected(cache)
        with patch.dict(self.snap.items["s:A"], securityId="other-issue"):
            rejected(self.cache())
        with patch.dict(self.book.cash["A"], {"2026-03-31": .5}):
            rejected(self.cache())
        with store.connect(self.snap.dbfile, write=True) as db:
            db.execute("UPDATE bars SET volume=400 WHERE ticker='s:A' AND day='2026-04-01'")
            db.commit()
        rejected(self.cache())

    def test_history_stamps_cover_corrected_dates_inside_unchanged_boundaries(self):
        self.snap.repaired = [("s:A", "2026-03-30")]
        first = blocks.history_keys(self.snap)
        self.snap.repaired = [("s:A", "2026-03-31")]
        second = blocks.history_keys(self.snap)
        self.assertEqual([i for i, (a, b) in enumerate(zip(first, second)) if a != b],
                         [blocks.bucket("s:A", blocks.HISTORY_PARTS)])

    def test_warm_and_regular_append_need_no_base_scan_and_rebuild_latest_pair(self):
        with patch.object(blocks, "_base_rows", side_effect=AssertionError("unexpected scan")):
            self.assertEqual(self.build(self.cache()), self.first)
        self.add()
        self.add(day="2026-07-01", close=11.25)
        self.compare(set())
        self.assertEqual(self.cache().before["s:A"][-1]["pair"], ["2026-07-01", 11.25, 11.0, 11.0, ""])
        self.compare(set())

    def test_forced_full_rebuild_reads_incremental_rows_only_once(self):
        self.add()
        with patch.object(blocks, "_recent_rows", wraps=blocks._recent_rows) as recent:
            list(blocks.market_blocks(self.snap, self.pricing, marks=self.marks, cache=self.cache()))
            self.assertEqual(recent.call_count, 1)

    def test_publication_pins_one_book_and_rechecks_each_boundary(self):
        for cache in (None, self.cache()):
            with self.subTest(warm=bool(cache)), patch("price_basis.version", wraps=version) as check:
                self.assertEqual(self.build(cache), self.first)
                self.assertEqual(check.call_count, 2)
        with patch("price_basis.version", return_value="changed"):
            with self.assertRaisesRegex(ValueError, "公司行动清单"):
                self.build(self.cache())
        with patch("price_basis.version", side_effect=[self.pricing.generation, "changed"]):
            with self.assertRaisesRegex(ValueError, "公司行动清单"):
                self.build()
        # Normal interactive reads must still check the files for every request.
        with patch("price_basis.version", wraps=version) as check:
            for key, rows, _ in blocks.histories(self.snap, wanted={"s:A", "s:B"}):
                self.pricing.ledger(self.snap, key, rows=rows)
            self.assertEqual(check.call_count, 2)

    def test_an_in_memory_book_switch_cannot_mix_two_generations(self):
        def replace_book(key, *_):
            if key == "s:A":
                self.pricing.book = Actions(self.pricing.root)

        with self.assertRaisesRegex(ValueError, "公司行动清单"):
            self.build(check=replace_book)

    def test_replacing_a_review_with_same_size_and_mtime_interrupts_publication(self):
        from test_screen_data import save_events

        root = self.pricing.root
        review = save_events(root, end="2026-07-31") / "review.csv"
        review.write_bytes(b"symbol,day,severity,reason\nA,2026-03-31,hold,proof\n")
        self.pricing = QuoteBasis(root)
        original, _ = self.pricing.publication_basis()

        def replace_review(key, *_):
            if key == "s:A":
                info = review.stat()
                new = review.with_suffix(".new")
                new.write_bytes(review.read_bytes().replace(b"A,", b"B,"))
                os.utime(new, ns=(info.st_atime_ns, info.st_mtime_ns))
                new.replace(review)

        with self.assertRaisesRegex(ValueError, "公司行动清单"):
            self.build(check=replace_review)
        self.assertNotEqual(version(root), original)

    def test_corrected_prefix_gaps_zero_volume_and_backfill_replay_only_one_symbol(self):
        self.add(day="2026-04-02")
        self.compare(set())
        self.add()
        self.compare({"s:A"})
        with store.connect(self.snap.dbfile, write=True) as db:
            db.execute("UPDATE bars SET volume=300 WHERE ticker='s:A' AND day='2026-04-01'")
            db.commit()
        self.compare({"s:A"})
        self.add(day="2026-04-06", volume=0)
        self.compare({"s:A"})
        self.add(day="2026-04-07")
        self.compare({"s:A"})
        self.add(day="2026-04-08", close=100)
        self.compare({"s:A"})

    def test_event_inputs_issue_and_future_ex_date_are_independently_guarded(self):
        self.book.cash["A"]["2026-03-31"] = 0.5
        self.book.splits["C"]["2026-04-01"] = 0.5
        self.compare({"s:A"})
        self.add("s:A")
        self.add("s:C", close=5)
        self.compare({"s:C"})
        self.book.manual.add(("C", "2026-04-01"))
        self.book.ratios["C", "2026-04-01"] = 0.25
        self.book.flags["D"].append({"day": "2026-03-31", "reason": "review", "severity": "warn"})
        self.book.approved.add(("F", "2026-03-31"))
        self.book.segments["H"].append(("2026-03-30", "2026-03-30", 2, 0.5))
        self.snap.items["s:E"]["securityId"] = "new-issue"
        self.compare({"s:C", "s:D", "s:E", "s:F", "s:H"})
        self.book.cash["A"]["2026-03-31"] = 0.75
        self.compare({"s:A"})

    def test_pre_chart_splits_are_published_only_for_the_current_issue(self):
        self.book.splits["A"].update({"2025-12-01": .2, "2026-03-30": .5})
        self.book.ratios["A", "2026-03-30"] = .25
        self.snap.items["s:A"]["issueStart"] = "2026-01-01"
        self.compare({"s:A"})
        item = self.cache().before["s:A"][-1]
        self.assertEqual(item["earningsSplits"], [["2026-03-30", .25]])
        self.assertFalse(item["events"])
        self.book.splits["A"]["2026-02-01"] = .1
        self.compare({"s:A"})

    def test_later_split_reprices_older_cash_in_individual_bar_units(self):
        self.book.cash["A"]["2026-03-31"] = .5
        self.compare({"s:A"})
        self.book.splits["A"]["2026-04-01"] = .5
        self.compare({"s:A"})
        item = self.cache().before["s:A"][-1]
        self.assertEqual(item["events"][0][-1], 1.)
        self.add("s:A", close=5)
        self.compare({"s:A"})
        self.assertEqual(self.cache().before["s:A"][-1]["events"][0][-1], .5)

    def test_unresolved_hold_before_first_bar_is_not_a_clearance_date(self):
        hold = {"day": "2026-03-21", "severity": "hold", "first_safe_date": "", "reason": "review"}
        self.book.flags["A"].append(hold)
        self.compare({"s:A"})
        item = self.cache().before["s:A"][-1]
        self.assertEqual(item["earningsFrom"], "9999-12-31")
        self.assertIsNone(item["pair"][3])
        hold["first_safe_date"] = "2026-03-24"
        self.compare({"s:A"})
        self.assertEqual(self.cache().before["s:A"][-1]["earningsFrom"], "2026-03-24")
        self.assertEqual(self.cache().before["s:A"][-1]["pair"][3], 10.)
        hold["first_safe_date"] = ""
        self.snap.items["s:A"]["issueStart"] = "2026-03-25"
        self.compare({"s:A"})
        item = self.cache().before["s:A"][-1]
        self.assertEqual(item["earningsFrom"], "2026-03-25")
        self.assertEqual(item["pair"][3], 10.)

    def test_history_repack_and_explicit_audit_never_substitute_a_cached_prefix(self):
        changed = self.marks.copy()
        part = blocks.bucket("s:G", blocks.HISTORY_PARTS)
        changed[part] = "changed"
        self.compare({"s:G"}, marks=changed)
        seen = []
        self.assertEqual(self.build(self.cache(), check=lambda k, old, new, ledger: seen.append(len(old))),
                         self.first)
        self.assertEqual(seen, [2] * len(self.snap.items))
        self.snap.items["s:G"]["count"] += 1
        with self.assertRaisesRegex(ValueError, "日线与证券目录"):
            self.build(self.cache())

    def test_truncated_stale_or_unwritable_checkpoint_never_changes_the_result(self):
        self.assertFalse(self.cache("other-builder").before)
        data = gzip.decompress(self.path.read_bytes())
        self.path.write_bytes(gzip.compress(bytes(32) + data[32:]))
        self.assertFalse(self.cache().before)
        self.path.write_bytes(self.path.read_bytes()[:-5])
        self.assertFalse(self.cache().before)
        with patch("cloud_ledger.atomic", side_effect=OSError), self.assertLogs("once", level="WARNING"):
            self.assertEqual(self.build(self.cache()), self.first)
        self.assertFalse(self.cache().before)

    def test_inconsistent_records_replay_only_affected_issues(self):
        cache = self.cache()
        # Even a readable cache cannot supply a record for a different issue or tail.
        cache.before["s:A"][-1]["securityId"] = "old-issue"
        cache.before["s:B"][2][0] = "2026-03-30"
        cache.before["s:C"][1] = -1
        cache.before["s:D"] = []
        cache.before["s:E"][-1].pop("events")
        cache.before["s:F"][-1]["reviewSignals"] = [["2026-03-30", 1]]
        with patch.object(self.pricing, "ledger", wraps=self.pricing.ledger) as replay:
            self.assertEqual(self.build(cache), self.first)
        self.assertEqual({call.args[1] for call in replay.call_args_list}, {"s:" + k for k in "ABCDEF"})
        self.compare(set())
