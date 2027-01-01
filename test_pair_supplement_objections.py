"""Archived market additions can dispute a comparison without supplying a trade."""
from copy import deepcopy
import unittest
from unittest.mock import patch

import test_preview_pairs as pairs
from test_preview_pairs import DAY, KEY, PEER, PRIOR
from test_preview_rebuild import packet
import test_previous_closes as previous


class PairSupplementObjections(unittest.TestCase):
    def fixture(self, *, missing=False):
        case = previous.PreviousCloseTests() if missing else pairs.IndependentPairs()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def today(self, case, price):
        with patch.object(pairs, "PRIOR", DAY):
            record = case.supplement(price, 800)
            case.store_supplement(dict(record, at=case.saved[DAY]["checked"]))

    def test_old_paired_price_checks_both_immutable_editions_without_creating_history(self):
        sample = self.fixture(missing=True)
        case = sample.c
        frozen = deepcopy((case.f.snap.items, case.f.snap.trades))
        for first, last in ((10., 11.), (11., 10.)):
            with self.subTest(first=first, last=last):
                early = case.supplement(first, 800)
                sample.check(first == 11.)
                later = case.supplement(last, 810, previous=early)
                sample.check(False)
                case.store_supplement(dict(later, at=case.saved[DAY]["checked"] + 1))
                sample.check(first == 11.)
                # Losing one file must not wipe a different authenticated objection.
                broken = dict(later, expanded="0"*64) if first == 10. else dict(
                    later, previous=dict(early, expanded="0"*64))
                case.store_supplement(broken)
                sample.check(False)
        case.supplement(11., 800)
        sample.check()
        self.assertEqual((case.f.snap.items, case.f.snap.trades), frozen)
        self.assertIsNone(case.f.db.execute("SELECT 1 FROM bars WHERE day=? AND ticker=?", (PRIOR, KEY)).fetchone())

    def test_both_dates_can_veto_their_own_comparison_but_never_change_the_old_packet(self):
        case = self.fixture()
        original = case.build(pair_supplements=False)
        for day in (PRIOR, DAY):
            with self.subTest(day=day):
                if day == PRIOR:
                    case.supplement(10., 800)
                else:
                    case.supplement(11., 800)
                    self.today(case, 13.)
                self.assertEqual(case.build(pair_supplements=False), original)
                data = case.check(False)
                unchanged = packet(original[1])
                unchanged["isolatedMoves"].pop(KEY)
                self.assertIn(PEER, data["isolatedMoves"])
                self.assertEqual(data, unchanged)
        self.today(case, 12.)
        self.assertEqual(case.build(), original)

    def test_only_verified_appends_apply_and_rounding_cannot_hide_a_changed_direction(self):
        case = self.fixture()
        case.supplement(10., 800, amended=True)
        case.check()
        case.supplement(10., 0)
        case.check()
        case.supplement(11.002, 800)
        case.check()
        early = case.supplement(11., 800)
        case.supplement(11.002, 800, previous=early)
        case.check(False)
        case.prices(.492, .492)
        case.supplement(.4917, 800)
        case.check(False)
        self.today(case, .4917)
        case.check()

    def test_supplements_cannot_release_a_preexisting_direction_hold_or_certify_a_late_bar(self):
        case = self.fixture()
        seq = case.f.db.execute("SELECT seq FROM bars WHERE day=? AND ticker=?", (PRIOR, PEER)).fetchone()[0]
        case.review(seq=seq)
        case.supplement(11., 500)
        case.check(False)
        case.prices(.492, .492)
        case.market(PRIOR, .4917, 750)
        case.dispute(PRIOR, .4917, 750)
        case.check(False)
        self.today(case, .4917)
        case.check(False)
