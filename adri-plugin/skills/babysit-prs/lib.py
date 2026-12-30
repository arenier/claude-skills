#!/usr/bin/env python3
"""What the babysit scripts share: the `gh` runner, the state files, the repo's profile, and the
reading of comments and checks.

State lives in ~/.claude/babysit-prs/<owner>__<repo>/ (or under BABYSIT_CACHE), outside the plugin's
copy, so an update of the plugin keeps it. It only holds what GitHub cannot say.
"""
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PROFILE = ".claude/babysit-prs.md"
DEFAULT_LABEL = "claude"


class GhError(RuntimeError):
    @property
    def missing(self):
        return "HTTP 404" in str(self) or "Could not resolve" in str(self)


# ---- repository, account, gh ---------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def repo():
    """owner/name, from BABYSIT_REPO, else the origin of the current checkout (SSH aliases included)."""
    slug = os.environ.get("BABYSIT_REPO", "")
    if not slug:
        url = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True).stdout.strip()
        m = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
        slug = f"{m.group(1)}/{m.group(2)}" if m else ""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", slug):
        sys.exit("dépôt introuvable : lancer depuis un checkout du dépôt, ou poser BABYSIT_REPO=owner/repo")
    return slug


def folder():
    base = os.environ.get("BABYSIT_CACHE") or Path.home() / ".claude" / "babysit-prs"
    return Path(base) / repo().replace("/", "__")


@functools.lru_cache(maxsize=1)
def gh_env():
    """The environment `gh` runs in: with the account chosen for this repo, when one was.

    A shell function that picks the account is not seen from here: without this, a script would act
    under whichever account `gh` holds as active.
    """
    env = dict(os.environ)
    login = read_json(folder() / "repo.json").get("account")
    if login:
        bare = {k: v for k, v in env.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")}
        r = subprocess.run(["gh", "auth", "token", "-u", login], capture_output=True, text=True, env=bare)
        if r.returncode != 0:
            raise GhError(f"aucun token gh pour le compte {login} : gh auth login")
        env = {**bare, "GH_TOKEN": r.stdout.strip()}
    return env


def gh(args, stdin=None):
    r = subprocess.run(["gh", *args], capture_output=True, text=True, input=stdin, env=gh_env())
    if r.returncode != 0:
        lines = (r.stderr or r.stdout).strip().splitlines()
        raise GhError(lines[0] if lines else f"gh {args[0]} : code {r.returncode}")
    return r.stdout


def api(endpoint):
    return json.loads(gh(["api", f"repos/{repo()}/{endpoint}".rstrip("/")]))


def pages(endpoint):
    """Every item of a list. Page by page: behind a proxy, `gh api --paginate` can stop after the first."""
    out, page = [], 1
    while True:
        items = api(f"{endpoint}{'&' if '?' in endpoint else '?'}per_page=100&page={page}")
        out += items
        if len(items) < 100:
            return out
        page += 1


def send(method, endpoint, **fields):
    """Write through the REST API: `gh pr` needs GraphQL, which a cloud session refuses."""
    return gh(["api", "-X", method, f"repos/{repo()}/{endpoint}", *(a for k, v in fields.items() for a in ("-f", f"{k}={v}"))])


# ---- state ---------------------------------------------------------------------------------------

def now():
    return datetime.now(timezone.utc)


def iso(moment):
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}


def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def load(number):
    return read_json(folder() / f"{int(number)}.json")


def save(number, state):
    write_json(folder() / f"{int(number)}.json", {k: v for k, v in state.items() if v is not None})


def session():
    """The worktree the babysitting session runs in: what tells its PRs from another session's."""
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return r.stdout.strip() or os.getcwd()


def session_file(kind):
    return folder() / f"{kind}-{hashlib.sha1(session().encode()).hexdigest()[:8]}.json"


def followed():
    """Numbers of the PRs this session was given and that are not finished."""
    out = []
    for path in folder().glob("*.json") if folder().is_dir() else []:
        if path.stem.isdigit():
            state = read_json(path)
            if state.get("owner") == session() and state.get("go_at") and not state.get("done"):
                out.append(int(path.stem))
    return sorted(out)


# ---- the repo's profile --------------------------------------------------------------------------

def parse_profile(text):
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", text or "", re.S)
    keys = dict(re.findall(r"^(\w+)\s*:\s*(.+?)\s*$", m.group(1), re.M)) if m else {}
    return {k: v.strip("'\"") for k, v in keys.items()}, (m.group(2) if m else text or "").strip()


def read_profile(default_branch):
    """The profile, read on the default branch: a PR must not rewrite what decides of its merge."""
    try:
        text = gh(["api", "-H", "Accept: application/vnd.github.raw", f"repos/{repo()}/contents/{PROFILE}?ref={default_branch}"])
    except GhError as e:
        if not e.missing:
            raise
        text = ""
    keys, notes = parse_profile(text)
    label = keys.get("review_label", DEFAULT_LABEL)
    try:
        label = api(f"labels/{label}")["name"]  # as the repo spells it
    except GhError as e:
        if not e.missing:
            raise
        label = None
    return {"ci": keys.get("ci"), "ci_workflow": keys.get("ci_workflow"), "review_label": label, "notes": notes}


# ---- comments ------------------------------------------------------------------------------------

SHA = r"[0-9a-f]{7,64}"
AUTO_MARK = re.compile(rf"<!-- pr-review-auto: ({SHA}) -->")
REVIEW_MARK = "<!-- pr-review -->"
REVIEW_HEAD = re.compile(r"^\*\*Review\*\* · (🔴|🟡|🟢)", re.M)
TRIAGE_MARK = "<!-- pr-review-triage -->"
TRIAGE_TABLE = re.compile(r"^\| Point \|", re.M)
TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}


def same(a, b):
    return bool(a and b) and min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def kind(comment):
    """review, triage, bot or human.

    The user, the review routine and this session's agents often share one account: a comment is read
    by what it is. Only someone the repo trusts, or a GitHub App, can write a review or a triage: what
    a stranger copies stays a human comment, which holds the merge.
    """
    body = comment.get("body") or ""
    bot = (comment.get("user") or {}).get("type") == "Bot"
    trusted = comment.get("author_association") in TRUSTED
    if (trusted or bot) and REVIEW_HEAD.search(body) and (AUTO_MARK.search(body) or REVIEW_MARK in body):
        return "review"
    if trusted and (body.startswith(TRIAGE_MARK) or TRIAGE_TABLE.search(body)):
        return "triage"
    return "bot" if bot else "human"


def findings(body):
    """The bullets of a review's 🔴 🟠 🟡 💬 blocks, as (severity, text). ✍️ remarks are not findings."""
    out, section = [], None
    for line in body.splitlines():
        if "<summary>" in line:
            m = re.search("🔴|🟠|🟡|💬", line)
            section = m.group(0) if m else None
        elif "</details>" in line:
            section = None
        elif section and line.startswith("- "):
            own = re.match("- (🔴|🟠|🟡|💬|✍️)", line)
            if not own or own.group(1) != "✍️":
                out.append((own.group(1) if own else section, line[2:].strip()))
    return out


def open_rows(body):
    """The rows of a triage table whose last cell is still ⏳ (in progress) or 🙋 (a human decides)."""
    rows = [re.split(r"(?<!\\)\|", line.strip())[1:-1] for line in body.splitlines() if line.startswith("|")]
    return [" — ".join(c.strip() for c in (r[0], r[-1])) for r in rows if r and re.match(r"\s*(⏳|🙋)", r[-1])]


def review_of(comment):
    """A review comment. `post.sh` rewrites its comment in place: without a sha, its date tells two apart."""
    body, at = comment["body"], comment["updated_at"]
    mark = AUTO_MARK.search(body)
    sha = mark.group(1) if mark else None
    return {"key": f"{comment['id']}:{sha or at}", "at": at, "sha": sha,
            "verdict": REVIEW_HEAD.search(body).group(1), "findings": findings(body)}


# ---- checks --------------------------------------------------------------------------------------

def check_state(c):
    if c["__typename"] == "StatusContext":
        return {"SUCCESS": "green", "PENDING": "running", "EXPECTED": "running"}.get(c["state"], "failed")
    if c["status"] != "COMPLETED":
        return "running"
    if c["conclusion"] == "CANCELLED":
        return "cancelled"
    return "green" if c["conclusion"] in ("SUCCESS", "NEUTRAL", "SKIPPED") else "failed"


def workflow_run(c):
    return (c.get("checkSuite") or {}).get("workflowRun") or {}


def check_name(c):
    if c["__typename"] == "StatusContext":
        return c["context"]
    workflow = (workflow_run(c).get("workflow") or {}).get("name")
    return f"{workflow} / {c['name']}" if workflow else c["name"]


def fold(states):
    """One state for a set of checks: failing = a job failed while others still run."""
    if "failed" in states:
        return "failing" if "running" in states else "failed"
    for s in ("running", "cancelled"):
        if s in states:
            return s
    return "green" if states else "none"


def checks_state(contexts):
    """A check cancelled beside another of the same name (a newer run replaced it) does not count."""
    by_name = {}
    for c in contexts:
        by_name.setdefault(check_name(c), []).append(check_state(c))
    states = []
    for group in by_name.values():
        states += [s for s in group if s != "cancelled"] or group
    return fold(states)


def failed_checks(contexts):
    return [{"name": check_name(c), "run": workflow_run(c).get("databaseId"), "job": c.get("databaseId")}
            for c in contexts if check_state(c) == "failed"]
