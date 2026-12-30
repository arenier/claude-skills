#!/usr/bin/env python3
"""Do the mechanical action evaluate.py calls for, and record it. Never merges: that is merge.py.

    python3 act.py <PR#>...          the action evaluate.py gives now, when a script can do it
    python3 act.py rerun <PR#>       re-run the failed jobs of a finished run, once per head: the
                                     session read the log and judged that the machine failed, not the code

The PR is read again first: an action that is no longer the right one is not done.
Exit: 0 done · 1 GitHub refused or could not be read · 2 usage · 3 not a scripted action now.
"""
import json
import sys
from pathlib import Path
from urllib.parse import quote

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib  # noqa: E402
from evaluate import REVIEW_DELAY, evaluate  # noqa: E402
from lib import GhError, iso, same  # noqa: E402


def update(number, **fields):
    lib.save(number, {**lib.load(number), **fields})


def rerun(number, runs, head, failed_only):
    for run in sorted(runs):
        lib.send("POST", f"actions/runs/{run}/{'rerun-failed-jobs' if failed_only else 'rerun'}")
    update(number, reran_head=head)


def apply(number):
    if not lib.load(number).get("go_at"):
        return 3, "pas de go : rien n'est fait"
    f, e = evaluate(number)
    pr, data = f["pr"], e["data"]
    head = pr["headRefOid"]
    if e["action"] == "request-review":
        if data["present"]:
            lib.send("DELETE", f"issues/{number}/labels/{quote(data['label'], safe='')}")
        lib.send("POST", f"issues/{number}/labels", **{"labels[]": data["label"]})
        rereviews = lib.load(number).get("rereviews", 0) + (1 if data.get("rereview") else 0)
        update(number, requested_at=iso(lib.now()), request_attempts=data["attempt"], rereviews=rereviews,
               wake_at=iso(lib.now() + REVIEW_DELAY))
    elif e["action"] == "ci-dispatch":
        lib.send("POST", f"actions/workflows/{data['workflow']}/dispatches", ref=data["ref"])
    elif e["action"] == "ci-rerun":
        runs = {lib.workflow_run(c).get("databaseId") for c in pr["checks"] if lib.check_state(c) == "cancelled"} - {None}
        if not runs:
            return 3, "CI annulée hors de GitHub Actions : à relancer à la main"
        rerun(number, runs, head, failed_only=False)
    elif e["action"] == "retarget":
        lib.send("PATCH", f"pulls/{number}", base=data["base"])
    elif e["action"] == "update-branch":
        lib.send("PUT", f"pulls/{number}/update-branch", expected_head_sha=head)
    else:
        return 3, f"{e['action']} : {e['why']}"
    return 0, f"{e['action']} : {e['why']}"


def rerun_failed(number):
    if not lib.load(number).get("go_at"):
        return 3, "pas de go : rien n'est fait"
    f, e = evaluate(number)
    if e["action"] != "ci-red" or not e["data"]["over"]:
        return 3, f"pas de run rouge terminé ({e['action']} : {e['why']})"
    if same(lib.load(number).get("reran_head"), f["pr"]["headRefOid"]):
        return 3, "déjà relancée sur cette tête : c'est le code, ou un test instable à diagnostiquer"
    runs = {j["run"] for j in e["data"]["failed"]} - {None}
    if not runs:
        return 3, "le check rouge ne vient pas de GitHub Actions : à relancer à la main"
    rerun(number, runs, f["pr"]["headRefOid"], failed_only=True)
    return 0, "jobs rouges relancés"


def main():
    args = sys.argv[1:]
    action = rerun_failed if args[:1] == ["rerun"] else apply
    numbers = args[1:] if action is rerun_failed else args
    if not numbers or not all(a.isdigit() for a in numbers):
        print("usage : act.py <PR#>... | act.py rerun <PR#>", file=sys.stderr)
        sys.exit(2)
    worst = 0
    for n in numbers:
        try:
            code, text = action(int(n))
        except GhError as e:
            code, text = 1, str(e)
        print(json.dumps({"pr": int(n), "done": code == 0, "what": text}, ensure_ascii=False))
        worst = max(worst, code)
    sys.exit(worst)


if __name__ == "__main__":
    main()
