"""Helpers for composing isolated unittest fixtures."""
import unittest


def start_case(owner, case):
    """Run another case's setup and unwind its resources even if setup fails."""
    owner.addCleanup(case.doCleanups)
    case.setUp()
    return case


class FixtureTests(unittest.TestCase):
    def test_cleanup_survives_incomplete_setup_and_runs_in_reverse_order(self):
        closed = []

        class Incomplete(unittest.TestCase):
            def setUp(self):
                self.addCleanup(closed.append, "first")
                self.addCleanup(closed.append, "second")
                raise RuntimeError("setup failed")

        owner = unittest.TestCase()
        with self.assertRaisesRegex(RuntimeError, "setup failed"):
            start_case(owner, Incomplete())
        self.assertTrue(owner.doCleanups())
        self.assertEqual(closed, ["second", "first"])
