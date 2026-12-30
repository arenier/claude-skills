#!/usr/bin/env python3
"""Checks that a commit name is recognised whatever the repository's object format, and that a PR
reads the same without GraphQL.

    python3 selftest.py

Touches neither the network nor the user's credentials.
"""
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import pull  # noqa: E402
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


class WithoutGraphql(unittest.TestCase):
    """What collect.sh writes in a session that refuses `gh pr view` and `gh pr checks`."""

    PR = {"number": 1, "title": "t", "html_url": "u", "state": "open", "merged_at": None, "draft": False, "head": {"ref": "feat/x", "sha": "b" * 64}}

    def test_the_pull_request_has_the_shape_of_gh_pr_view(self):
        commits = [{"sha": "a" * 64, "commit": {"committer": {"date": "2026-12-30T10:00:00Z"}}}]
        self.assertEqual(pull.view(self.PR, commits), {
            "number": 1, "title": "t", "url": "u", "state": "OPEN", "isDraft": False, "reviewDecision": None, "headRefName": "feat/x",
            "headRefOid": "b" * 64, "commits": [{"oid": "a" * 64, "committedDate": "2026-12-30T10:00:00Z"}]})
        self.assertEqual(pull.view({**self.PR, "state": "closed", "merged_at": "x"}, [])["state"], "MERGED")

    def test_a_check_says_its_result_or_that_it_still_runs(self):
        runs = [{"name": "test", "status": "completed", "conclusion": "failure", "html_url": "l"}, {"name": "lint", "status": "in_progress", "conclusion": None, "html_url": "m"}]
        self.assertEqual(pull.checks(runs, [{"context": "deploy", "state": "success", "target_url": None}]),
                         "test\tfailure\tl\nlint\tin_progress\tm\ndeploy\tsuccess\t")


if __name__ == "__main__":
    unittest.main()
