#!/usr/bin/env python3
"""Checks that a commit name is recognised whatever the repository's object format.

    python3 selftest.py

Touches neither the network nor the user's credentials.
"""
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from render import validate  # noqa: E402
from sources import AUTO_MARKER  # noqa: E402

COMMITS = {"abbreviated": "a1b2c3d", "sha1": "a" * 40, "sha256": "a" * 64}


class CommitNames(unittest.TestCase):
    def test_the_marker_of_the_routine_is_found(self):
        for form, sha in COMMITS.items():
            with self.subTest(form):
                found = AUTO_MARKER.search(f"<!-- pr-review-auto: {sha} -->")
                self.assertEqual(found and found.group(1), sha)

    def test_a_fixed_point_accepts_its_commit(self):
        for form, sha in COMMITS.items():
            with self.subTest(form):
                point = {"title": "t", "verdict": "v", "outcome": "o", "proof": "p", "severity": "minor", "status": "fixed", "note": sha}
                self.assertEqual(validate({"summary": "s", "points": [point]}), [])

    def test_a_fixed_point_refuses_what_is_not_a_commit(self):
        point = {"title": "t", "verdict": "v", "outcome": "o", "proof": "p", "severity": "minor", "status": "fixed", "note": "done"}
        self.assertEqual(len(validate({"summary": "s", "points": [point]})), 1)


if __name__ == "__main__":
    unittest.main()
