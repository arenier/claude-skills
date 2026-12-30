#!/usr/bin/env python3
"""Squash-merge one PR, after checking everything again on the one head it merges.

    python3 merge.py <PR#>

The only place of the skill that merges. evaluate.py must answer `merge` on a fresh read: go given,
not `no-merge`, base is the default branch, every check green, reviewed, triaged, no open thread. GitHub then refuses
the merge if the head moved since (--match-head-commit). The commit takes the PR's title. The branch
is left to the repo's own setting: deleting it here could close a PR stacked on it.

Exit: 0 merged · 1 GitHub refused or could not be read · 2 usage · 3 a condition does not hold.
"""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib  # noqa: E402
from evaluate import blockers, evaluate  # noqa: E402
from lib import GhError  # noqa: E402

CAN_MERGE = {"ADMIN", "MAINTAIN", "WRITE"}


def merge(number):
    f, e = evaluate(number)
    pr = f["pr"]
    if pr["state"] != "OPEN":
        return 3, {"merged": pr["state"] == "MERGED", "why": e["why"]}
    if e["action"] != "merge":
        return 3, {"merged": False, "why": e["why"], "missing": [text for _, text in blockers(f)]}
    if pr["permission"] not in CAN_MERGE:
        return 3, {"merged": False, "why": f"le compte {pr['viewer']} ne peut pas merger ici : state.py account <compte>"}
    head = pr["headRefOid"]
    lib.gh(["pr", "merge", str(number), "-R", lib.repo(), "--squash", "--match-head-commit", head, "--subject", f"{pr['title']} (#{number})"])
    after = json.loads(lib.gh(["pr", "view", str(number), "-R", lib.repo(), "--json", "state,mergeCommit"]))
    if after["state"] != "MERGED":
        return 1, {"merged": False, "why": f"demande acceptée mais PR à l'état {after['state']} (file de merge ?) : relire au prochain passage"}
    commit = (after.get("mergeCommit") or {}).get("oid")
    lib.save(number, {**lib.load(number), "done": {"state": "MERGED", "commit": commit}})
    return 0, {"merged": True, "head": head, "commit": commit}


def main():
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        print("usage : merge.py <PR#>", file=sys.stderr)
        sys.exit(2)
    try:
        code, result = merge(int(sys.argv[1]))
    except GhError as e:
        code, result = 1, {"merged": False, "why": str(e)}
    print(json.dumps({"pr": int(sys.argv[1]), **result}, ensure_ascii=False))
    sys.exit(code)


if __name__ == "__main__":
    main()
