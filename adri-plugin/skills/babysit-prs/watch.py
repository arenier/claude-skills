#!/usr/bin/env python3
"""Wait, without the model, until one of this session's PRs changes; the exit wakes the session.

    python3 watch.py snapshot          start of a pass, before anything is read or done
    python3 watch.py wait              end of a pass, in the background

`snapshot` before the pass acts: what lands during the pass still differs from it, and wakes at once.
`wait` prints what changed and exits; it exits too when evaluate.py set a time to come back
(`wake_at`: a review overdue, an agent gone silent), after 115 minutes, and after ten rounds without
reaching GitHub: a silent watcher wakes nobody. The PRs come from the state, never from the command.
Starting a watcher retires the session's previous one, which exits by itself.

Exit: 0 something to look at · 1 snapshot impossible · 2 usage · 3 nothing to watch.
"""
import sys
import time
import uuid
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib  # noqa: E402
from evaluate import header  # noqa: E402
from lib import GhError, parse  # noqa: E402

EVERY = 60
LONGEST = 115 * 60
LABELS = {"state": "état", "draft": "brouillon", "base": "base", "head": "tête", "mergeable": "mergeable", "status": "merge",
          "checks": "CI", "comments": "commentaires", "reviews": "reviews", "threads": "fils"}


def watched():
    numbers = set(lib.followed())
    for n in list(numbers):
        parent = lib.load(n).get("parent")
        if parent:
            numbers.add(parent["number"])
    return sorted(numbers)


def last(block):
    return f"{block['totalCount']} ({block['nodes'][0]['updatedAt'] if block['nodes'] else '-'})"


def fingerprint(number):
    pr = header(number)
    threads = [t for t in pr["reviewThreads"]["nodes"] if not t["isResolved"]]
    return {
        "state": pr["state"], "draft": pr["isDraft"], "base": pr["baseRefName"], "head": pr["headRefOid"][:9],
        "mergeable": pr["mergeable"], "status": pr["mergeStateStatus"], "checks": lib.checks_state(pr["checks"]),
        "comments": last(pr["comments"]), "reviews": last(pr["reviews"]),
        "threads": f"{len(threads)} ({sum(t['comments']['totalCount'] for t in threads)})",
    }


def changes(before, after):
    """UNKNOWN is GitHub still computing: never a change by itself."""
    return [f"{LABELS[k]} {before.get(k)} → {v}" for k, v in after.items() if before.get(k) != v and v != "UNKNOWN"]


def due(now):
    times = [lib.load(n).get("wake_at") for n in lib.followed()]
    return any(t and parse(t) <= now for t in times)


def wait(sleep=time.sleep, clock=time.monotonic):
    numbers = watched()
    if not numbers:
        return 3, "rien à surveiller"
    path, token = lib.session_file("watcher"), uuid.uuid4().hex
    lib.write_json(path, {"token": token})
    baseline = lib.read_json(lib.session_file("baseline"))
    start, blind = clock(), 0
    while True:
        if lib.read_json(path).get("token") != token:
            return 0, "veilleur remplacé ou arrêté : rien à faire"
        lines, reached = [], False
        for n in numbers:
            try:
                seen = fingerprint(n)
            except GhError as e:
                error = str(e)
                continue
            reached = True
            diff = changes(baseline.setdefault(str(n), seen), seen)
            if diff:
                lines.append(f"PR {n} : {' ; '.join(diff)}")
        if lines:
            return 0, "\n".join(lines)
        if due(lib.now()):
            return 0, "échéance atteinte"
        if clock() - start >= LONGEST:
            return 0, "rien n'a changé depuis deux heures"
        blind = 0 if reached else blind + 1
        if blind >= 10:
            return 0, f"GitHub injoignable depuis {blind} tours : {error}"
        sleep(EVERY)


def main():
    mode = sys.argv[1:]
    if mode == ["snapshot"]:
        try:
            lib.write_json(lib.session_file("baseline"), {str(n): fingerprint(n) for n in watched()})
        except GhError as e:
            print(f"snapshot impossible, le précédent est gardé : {e}", file=sys.stderr)
            sys.exit(1)
    elif mode == ["wait"]:
        code, text = wait()
        print(text)
        sys.exit(code)
    else:
        print("usage : watch.py snapshot | wait", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
