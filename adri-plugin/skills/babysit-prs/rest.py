#!/usr/bin/env python3
"""The PR read without GraphQL, in the shape of evaluate.py's query. Imported by evaluate.py.

A Claude Code cloud session refuses GraphQL. It serves the REST API, which has everything but the
state of the review threads, and a route of its own for those (`pulls/<n>/ccr/review_threads`).
"""
import functools
import json

import lib

REFUSED = "GraphQL is not available"  # what such a session answers
PERMISSIONS = {"admin": "ADMIN", "maintain": "MAINTAIN", "push": "WRITE", "triage": "TRIAGE", "pull": "READ"}
MERGEABLE = {True: "MERGEABLE", False: "CONFLICTING", None: "UNKNOWN"}


@functools.lru_cache(maxsize=1)
def viewer():
    return json.loads(lib.gh(["api", "user"]))["login"]


@functools.lru_cache(maxsize=1)
def repository():
    return lib.api("")


def check_runs(head):
    runs = {r["check_suite_id"]: r for r in lib.api(f"actions/runs?per_page=100&head_sha={head}")["workflow_runs"]}
    found = lib.api(f"commits/{head}/check-runs?per_page=100")
    out = []
    for c in found["check_runs"]:
        run = runs.get(c["check_suite"]["id"])
        workflow = run and {"databaseId": run["id"], "workflow": {
            "name": run["name"], "resourcePath": f"/{lib.repo()}/actions/workflows/{run['path'].split('@')[0].rsplit('/', 1)[-1]}"}}
        out.append({"__typename": "CheckRun", "name": c["name"], "databaseId": c["id"], "status": c["status"].upper(),
                    "conclusion": (c["conclusion"] or "").upper() or None, "checkSuite": {"workflowRun": workflow}})
    return out, found["total_count"] > len(out)


def statuses(head):
    return [{"__typename": "StatusContext", "context": s["context"], "state": s["state"].upper()}
            for s in lib.api(f"commits/{head}/status?per_page=100")["statuses"]]


def threads(number):
    """The review threads. The route only names their comments: who wrote the last one is read apart.

    A comment it names that the PR no longer lists reads as a stranger's: it holds the merge.
    """
    said = {c["id"]: c for c in lib.pages(f"pulls/{number}/comments")}
    nodes = []
    for t in lib.api(f"pulls/{number}/ccr/review_threads"):
        ids = t["comment_ids"]
        last = said.get(ids[-1], {})
        author = last.get("user") or {}
        nodes.append({"id": str(ids[0]), "isResolved": t["resolved"], "path": t["path"], "comments": {"totalCount": len(ids), "nodes": [
            {"databaseId": ids[-1], "authorAssociation": last.get("author_association", "NONE"),
             "author": {"__typename": author.get("type"), "login": author.get("login")}}]}})
    started = sum(1 for c in said.values() if not c.get("in_reply_to_id"))
    return {"totalCount": max(started, len(nodes)), "nodes": nodes}


def last(items, at):
    return {"totalCount": len(items), "nodes": [{"updatedAt": items[-1][at]}] if items else []}


def header(number):
    p = lib.api(f"pulls/{number}")
    head, origin = p["head"]["sha"], p["head"]["repo"] or {}
    checks, cut = check_runs(head)
    return {
        "number": p["number"], "title": p["title"], "state": "MERGED" if p["merged_at"] else p["state"].upper(), "isDraft": p["draft"],
        "isCrossRepository": origin.get("full_name") != p["base"]["repo"]["full_name"],
        "baseRefName": p["base"]["ref"], "headRefName": p["head"]["ref"], "headRefOid": head,
        "mergeable": MERGEABLE[p["mergeable"]], "mergeStateStatus": p["mergeable_state"].upper(), "mergedAt": p["merged_at"],
        "mergeCommit": {"oid": p["merge_commit_sha"]} if p["merged_at"] else None,
        "author": {"login": p["user"]["login"]}, "labels": {"nodes": [{"name": x["name"]} for x in p["labels"]]},
        "comments": last(lib.pages(f"issues/{number}/comments"), "updated_at"),
        "reviews": last([r for r in lib.pages(f"pulls/{number}/reviews") if r.get("submitted_at")], "submitted_at"),
        "reviewThreads": threads(number) if p["review_comments"] else {"totalCount": 0, "nodes": []},
        "checks": checks + statuses(head), "checks_cut": cut,
        "default": repository()["default_branch"], "viewer": viewer(),
        "permission": next(name for key, name in PERMISSIONS.items() if repository()["permissions"].get(key)),
    }
