#!/usr/bin/env python3
"""Close a triage: check what the triager left, then record what it answered and what it pushed.

    python3 triaged.py <PR#>

Refuses (exit 3, nothing written) when the worktree holds uncommitted changes or unpushed commits, or
when a review was to triage and no triage comment was posted since the agent started: a commit pushed
later, by nobody known, would read as code nobody read.

What the triager was given comes from the state (`state.py agent <PR#> triager`). Its push counts as
read: the stretch from the head it started on to the head it left. A commit someone else pushed on top
does not.

Exit: 0 recorded · 1 GitHub or git could not be read · 2 usage · 3 refused.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib  # noqa: E402
from lib import GhError, same  # noqa: E402

# A hook exports GIT_DIR and its kin, which win over the folder: every command would read the wrong repo.
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(worktree, *args, check=True):
    r = subprocess.run(["git", *args], cwd=worktree, capture_output=True, text=True, env=ENV)
    if check and r.returncode != 0:
        raise GhError(f"git {args[0]} : {r.stderr.strip()}")
    return r.stdout.strip() if check else r.returncode == 0


def segments(state, review, start, end):
    """The triager's pushes for this review, its earlier ones included. A new review starts over."""
    reads = state.get("reads") or {}
    kept = reads.get("segments", []) if reads.get("review") == review else []
    return {"review": review, "segments": kept if same(start, end) else [*kept, [start, end]]}


def close(number):
    s = lib.load(number)
    agent = s.get("agent") or {}
    if agent.get("role") != "triager":
        return 3, {"why": "aucun triage en cours sur cette PR"}
    given, tree = agent["given"], s.get("worktree")
    if not tree or not Path(tree).is_dir():
        return 3, {"why": "worktree de la PR inconnu : state.py go <PR#> --worktree <chemin>"}
    pr = lib.api(f"pulls/{number}")
    branch = git(tree, "rev-parse", "--abbrev-ref", "HEAD")
    if branch not in (pr["head"]["ref"], "HEAD"):
        return 3, {"why": f"le worktree est sur {branch}, pas sur {pr['head']['ref']}"}
    git(tree, "fetch", "--quiet", "origin", pr["head"]["ref"])
    dirty = git(tree, "status", "--porcelain", "--untracked-files=no").splitlines()
    unpushed = git(tree, "log", "--format=%h %s", "FETCH_HEAD..HEAD").splitlines()
    if dirty or unpushed:
        return 3, {"why": "le trieur n'a pas fini", "uncommitted": dirty, "unpushed": unpushed}
    comments = lib.pages(f"issues/{number}/comments")
    replied = any(lib.kind(c) == "triage" and c["updated_at"] >= agent["started_at"] for c in comments)
    if (given.get("review") or given.get("resume")) and not replied:
        return 3, {"why": "aucune réponse de triage postée ou mise à jour depuis le départ de l'agent"}
    start, left = agent["head"], git(tree, "rev-parse", "HEAD")
    if not git(tree, "merge-base", "--is-ancestor", start, left, check=False):
        left = start  # the worktree is behind the head the triager started on: it pushed nothing
    latest = max((lib.review_of(c) for c in comments if lib.kind(c) == "review"), key=lambda r: r["at"], default=None)
    review = given.get("review") or (s.get("reads") or {}).get("review") or (latest or {}).get("key")
    # Only the push that answers the review was read against it; an answer to a remark is new code.
    reads = segments(s, review, start, left) if given.get("review") or given.get("resume") else s.get("reads")
    handled = {*(s.get("handled") or []), *given["remarks"], *given["threads"], *([given["review"]] if given.get("review") else [])}
    lib.save(number, {**s, "agent": None, "todo": None, "reads": reads, "handled": sorted(handled), "triages": s.get("triages", 0) + 1})
    untracked = git(tree, "ls-files", "--others", "--exclude-standard").splitlines()
    return 0, {"pushed": not same(start, left), "head": left, "untracked": untracked}


def main():
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        print("usage : triaged.py <PR#>", file=sys.stderr)
        sys.exit(2)
    try:
        code, result = close(int(sys.argv[1]))
    except GhError as e:
        code, result = 1, {"why": str(e)}
    print(json.dumps({"pr": int(sys.argv[1]), "closed": code == 0, **result}, indent=2, ensure_ascii=False))
    sys.exit(code)


if __name__ == "__main__":
    main()
