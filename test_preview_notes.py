"""Session annotations from synthetic dated directories, independent of prices."""

import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import gap_reasons
import security_master as ids
import test_listing_continuity as listings
import test_preview_closes as isolated
import test_preview_trail as trail
from preview_notes import collect
from test_preview_rebuild import packet

DAYS = [listings.BASE, listings.MON, listings.TUE, listings.WED]
P, H, E, M = "s:MOG.B", "s:HALT", "s:ABR$D", "s:TCBS"


class PreviewNotes(unittest.TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "daily.sqlite3"
        for day in DAYS:
            rows, refs = listings.edition(day)
            for key, name, category in (
                (P, "Example Class B Common Stock", "equity_candidate"),
                (H, "Suspended Ordinary Shares", "equity_candidate"),
                (E, "Example Series D Preferred", "preferred"),
                (M, "Example Common Stock", "equity_candidate"),
            ):
                rows[key] = {"name": name, "exchange_code": "N", "category": category}
            issues = ids.observe(path, day, rows, refs)
        items = {k: {"id": k, "symbol": k[2:], "first": DAYS[0], "last": DAYS[0]} for k in issues}
        ids.identify(items, issues, day=DAYS[-1])
        self.snap = SimpleNamespace(
            asof=DAYS[-1],
            directory_day=DAYS[-1],
            issue_stamp=ids.stamp(path),
            issues=issues,
            dbfile=path,
            items=items,
        )
        self.coverage = gap_reasons.coverage(
            {
                "missingSymbols": [M, P],
                "haltedSymbols": [H],
                "emptySymbols": [E],
                "review": {"priorCloseOnly": [P], "conflicts": [M, P]},
                "gapReasons": {"prior": [P], "conflict": [M]},
            }
        )
        self.expected = {
            key: [issues[key].sid, kind]
            for key, kind in ((P, "prior"), (H, "halted"), (E, "empty"), (M, "missing"))
        }

    def notes(self):
        return collect(self.snap, DAYS, {}, self.coverage)

    def test_sorted_sid_and_status_only_no_mutations_or_per_symbol_queries(self):
        rows = {"i:SPX": [1], listings.BEP: [2]}
        self.coverage["missingSymbols"].extend([None, "", {}, M, *rows, "s:UNKNOWN"])
        original = deepcopy((self.coverage, self.snap.items, rows))
        with patch.object(ids, "directory", wraps=ids.directory) as reads:
            result = collect(self.snap, DAYS, rows, self.coverage)
            self.assertEqual(reads.call_count, len(DAYS))
        self.assertEqual(result, self.expected)
        self.assertEqual(list(result), sorted(result))
        self.assertEqual((self.coverage, self.snap.items, rows), original)
        with patch.object(ids, "directory") as reads:
            self.assertFalse(collect(self.snap, DAYS, self.expected | rows, self.coverage))
            self.assertFalse(collect(self.snap, DAYS, {}, {}))
            reads.assert_not_called()

    def test_prior_without_gap_and_reviewed_listing_changes(self):
        self.coverage["missingSymbols"] = [M, listings.SLBT, listings.AWP, listings.BEP]
        self.coverage["gapReasons"].pop("prior")
        self.snap.items[P]["last"] = DAYS[-1]
        for key in (listings.SLBT, listings.AWP, listings.BEP):
            self.expected[key] = [self.snap.issues[key].sid, "missing"]
        self.assertEqual(self.notes(), self.expected)

    def test_disagreeing_lists_only_remove_affected_notes(self):
        for dest, name, key in (
            (self.coverage, "haltedSymbols", E),
            (self.coverage, "emptySymbols", M),
            (self.coverage, "missingSymbols", H),
            (self.coverage, "emptySymbols", P),
            (self.coverage, "identityHolds", M),
            (self.coverage["review"], "priorCloseOnly", H),
            (self.coverage["review"], "conflicts", E),
            (self.coverage["gapReasons"], "positive", E),
            (self.coverage["gapReasons"], "identity", P),
        ):
            with self.subTest(field=name, ticker=key), patch.dict(dest, {name: [*dest.get(name, []), key]}):
                self.assertEqual(self.notes(), {k: value for k, value in self.expected.items() if k != key})

    def test_current_item_or_directory_mismatch_leaves_others_intact(self):
        expected = {k: v for k, v in self.expected.items() if k != P}
        for field, value in {
            "securityId": "former",
            "identityIssue": "held",
            "symbol": "MOG.A",
            "id": "s:MOG.A",
            "name": "Example Class A Common Stock",
            "category": "preferred",
            "exchange": "Nasdaq",
            "issuerCik": 42,
            "issueStart": DAYS[1],
            "first": DAYS[1],
        }.items():
            with self.subTest(field=field), patch.dict(self.snap.items[P], {field: value}):
                self.assertEqual(self.notes(), expected)
        with patch.dict(self.snap.issues, {P: replace(self.snap.issues[P], status=ids.DIFFERENT)}):
            self.assertEqual(self.notes(), expected)
        with patch.dict(self.snap.items, {P: None}):
            self.assertEqual(self.notes(), expected)
        with patch.dict(self.snap.items[E], last=DAYS[-1]):
            self.assertNotIn(E, self.notes())

    def test_each_dated_directory_including_base_is_required(self):
        read = ids.directory
        for when in DAYS:
            for change in (
                None,
                {"status": ids.ABSENT},
                {"sid": "former"},
                {"start": DAYS[1]},
                {"name": ""},
                {"exchange_code": "Q"},
                {"category": "other"},
                {"name": "Example Class A Common Stock"},
            ):

                def altered(path, day, *, exact, target=when, fields=change):
                    dated, book = read(path, day, exact=exact)
                    if day == target:
                        issue = book.pop(P)
                        if fields:
                            book[P] = replace(issue, **fields)
                    return dated, book

                with self.subTest(when=when, change=change), patch.object(ids, "directory", side_effect=altered):
                    self.assertEqual(self.notes(), {k: v for k, v in self.expected.items() if k != P})

    def test_incomplete_calendar_stale_or_unreadable_optional_data_never_blocks_preview(self):
        for days in ([], DAYS[:1], DAYS[::2] + DAYS[-1:], DAYS[:-1], DAYS[::-1]):
            with self.subTest(days=days):
                self.assertFalse(collect(self.snap, days, {}, self.coverage))
        for field, value in (("asof", DAYS[0]), ("directory_day", DAYS[1]), ("issue_stamp", -1)):
            with patch.object(self.snap, field, value):
                self.assertFalse(self.notes())
        with patch.object(ids, "stamp", side_effect=[self.snap.issue_stamp, -1]):
            self.assertFalse(self.notes())
        with patch.object(ids, "directory", return_value=("", {})):
            self.assertFalse(self.notes())
        with patch.object(ids, "directory", side_effect=OSError("unavailable")):
            self.assertFalse(self.notes())
        for broken in (None, "bad", {"day": DAYS[0], "missingSymbols": [M]}, {"missingSymbols": M}):
            self.assertFalse(collect(self.snap, DAYS, {}, broken))

    def test_actual_snapshot_does_not_infer_notes_from_absent_price_history(self):
        f = trail.PreviewTrailTests()
        self.addCleanup(f.doCleanups)
        f.setUp()
        f.stage(trail.BASE, (trail.A, trail.B, trail.I), 12)
        f.stage(trail.MIDDLE, (trail.A, trail.I), 13)
        f.reload()
        days = [trail.BASE, trail.MIDDLE]
        rows = trail.latest(f.snap, trail.MIDDLE)
        self.assertFalse(collect(f.snap, days, rows, {"review": {}}))
        self.assertEqual(
            collect(f.snap, days, rows, {"emptySymbols": [trail.A, trail.B]}),
            {trail.B: [f.snap.issues[trail.B].sid, "empty"]},
        )

    def test_packet_keeps_isolated_close_and_preserves_legacy_replay(self):
        case = isolated.IsolatedCloses()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.missing_session()
        priced = case.check(True)
        self.assertNotIn(isolated.K, priced.get("sessionNotes", {}))
        case.pending.quotes.clear()
        unpriced = case.check(False)
        self.assertEqual(unpriced.pop("sessionNotes"), {isolated.K: [case.sid, "missing"]})
        self.assertEqual(unpriced["rows"], priced["rows"])
        self.assertEqual(unpriced, packet(case.build(original_pricing=True)[1]))
