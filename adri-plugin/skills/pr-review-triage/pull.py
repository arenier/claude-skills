#!/usr/bin/env python3
"""Write pr.json and checks.txt through the REST API, for a session that refuses GraphQL.

    python3 pull.py <PR#> <workdir>

A Claude Code cloud session serves `gh api` but neither `gh pr view` nor `gh pr checks`. collect.sh
calls this when the first one fails; the files have the shape it would have written.
"""
import json
import subprocess
import sys
from pathlib import Path


def api(endpoint):
    r = subprocess.run(["gh", "api", f"repos/{{owner}}/{{repo}}/{endpoint}"], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"erreur : {r.stderr.strip().splitlines()[0] if r.stderr.strip() else endpoint}")
    return json.loads(r.stdout)


def pages(endpoint):
    out, page = [], 1
    while True:
        items = api(f"{endpoint}?per_page=100&page={page}")
        out += items
        if len(items) < 100:
            return out
        page += 1


def view(pr, commits):
    """reviewDecision has no REST equivalent; the formal reviews themselves are listed by sources.py."""
    return {
        "number": pr["number"], "title": pr["title"], "url": pr["html_url"], "state": "MERGED" if pr["merged_at"] else pr["state"].upper(),
        "isDraft": pr["draft"], "reviewDecision": None, "headRefName": pr["head"]["ref"], "headRefOid": pr["head"]["sha"],
        "commits": [{"oid": c["sha"], "committedDate": c["commit"]["committer"]["date"]} for c in commits],
    }


def checks(runs, statuses):
    rows = [(c["name"], c["conclusion"] or c["status"], c["html_url"]) for c in runs]
    rows += [(s["context"], s["state"], s["target_url"]) for s in statuses]
    return "\n".join("\t".join(cell or "" for cell in row) for row in rows)


def main():
    if len(sys.argv) != 3:
        print("usage : pull.py <PR#> <workdir>", file=sys.stderr)
        sys.exit(2)
    number, workdir = sys.argv[1], Path(sys.argv[2])
    pr = api(f"pulls/{number}")
    head = pr["head"]["sha"]
    (workdir / "pr.json").write_text(json.dumps(view(pr, pages(f"pulls/{number}/commits"))))
    runs = api(f"commits/{head}/check-runs?per_page=100")["check_runs"]
    (workdir / "checks.txt").write_text(checks(runs, api(f"commits/{head}/status?per_page=100")["statuses"]) + "\n")


if __name__ == "__main__":
    main()
