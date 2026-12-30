#!/usr/bin/env python3
"""How many lines of code of a PR nobody read since its latest review. Imported by evaluate.py.

A review reads one head; the triager reads what it pushes in answer (`reads` in the state). Whatever
else moved the head was read by nobody. What is compared is the PR's OWN diff before and after
(`compare/<base>...<sha>`): a base merged in, or a rebase, that leaves that diff as it was counts
for nothing, while what a conflict resolution changed in it does count.

Tests, documentation and lockfiles do not count. Markdown a model runs (a skill, an agent, a rule,
CLAUDE.md) does. An edited line counts twice, removed then added, as in `git diff --numstat`.
"""
import re
from collections import Counter

from lib import GhError

LIMIT = 20
MAX_FILES = 300  # the compare API stops there without saying so

LOCK = re.compile(r"(^|/)([^/]*\.lock(\.\w+)?|[^/]*-lock\.(json|ya?ml)|npm-shrinkwrap\.json|bun\.lockb|go\.sum)$")
TEST = re.compile(r"(^|/)(tests?|__tests__|__snapshots__|specs?|e2e|fixtures|evals)/|[._-](test|spec|stories|e2e)\.[^/]+$"
                  r"|(^|/)(test_[^/]*|selftest)\.[^/]+$|\.snap$")
DOC = re.compile(r"\.(md|mdx|rst|adoc)$", re.I)
PROMPT = re.compile(r"(^|/)((CLAUDE|AGENTS|SKILL)\.md$|(skills|agents|\.claude/(rules|commands))/(?!(.*/)?README\.md$).*\.md$)")


def is_code(path):
    if PROMPT.search(path):
        return not re.search(r"(^|/)evals/", path)
    return not (LOCK.search(path) or TEST.search(path) or DOC.search(path))


def changed_lines(files):
    """Every changed line of code of a diff, with its file and its sign; None when a patch is missing."""
    out = Counter()
    for f in files:
        if not is_code(f["filename"]):
            continue
        if f.get("changes") and "patch" not in f:
            return None
        out.update((f["filename"], line[0], line[1:].strip()) for line in f.get("patch", "").splitlines()
                   if line[:1] in ("+", "-") and line[1:].strip())
    return out


def between(before, after):
    """Unread lines between two versions of the PR's own diff, or None when it cannot be told."""
    if max(len(before["files"]), len(after["files"])) >= MAX_FILES:
        return None
    old, new = changed_lines(before["files"]), changed_lines(after["files"])
    if old is None or new is None:
        return None
    count = sum((new - old).values())
    # Once the starting point moved, a line that left the diff may simply have landed with the base.
    return count + (sum((old - new).values()) if before["base"] == after["base"] else 0)


def gaps(reviewed, head, segments):
    """The [from, to] stretches nobody read, between the reviewed sha, the triager's own pushes and the head."""
    out, at = [], reviewed
    for start, end in segments:
        out.append((at, start))
        at = end
    return [(a, b) for a, b in out + [(at, head)] if a != b and not a.startswith(b) and not b.startswith(a)]


def measure(own_diff, reviewed, head, segments):
    """own_diff(sha) -> {base, files}; raises a 404 when GitHub no longer has the sha."""
    total = 0
    for a, b in gaps(reviewed, head, segments):
        try:
            n = between(own_diff(a), own_diff(b))
        except GhError as e:
            if not e.missing:
                raise
            n = None  # a head a force-push replaced: nothing to compare with
        if n is None:
            return None
        total += n
    return total
