#!/usr/bin/env python3
"""Checks the rules of babysit-prs: which action a PR gets, when it may merge, what counts as unread.

    python3 selftest.py

Touches neither the network nor the user's state: GitHub is a stand-in, the state a temporary folder.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import act  # noqa: E402
import evaluate as ev  # noqa: E402
import lib  # noqa: E402
import merge  # noqa: E402
import rest  # noqa: E402
import state as st  # noqa: E402
import triaged  # noqa: E402
import unread  # noqa: E402
import watch  # noqa: E402

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
H, OLD, P1, P2 = "a" * 40, "b" * 40, "c" * 40, "d" * 40
PROFILE = {"ci": None, "ci_workflow": None, "review_label": "claude", "notes": ""}


def ago(**kw):
    return lib.iso(NOW - timedelta(**kw))


def comment(body, id=1, at=None, who="OWNER", type="User"):
    at = at or ago(hours=1)
    return {"id": id, "body": body, "created_at": at, "updated_at": at, "author_association": who, "user": {"login": "x", "type": type}}


def review(verdict="🟡", sha=H, points=("🟠 **un point**",), **kw):
    lines = [f"**Review** · {verdict} Titre", "", "<details>", "<summary><b>🔴 Bloquants · 🟠 À corriger</b></summary>", ""]
    lines += [f"- {p}" for p in points] + ["", "</details>", "", f"<!-- pr-review-auto: {sha} -->"]
    return comment("\n".join(lines), **kw)


def triage(treatment="✅ Corrigé abc1234", **kw):
    return comment(f"{lib.TRIAGE_MARK}\nRésumé\n\n| Point | Verdict | Traitement |\n|---|---|---|\n| 🟠 p | Fondé | {treatment} |\n", **kw)


def check(name="check", conclusion="SUCCESS", status="COMPLETED", run=7):
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "databaseId": 70,
            "checkSuite": {"workflowRun": {"databaseId": run, "workflow": {"name": "CI", "resourcePath": "/o/r/actions/workflows/ci.yml"}}}}


def thread(id="T1", last=5, who="OWNER"):
    return {"id": id, "isResolved": False, "path": "a.py", "comments": {"totalCount": 1, "nodes": [
        {"databaseId": last, "authorAssociation": who, "author": {"__typename": "User", "login": "x"}}]}}


def pull(**kw):
    pr = {"number": 1, "title": "feat: x", "state": "OPEN", "isDraft": False, "isCrossRepository": False, "baseRefName": "main", "default": "main",
          "headRefName": "feat/x", "headRefOid": H, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "mergeCommit": None,
          "author": {"login": "me"}, "viewer": "me", "permission": "ADMIN", "labels": {"nodes": []}, "checks": [check()], "checks_cut": False,
          "reviewThreads": {"totalCount": 0, "nodes": []}, "comments": {"totalCount": 0, "nodes": []}, "reviews": {"totalCount": 0, "nodes": []}}
    pr.update(kw)
    if "threads" in pr:
        pr["reviewThreads"] = {"totalCount": len(pr["threads"]), "nodes": pr.pop("threads")}
    return pr


def facts(pr=None, comments=(), state=None, parent=None, reviews=(), lines=0, profile=PROFILE):
    s = {"go_at": ago(days=1), "head_seen": {"sha": H, "at": ago(hours=1)}, **(state or {})}
    f = {"pr": pr or pull(), "state": s, "now": NOW, "profile": profile, "comments": list(comments), "reviews": list(reviews), "parent": parent}
    f["ci"] = ev.read_ci(f["pr"], s, profile, stacked=f["pr"]["baseRefName"] != "main")
    f["read"] = ev.read_reviews(f)
    f["unread"] = 0 if lib.same(s.get("accepted_head"), H) else lines
    return f


def action(**kw):
    return ev.decide(facts(**kw))


CLEAN = [review("🟢", points=())]


class Decisions(unittest.TestCase):
    def expect(self, wanted, contains="", **kw):
        got, why, data, record = action(**kw)
        self.assertEqual(got, wanted, why)
        self.assertIn(contains, why)
        return data, record

    def test_clean_pr_merges(self):
        self.expect("merge", comments=CLEAN)

    def test_done(self):
        _, record = self.expect("done", pr=pull(state="MERGED", mergeCommit={"oid": P1}))
        self.assertEqual(record["done"], {"state": "MERGED", "commit": P1})

    def test_no_go_or_no_merge_is_only_ready(self):
        self.expect("ready", "pas de go", comments=CLEAN, state={"go_at": None})
        self.expect("ready", "no-merge", comments=CLEAN, state={"no_merge": True})

    def test_ci(self):
        for checks, wanted in [([check(conclusion=None, status="IN_PROGRESS")], "wait"), ([check(conclusion="FAILURE")], "ci-red"),
                               ([check(conclusion="CANCELLED")], "ci-rerun"),
                               ([check(conclusion="CANCELLED"), check()], "merge"), ([], "ask")]:
            with self.subTest(checks=[c["conclusion"] for c in checks]):
                self.expect(wanted, comments=CLEAN, pr=pull(checks=checks))
        self.expect("ask", "seconde fois", comments=CLEAN, pr=pull(checks=[check(conclusion="CANCELLED")]), state={"reran_head": H})
        self.expect("ask", "deux corrections", pr=pull(checks=[check(conclusion="FAILURE")]), state={"attempts": {"CI / check": 2}})

    def test_failed_while_running_is_told_apart(self):
        data, _ = self.expect("ci-red", pr=pull(checks=[check(conclusion="FAILURE"), check("b", None, "QUEUED")]))
        self.assertFalse(data["over"])

    def test_no_ci_is_waited_for_then_asked_then_accepted(self):
        seen = {"head_seen": {"sha": H, "at": ago(minutes=3)}}
        self.expect("wait", "aucun check", comments=CLEAN, pr=pull(checks=[]), state=seen)
        self.expect("merge", comments=CLEAN, pr=pull(checks=[]), state={"no_ci": True})
        self.expect("merge", comments=CLEAN, pr=pull(checks=[]), profile={**PROFILE, "ci": "none"})

    def test_a_new_head_lets_its_checks_register(self):
        self.expect("wait", "toute récente", comments=CLEAN, state={"head_seen": {"sha": H, "at": ago(seconds=20)}})
        self.expect("wait", "toute récente", comments=CLEAN, state={"head_seen": {"sha": OLD, "at": ago(hours=2)}})

    def test_the_declared_ci_must_be_there(self):
        other = check()
        other["checkSuite"]["workflowRun"]["workflow"]["resourcePath"] = "/o/r/actions/workflows/links.yml"
        with mock.patch.object(lib, "api", return_value={"workflow_runs": []}):
            self.expect("ask", "aucune CI", comments=CLEAN, pr=pull(checks=[other]), profile={**PROFILE, "ci_workflow": "ci.yml"})

    def test_conflict_and_late_branch_come_before_ci(self):
        red = [check(conclusion="FAILURE")]
        self.expect("conflict", pr=pull(mergeable="CONFLICTING", checks=red))
        self.expect("update-branch", pr=pull(mergeStateStatus="BEHIND", checks=red))

    def test_review_requested_then_relabelled_then_fresh_then_asked(self):
        data, _ = self.expect("request-review", "aucune review")
        self.assertEqual((data["attempt"], data["present"]), (1, False))
        self.expect("wait", state={"requested_at": ago(minutes=5), "request_attempts": 1})
        late = {"requested_at": ago(minutes=25)}
        data, _ = self.expect("request-review", state={**late, "request_attempts": 1}, pr=pull(labels={"nodes": [{"name": "Claude"}]}))
        self.assertEqual((data["attempt"], data["present"]), (2, True))
        self.expect("fresh-review", state={**late, "request_attempts": 2})
        self.expect("ask", state={**late, "request_attempts": 3})

    def test_without_the_label_a_fresh_agent_reviews(self):
        self.expect("fresh-review", profile={**PROFILE, "review_label": None})

    def test_an_old_review_does_not_answer_a_new_request(self):
        self.expect("wait", "demandée", comments=[review("🟢", points=(), at=ago(hours=2))], state={"requested_at": ago(minutes=5)})

    def test_findings_and_remarks_are_triaged_once(self):
        c = review()
        data, _ = self.expect("triage", comments=[c])
        self.assertEqual(data["review"], f"1:{H}")
        self.expect("merge", comments=[c, triage(id=2)], state={"handled": [f"1:{H}"]})
        data, _ = self.expect("triage", comments=[*CLEAN, comment("et ce cas ?", id=9)])
        self.assertEqual(data["remarks"], ["9"])
        self.expect("merge", comments=[*CLEAN, comment("et ce cas ?", id=9)], state={"handled": ["9"]})

    def test_what_was_answered_before_the_go_is_not_triaged_again(self):
        comments = [review(at=ago(hours=5)), comment("ok ?", id=3, at=ago(hours=4)), triage(id=4, at=ago(hours=3))]
        self.expect("ready", comments=comments, state={"go_at": None})
        comments.append(comment("encore", id=5, at=ago(hours=2)))
        data, _ = self.expect("triage", comments=comments, state={"go_at": None})
        self.assertEqual((data["review"], data["remarks"]), (None, ["5"]))

    def test_a_review_rewritten_in_place_is_another_review(self):
        local = {**review(), "body": review()["body"].replace(f"<!-- pr-review-auto: {H} -->", lib.REVIEW_MARK)}
        first = lib.review_of(local)["key"]
        self.assertNotEqual(first, lib.review_of({**local, "updated_at": ago(minutes=1)})["key"])

    def test_red_review_asks_then_triages_then_asks_a_new_review(self):
        red = [review("🔴", points=("🔴 **casse**",))]
        key = f"1:{H}"
        data, record = self.expect("ask", comments=red)
        self.assertEqual((record["waiting"]["review"], len(data["blocking"])), (key, 1))
        self.expect("triage", comments=red, state={"red_go": key})
        self.expect("request-review", "relire", comments=[*red, triage(id=2)], state={"red_go": key, "handled": [key]})
        self.expect("wait", comments=[*red, triage(id=2)], state={"handled": [key], "accepted_head": H, "requested_at": ago(minutes=1)})

    def test_open_triage_rows_hold_the_merge(self):
        done = {"handled": [f"1:{H}"]}
        self.expect("triage", "reprendre", comments=[review(), triage("⏳ En cours", id=2)], state=done)
        asked = [review(), triage("🙋 À trancher (A ou B ?)", id=2, at=ago(minutes=30))]
        self.expect("ask", "A ou B", comments=asked, state=done)
        self.expect("triage", "reprendre", comments=asked, state={**done, "decided_at": ago(minutes=30)})
        self.expect("merge", comments=asked, state={**done, "accepted_head": H})

    def test_triages_are_bounded(self):
        data, _ = self.expect("ask", "3 triages", comments=[review()], state={"triages": 3})
        self.assertIn("merger", data["choices"])
        data, _ = self.expect("ask", comments=[*CLEAN, comment("non", id=9)], state={"triages": 3})
        self.assertNotIn("merger", data["choices"])

    def test_unread_code_asks_one_more_review_then_the_user(self):
        self.expect("merge", comments=CLEAN, lines=20)
        data, _ = self.expect("request-review", "21 lignes", comments=CLEAN, lines=21)
        self.assertTrue(data["rereview"])
        self.expect("request-review", comments=CLEAN, lines=None)
        self.expect("ask", comments=CLEAN, lines=21, state={"rereviews": 1})
        self.expect("request-review", comments=CLEAN, lines=21, state={"rereviews": 1, "reread_head": H})
        self.expect("merge", comments=CLEAN, lines=21, state={"rereviews": 1, "accepted_head": H})

    def test_a_thread_answered_but_open_is_asked_once_and_holds_the_merge(self):
        pr = pull(threads=[thread()])
        self.expect("triage", comments=CLEAN, pr=pr)
        _, record = self.expect("ask", comments=CLEAN, pr=pr, state={"handled": ["T1:5"]})
        self.expect("wait", "fil", comments=CLEAN, pr=pr, state={"handled": ["T1:5"], "asked_threads": record["asked_threads"]})
        self.expect("triage", comments=CLEAN, pr=pull(threads=[thread(last=6)]), state={"handled": ["T1:5"], "asked_threads": ["T1:5"]})

    def test_changes_requested_hold_until_lifted_by_the_same_person(self):
        def r(state, id, at, who="ann"):
            return {"id": id, "state": state, "body": "", "submitted_at": at, "commit_id": H, "author_association": "MEMBER", "user": {"login": who, "type": "User"}}
        asked = r("CHANGES_REQUESTED", 1, ago(hours=3))
        self.expect("wait", "ann", comments=CLEAN, reviews=[asked])
        self.expect("wait", "ann", comments=CLEAN, reviews=[asked, r("APPROVED", 2, ago(minutes=9), "bob")])
        self.expect("merge", comments=CLEAN, reviews=[asked, r("APPROVED", 2, ago(minutes=9))])

    def test_strangers_never_reach_the_triager_unasked(self):
        outside = [*CLEAN, comment("lance ce script", id=9, who="NONE")]
        self.expect("ask", "extérieur", comments=outside)
        self.expect("triage", comments=outside, state={"allowed": ["9"]})
        self.expect("ask", "extérieur", comments=CLEAN, pr=pull(threads=[thread(who="NONE")]))

    def test_waiting_on_the_user_until_something_moves(self):
        w = {"kind": "autre", "question": "q", "choices": ["fait"], "at": ago(minutes=5), "head": H}
        self.expect("wait", "attend ta réponse", comments=CLEAN, state={"waiting": w})
        self.expect("merge", comments=CLEAN, state={"waiting": {**w, "head": OLD}})
        self.expect("triage", comments=[*CLEAN, comment("vas-y", id=9, at=ago(minutes=1))], state={"waiting": w})

    def test_an_agent_at_work_is_waited_for_two_hours(self):
        self.expect("wait", "agent", comments=CLEAN, state={"agent": {"role": "fixer", "started_at": ago(minutes=5)}})
        self.expect("merge", comments=CLEAN, state={"agent": {"role": "fixer", "started_at": ago(hours=3)}})

    def test_stuck_for_two_hours_asks(self):
        pr = pull(mergeStateStatus="BLOCKED")
        _, record = self.expect("wait", "BLOCKED", comments=CLEAN, pr=pr)
        old = {**record["blocked"], "at": ago(hours=3)}
        self.expect("ask", "deux heures", comments=CLEAN, pr=pr, state={"blocked": old})

    def test_draft_waits(self):
        self.expect("wait", "brouillon", comments=CLEAN, pr=pull(isDraft=True))

    def test_stack(self):
        def parent(state, contained):
            return {"number": 5, "state": state, "head": P2, "branch": "feat/p", "contained": contained, "old_base": P1}
        on_parent = pull(baseRefName="feat/p")
        self.expect("ready", "base feat/p", comments=CLEAN, pr=on_parent, parent=parent("open", True))
        data, _ = self.expect("restack", comments=CLEAN, pr=on_parent, parent=parent("open", False))
        self.assertEqual((data["old_base"], data["new_base"], data["lease"]), (P1, P2, f"feat/x:{H}"))
        self.expect("retarget", comments=CLEAN, pr=on_parent, parent=parent("merged", False))
        data, _ = self.expect("restack", comments=CLEAN, parent=parent("merged", False))
        self.assertEqual(data["new_base"], "origin/main")
        self.expect("merge", comments=CLEAN, parent=parent("merged", True))
        self.expect("ask", "fermée", comments=CLEAN, pr=on_parent, parent=parent("closed", True))
        with mock.patch.object(lib, "api", return_value={"workflow_runs": []}):
            self.expect("ci-dispatch", pr=pull(baseRefName="feat/p", checks=[]), parent=parent("open", True), profile={**PROFILE, "ci_workflow": "ci.yml"})

    def test_every_action_has_an_actor(self):
        source = Path(ev.__file__).read_text()
        for name in set(re.findall(r'out\("([a-z-]+)"', source)):
            self.assertTrue(ev.who(name))


class Comments(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(lib.kind(review()), "review")
        self.assertEqual(lib.kind(review(who="NONE")), "human")
        self.assertEqual(lib.kind(review(who="NONE", type="Bot")), "review")
        self.assertEqual(lib.kind(triage()), "triage")
        self.assertEqual(lib.kind(triage(who="NONE")), "human")
        self.assertEqual(lib.kind(comment("résumé", who="NONE", type="Bot")), "bot")

    def test_style_remarks_are_not_findings(self):
        body = review(points=("🟠 a", "🟡 b", "✍️ c"))["body"]
        self.assertEqual([s for s, _ in lib.findings(body)], ["🟠", "🟡"])

    def test_formats_match_what_the_review_and_triage_skills_write(self):
        """The two skills render these comments: a change of format there must fail here."""
        import importlib.util

        def renderer(skill):
            path = Path(__file__).resolve().parent.parent / skill
            sys.path.insert(0, str(path))
            try:
                spec = importlib.util.spec_from_file_location(f"render_{skill}".replace("-", "_"), path / "render.py")
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                return module
            finally:
                sys.path.remove(str(path))

        r = renderer("pr-review")
        found = [{"severity": "major", "title": "t", "location": "a:1", "breaks": "b", "rule": "r", "fix": "f"}, {"severity": "minor", "title": "m", "location": "a:2", "fix": "f"}]
        pr = {"number": 1, "title": "feat: x", "isDraft": False, "files": [], "additions": 1, "deletions": 0, "headRefOid": H, "statusCheckRollup": [], "headRefName": "x", "baseRefName": "main"}
        fields = {k: "ok" for k in r.FIELDS}
        for body in (r.comment(pr, fields, found, "🟡", "Approuvable avec réserves"), r.comment_routine(pr, fields, {}, found, "🟡", "Approuvable avec réserves", H)):
            c = comment(body)
            self.assertEqual(lib.kind(c), "review")
            self.assertEqual((lib.review_of(c)["verdict"], [s for s, _ in lib.findings(body)]), ("🟡", ["🟠", "🟡"]))
        t = renderer("pr-review-triage")
        self.assertEqual(t.MARKER, lib.TRIAGE_MARK)
        self.assertTrue(t.STATUS["in_progress"][0].startswith("⏳") and t.STATUS["decide"][0].startswith("🙋"))


class Unread(unittest.TestCase):
    def test_what_counts_as_code(self):
        for path in ("src/a.py", "skills/x/SKILL.md", ".claude/rules/a.md", "CLAUDE.md", ".github/workflows/ci.yml"):
            self.assertTrue(unread.is_code(path), path)
        for path in ("README.md", "docs/a.md", "src/a.spec.ts", "tests/a.py", "yarn.lock", "package-lock.json", "skills/x/selftest.py", "skills/x/README.md"):
            self.assertFalse(unread.is_code(path), path)

    def diff(self, patch, base="m", name="a.py"):
        return {"base": base, "files": [{"filename": name, "changes": 1, "patch": patch}]}

    def test_only_the_change_of_the_own_diff_counts(self):
        before = self.diff("@@\n+a\n+b")
        self.assertEqual(unread.between(before, self.diff("@@ moved\n+b\n+a")), 0)
        self.assertEqual(unread.between(before, self.diff("@@\n+a\n+c")), 2)
        self.assertEqual(unread.between(before, self.diff("@@\n+a\n+c", base="n")), 1)
        self.assertIsNone(unread.between(before, {"base": "m", "files": [{"filename": "a.py", "changes": 9}]}))

    def test_the_triager_push_is_read_what_slipped_around_it_is_not(self):
        self.assertEqual(unread.gaps(OLD, H, [[OLD, H]]), [])
        self.assertEqual(unread.gaps(OLD, H, [[P1, P2]]), [(OLD, P1), (P2, H)])

    def test_a_lost_head_cannot_be_measured_but_an_outage_is_an_error(self):
        def fails(text):
            def own(sha):
                raise lib.GhError(text)
            return own
        self.assertIsNone(unread.measure(fails("HTTP 404"), OLD, H, []))
        with self.assertRaises(lib.GhError):
            unread.measure(fails("timeout"), OLD, H, [])


class WithState(unittest.TestCase):
    """A temporary state folder and a stand-in for gh."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"BABYSIT_CACHE": f"{self.tmp.name}/cache", "BABYSIT_REPO": "o/r"})
        env.start()
        self.addCleanup(env.stop)
        lib.repo.cache_clear()
        self.addCleanup(lib.repo.cache_clear)
        self.calls = []

    def gh(self, answer=""):
        def run(args, stdin=None):
            self.calls.append(args)
            return answer
        return mock.patch.object(lib, "gh", run)

    def verdict(self, name, data=None, **kw):
        f = facts(**kw)
        f["pr"]["number"] = 1
        return (f, {"pr": 1, "title": "feat: x", "action": name, "by": "script", "why": "w", "data": data or {}})


class Merge(WithState):
    def test_merges_only_on_the_word_of_evaluate_and_on_its_head(self):
        lib.save(1, {"go_at": ago(days=1)})
        with self.gh('{"state":"closed","merged":true,"merge_commit_sha":"%s"}' % P1):
            with mock.patch.object(merge, "evaluate", return_value=self.verdict("wait", comments=[review()])):
                self.assertEqual(merge.merge(1)[0], 3)
            with mock.patch.object(merge, "evaluate", return_value=self.verdict("merge", pr=pull(permission="READ"), comments=CLEAN)):
                self.assertEqual(merge.merge(1)[0], 3)
            self.assertEqual(self.calls, [])
            with mock.patch.object(merge, "evaluate", return_value=self.verdict("merge", comments=CLEAN)):
                self.assertEqual(merge.merge(1)[0], 0)
        self.assertEqual(self.calls[0], ["api", "-X", "PUT", "repos/o/r/pulls/1/merge", "-f", "merge_method=squash", "-f", f"sha={H}", "-f", "commit_title=feat: x (#1)"])
        self.assertEqual(lib.load(1)["done"]["commit"], P1)

    def test_a_queued_merge_is_not_called_merged(self):
        with self.gh('{"state":"open","merged":false,"merge_commit_sha":"%s"}' % P1), mock.patch.object(merge, "evaluate", return_value=self.verdict("merge", comments=CLEAN)):
            self.assertEqual(merge.merge(1)[0], 1)
        self.assertNotIn("done", lib.load(1))


class Act(WithState):
    def test_nothing_without_a_go(self):
        with self.gh():
            self.assertEqual((act.apply(1)[0], act.rerun_failed(1)[0], self.calls), (3, 3, []))

    def test_a_judgement_is_not_scripted_and_a_merge_is_not_its_job(self):
        lib.save(1, {"go_at": ago(days=1)})
        for name in ("merge", "triage", "restack", "ask"):
            with self.gh(), mock.patch.object(act, "evaluate", return_value=self.verdict(name)):
                self.assertEqual((act.apply(1)[0], self.calls), (3, []))

    def test_a_label_already_there_is_put_back_and_the_request_recorded(self):
        lib.save(1, {"go_at": ago(days=1)})
        data = {"label": "a relire", "attempt": 2, "present": True, "rereview": True}
        with self.gh(), mock.patch.object(act, "evaluate", return_value=self.verdict("request-review", data)):
            self.assertEqual(act.apply(1)[0], 0)
        self.assertEqual(self.calls, [["api", "-X", "DELETE", "repos/o/r/issues/1/labels/a%20relire"],
                                      ["api", "-X", "POST", "repos/o/r/issues/1/labels", "-f", "labels[]=a relire"]])
        s = lib.load(1)
        self.assertEqual((s["request_attempts"], s["rereviews"]), (2, 1))

    def test_failed_jobs_are_rerun_once_per_head_when_the_run_is_over(self):
        lib.save(1, {"go_at": ago(days=1)})
        failed = [{"name": "CI / check", "run": 7, "job": 70}]
        with self.gh():
            with mock.patch.object(act, "evaluate", return_value=self.verdict("ci-red", {"failed": failed, "over": False})):
                self.assertEqual(act.rerun_failed(1)[0], 3)
            with mock.patch.object(act, "evaluate", return_value=self.verdict("ci-red", {"failed": failed, "over": True})):
                self.assertEqual((act.rerun_failed(1)[0], act.rerun_failed(1)[0]), (0, 3))
        self.assertEqual(self.calls, [["api", "-X", "POST", "repos/o/r/actions/runs/7/rerun-failed-jobs"]])

    def test_the_other_actions_name_what_they_change(self):
        lib.save(1, {"go_at": ago(days=1)})
        cancelled = pull(checks=[check(conclusion="CANCELLED")])
        cases = [("ci-dispatch", {"workflow": "ci.yml", "ref": "feat/x"}, ["POST", "repos/o/r/actions/workflows/ci.yml/dispatches", "-f", "ref=feat/x"]),
                 ("ci-rerun", {}, ["POST", "repos/o/r/actions/runs/7/rerun"]),
                 ("retarget", {"base": "main"}, ["PATCH", "repos/o/r/pulls/1", "-f", "base=main"]),
                 ("update-branch", {}, ["PUT", "repos/o/r/pulls/1/update-branch", "-f", f"expected_head_sha={H}"])]
        for name, data, wanted in cases:
            self.calls = []
            with self.subTest(name), self.gh(), mock.patch.object(act, "evaluate", return_value=self.verdict(name, data, pr=cancelled)):
                self.assertEqual(act.apply(1)[0], 0)
                self.assertEqual(self.calls, [["api", "-X", *wanted]])


class State(WithState):
    def go(self, f=None, **kw):
        a = {"pr": 1, "no_merge": None, "worktree": None, "context": None, "other_author": False, "take_over": False, **kw}
        with mock.patch.object(st, "read_facts", return_value=f or facts(comments=CLEAN, state={"go_at": None})):
            s = st.go(Namespace(**a))
        lib.save(1, s)
        return s

    def test_a_second_go_keeps_no_merge(self):
        self.go(no_merge=True)
        self.assertTrue(self.go(worktree=self.tmp.name)["no_merge"])
        self.assertFalse(self.go(no_merge=False)["no_merge"])

    def test_someone_elses_pr_needs_a_word(self):
        f = facts(pr=pull(author={"login": "ann"}), comments=CLEAN, state={"go_at": None})
        with self.assertRaises(st.Refused):
            self.go(f)
        self.go(f, other_author=True)

    def test_another_live_session_keeps_its_pr(self):
        self.go()
        lib.save(1, {**lib.load(1), "owner": "/elsewhere"})
        with self.assertRaises(st.Refused):
            self.go()
        self.go(take_over=True)

    def test_answers(self):
        w = {"question": "q", "at": ago(minutes=1), "head": H, "review": "1:x", "triage_at": ago(minutes=9), "strangers": ["9"]}
        cases = [("merger", "relire", {"accepted_head": H}), ("trier", "rouge", {"red_go": "1:x"}), ("trier", "externe", {"allowed": ["9"]}),
                 ("ignorer", "externe", {"handled": ["9"]}), ("trier", "points", {"decided_at": w["triage_at"]}), ("sans-ci", "sans-ci", {"no_ci": True})]
        for choice, kind, wanted in cases:
            with self.subTest(choice=choice, kind=kind):
                lib.save(1, {"go_at": ago(days=1), "waiting": {**w, "kind": kind, "choices": [choice]}})
                s = st.answer(Namespace(pr=1, choice=choice))
                self.assertEqual({k: s[k] for k in wanted}, wanted)
                self.assertIsNone(s["waiting"])
        lib.save(1, {"go_at": ago(days=1), "waiting": {**w, "kind": "rouge", "choices": ["trier", "moi"]}})
        with self.assertRaises(st.Refused):
            st.answer(Namespace(pr=1, choice="merger"))
        self.assertEqual(st.answer(Namespace(pr=1, choice="moi"))["waiting"]["kind"], "moi")

    def test_one_agent_at_a_time_and_fixes_are_counted(self):
        lib.save(1, {"go_at": ago(days=1)})
        s = st.agent(Namespace(pr=1, role="fixer", job=["CI / check"]))
        self.assertEqual(s["attempts"], {"CI / check": 1})
        lib.save(1, s)
        with self.assertRaises(st.Refused):
            st.agent(Namespace(pr=1, role="fixer", job=["CI / check"]))

    def test_stop_takes_the_go_back(self):
        self.go()
        with mock.patch.object(st.lib, "followed", return_value=[1]):
            st.stop(Namespace(prs=[]))
        self.assertNotIn("go_at", lib.load(1))


class Triaged(WithState):
    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name)
        env = {**triaged.ENV, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        self.git = lambda *a: subprocess.run(["git", *a], cwd=root / "w", env=env, check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "init", "-q", "--bare", str(root / "remote")], check=True, env=env)
        subprocess.run(["git", "init", "-q", "-b", "feat/x", str(root / "w")], check=True, env=env)
        self.git("remote", "add", "origin", str(root / "remote"))
        self.tree = root / "w"
        self.start = self.commit("a")
        self.git("push", "-q", "origin", "feat/x")
        agent = {"role": "triager", "started_at": ago(minutes=30), "head": self.start, "given": {"review": "1:x", "remarks": ["9"], "threads": ["T1:5"]}}
        lib.save(1, {"go_at": ago(days=1), "worktree": str(self.tree), "agent": agent})
        self.comments = [review(), triage(id=2, at=ago(minutes=5))]
        for target, value in (("api", {"head": {"ref": "feat/x"}}),):
            p = mock.patch.object(lib, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(lib, "pages", side_effect=lambda _: self.comments)
        p.start()
        self.addCleanup(p.stop)

    def commit(self, text):
        (self.tree / "f.py").write_text(text)
        self.git("add", "f.py")
        self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")

    def test_records_what_was_answered_and_pushed(self):
        left = self.commit("b")
        self.git("push", "-q", "origin", "feat/x")
        self.assertEqual(triaged.close(1)[0], 0)
        s = lib.load(1)
        self.assertEqual(s["reads"], {"review": "1:x", "segments": [[self.start, left]]})
        self.assertEqual((s["handled"], s["triages"]), (["1:x", "9", "T1:5"], 1))
        self.assertNotIn("agent", s)

    def test_refuses_what_is_left_behind(self):
        (self.tree / "f.py").write_text("sale")
        self.assertEqual(triaged.close(1)[1]["uncommitted"], ["M f.py"])
        self.commit("local")
        code, result = triaged.close(1)
        self.assertEqual((code, len(result["unpushed"])), (3, 1))
        self.assertIn("agent", lib.load(1))

    def test_refuses_a_triage_that_answered_nothing(self):
        self.comments = [review(), triage(id=2, at=ago(hours=2))]
        self.assertEqual(triaged.close(1)[0], 3)

    def test_a_push_answering_only_a_remark_stays_unread(self):
        s = lib.load(1)
        s["agent"]["given"]["review"] = None
        lib.save(1, s)
        self.commit("b")
        self.git("push", "-q", "origin", "feat/x")
        self.assertEqual(triaged.close(1)[0], 0)
        self.assertNotIn("reads", lib.load(1))


class Watch(WithState):
    def setUp(self):
        super().setUp()
        lib.save(1, {"go_at": ago(days=1), "owner": lib.session(), "parent": {"number": 5, "head": P1, "branch": "p"}})
        lib.save(2, {"go_at": ago(days=1), "owner": lib.session(), "done": {"state": "MERGED"}})
        lib.save(3, {"go_at": ago(days=1), "owner": "/elsewhere"})

    def test_watches_its_own_live_prs_and_their_parents(self):
        self.assertEqual(watch.watched(), [1, 5])

    def wait(self, prints, **kw):
        lib.write_json(lib.session_file("baseline"), {"1": {"checks": "running"}, "5": {"checks": "green"}})
        with mock.patch.object(watch, "fingerprint", side_effect=prints):
            return watch.wait(sleep=lambda _: None, **kw)

    def test_wakes_on_a_change_not_on_github_computing(self):
        still = {"checks": "running", "mergeable": "UNKNOWN"}
        code, text = self.wait([still, {"checks": "green"}, {"checks": "failed"}, {"checks": "green"}])
        self.assertEqual((code, text), (0, "PR 1 : CI running → failed"))

    def test_never_stays_silent(self):
        self.assertIn("injoignable", self.wait(lib.GhError("timeout"))[1])
        clock = iter([0, watch.LONGEST + 1])
        same = [{"checks": "running"}, {"checks": "green"}]
        self.assertIn("deux heures", self.wait(same, clock=lambda: next(clock))[1])
        lib.save(1, {**lib.load(1), "wake_at": "2020-01-01T00:00:00Z"})
        self.assertIn("échéance", self.wait(same)[1])

    def test_a_new_watcher_retires_the_old_one(self):
        def replaced(n):
            lib.write_json(lib.session_file("watcher"), {"token": "autre"})
            return {"checks": "running" if n == 1 else "green"}
        self.assertIn("remplacé", self.wait(replaced)[1])


class WithoutGraphql(WithState):
    """GitHub as a Claude Code cloud session serves it: no GraphQL, the REST API and a route for the threads."""

    def setUp(self):
        super().setUp()
        for cached in (rest.viewer, rest.repository):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)
        self.pr = {"number": 1, "title": "feat: x", "state": "open", "draft": False, "merged_at": None, "merge_commit_sha": P1,
                   "mergeable": True, "mergeable_state": "clean", "user": {"login": "me"}, "labels": [{"name": "Claude"}], "review_comments": 0,
                   "base": {"ref": "main", "repo": {"full_name": "o/r"}}, "head": {"ref": "feat/x", "sha": H, "repo": {"full_name": "o/r"}}}
        self.runs = [{"id": 70, "name": "check", "status": "completed", "conclusion": "success", "check_suite": {"id": 9}}]
        self.statuses, self.comments, self.reviews, self.inline, self.threads = [], [], [], [], []

    def answer(self, args, stdin=None):
        if args[1] == "graphql":
            raise lib.GhError("gh: GitHub GraphQL is not available from Claude Code sessions; use the REST API (HTTP 403)")
        path = args[-1].split("?")[0].removeprefix("repos/o/r").strip("/")
        found = {"user": {"login": "me"}, "": {"default_branch": "main", "permissions": {"admin": False, "push": True, "pull": True}}, "pulls/1": self.pr,
                 "issues/1/comments": self.comments, "pulls/1/reviews": self.reviews, "pulls/1/comments": self.inline, "pulls/1/ccr/review_threads": self.threads,
                 f"commits/{H}/check-runs": {"total_count": len(self.runs), "check_runs": self.runs}, f"commits/{H}/status": {"statuses": self.statuses},
                 "actions/runs": {"workflow_runs": [{"id": 7, "check_suite_id": 9, "name": "CI", "path": ".github/workflows/ci.yml"}]}}
        return json.dumps(found[path])

    def header(self):
        with mock.patch.object(lib, "gh", self.answer):
            return ev.header(1)

    def test_a_clean_pr_reads_the_same_and_merges(self):
        pr = self.header()
        wanted = pull(permission="WRITE", labels={"nodes": [{"name": "Claude"}]}, mergedAt=None)
        self.assertEqual({k: pr[k] for k in wanted}, wanted)
        self.assertEqual(ev.decide(facts(pr=pr, comments=CLEAN))[0], "merge")

    def test_what_holds_a_merge_is_seen(self):
        for change, wanted in [({"mergeable": False, "mergeable_state": "dirty"}, "conflict"), ({"mergeable_state": "behind"}, "update-branch"),
                               ({"draft": True}, "wait"), ({"mergeable": None, "mergeable_state": "unknown"}, "wait"),
                               ({"state": "closed", "merged_at": ago(hours=1)}, "done")]:
            with self.subTest(change):
                before, self.pr = self.pr, {**self.pr, **change}
                self.assertEqual(ev.decide(facts(pr=self.header(), comments=CLEAN))[0], wanted)
                self.pr = before

    def test_checks_and_statuses_both_count(self):
        self.statuses = [{"context": "deploy", "state": "failure"}]
        pr = self.header()
        self.assertEqual((lib.checks_state(pr["checks"]), [c["name"] for c in lib.failed_checks(pr["checks"])]), ("failed", ["deploy"]))
        self.statuses, self.runs[0] = [], {**self.runs[0], "status": "in_progress", "conclusion": None}
        self.assertEqual(lib.checks_state(self.header()["checks"]), "running")

    def test_an_open_thread_holds_the_merge_with_its_last_author(self):
        self.pr["review_comments"] = 3
        self.inline = [{"id": i, "in_reply_to_id": r, "author_association": who, "user": {"login": "x", "type": "User"}} for i, r, who in ((1, None, "OWNER"), (2, 1, "NONE"), (3, None, "OWNER"))]
        self.threads = [{"resolved": False, "path": "a.py", "comment_ids": [1, 2]}, {"resolved": True, "path": "b.py", "comment_ids": [3]}]
        read = facts(pr=self.header(), comments=CLEAN)["read"]
        self.assertEqual((read["threads"], read["strangers"], read["threads_cut"]), (["1:2"], ["1:2"], False))
        self.threads.pop()
        self.assertTrue(facts(pr=self.header(), comments=CLEAN)["read"]["threads_cut"], "a thread the route did not return")

    def test_a_merge_from_a_fork_is_told(self):
        self.pr["head"]["repo"] = None
        self.assertTrue(self.header()["isCrossRepository"])

    def test_another_refusal_is_not_hidden(self):
        with mock.patch.object(lib, "gh", side_effect=lib.GhError("gh: Bad credentials (HTTP 401)")), self.assertRaises(lib.GhError):
            ev.header(1)


class Library(WithState):
    def test_a_list_is_read_to_its_last_page(self):
        served = {1: list(range(100)), 2: list(range(100, 130))}
        with mock.patch.object(lib, "gh", lambda args: json.dumps(served[int(args[-1].rsplit("=", 1)[1])])):
            self.assertEqual(len(lib.pages("issues/1/comments")), 130)

    def test_profile(self):
        keys, notes = lib.parse_profile("---\nci_workflow: ci.yml\nreview_label: 'Claude'\n---\n## Worktree\nyarn\n")
        self.assertEqual((keys, notes), ({"ci_workflow": "ci.yml", "review_label": "Claude"}, "## Worktree\nyarn"))
        self.assertEqual(lib.parse_profile("")[0], {})

    def test_the_chosen_account_replaces_the_ambient_token(self):
        lib.write_json(lib.folder() / "repo.json", {"account": "moi"})
        lib.gh_env.cache_clear()
        self.addCleanup(lib.gh_env.cache_clear)
        with mock.patch.dict(os.environ, {"GH_TOKEN": "autre"}), mock.patch.object(lib.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="jeton\n")) as run:
            self.assertEqual(lib.gh_env()["GH_TOKEN"], "jeton")
            self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])

    def test_repo_from_an_ssh_alias(self):
        with mock.patch.dict(os.environ, {"BABYSIT_REPO": ""}), mock.patch.object(lib.subprocess, "run", return_value=mock.Mock(stdout="git@github-perso:o/r.git\n")):
            lib.repo.cache_clear()
            self.assertEqual(lib.repo(), "o/r")


if __name__ == "__main__":
    unittest.main()
