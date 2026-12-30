#!/usr/bin/env python3
"""One pass: read each PR and say the next action it needs. Writes nothing on GitHub.

    python3 evaluate.py [PR#...]        without a number: every PR this session was given

Prints {repo, account, permission, profile, prs: [{pr, title, action, by, why, data}]}. `by` says who acts:
script (act.py, merge.py), session (judgement, see SKILL.md), user (a question, already recorded in
the state), wait (nothing to do). A PR without a go is only read: no question is recorded for it.

Exit: 0 every PR read · 1 at least one could not be (action "error") · 2 nothing to read.
"""
import json
import sys
from datetime import timedelta
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib  # noqa: E402
import rest  # noqa: E402
import unread  # noqa: E402
from lib import GhError, iso, parse, same  # noqa: E402

QUERY = """query($o:String!,$r:String!,$n:Int!){viewer{login} repository(owner:$o,name:$r){
 defaultBranchRef{name} viewerPermission pullRequest(number:$n){
  number title state isDraft isCrossRepository baseRefName headRefName headRefOid mergeable mergeStateStatus mergedAt
  mergeCommit{oid} author{login} labels(first:50){nodes{name}}
  comments(last:1){totalCount nodes{updatedAt}} reviews(last:1){totalCount nodes{updatedAt}}
  reviewThreads(first:100){totalCount nodes{id isResolved path comments(last:1){totalCount nodes{databaseId authorAssociation author{__typename login}}}}}
  commits(last:1){nodes{commit{statusCheckRollup{contexts(first:100){totalCount nodes{__typename
   ... on CheckRun{name status conclusion databaseId checkSuite{workflowRun{databaseId workflow{name resourcePath}}}}
   ... on StatusContext{context state}}}}}}}}}}"""

AGENT_TTL = timedelta(hours=2)
REVIEW_DELAY = timedelta(minutes=20)
CHECKS_GRACE = timedelta(minutes=1)    # the checks of a head just pushed register one after the other
NO_CI_GRACE = timedelta(minutes=10)
STUCK = timedelta(hours=2)
MAX_TRIAGES = 3
MAX_FIXES = 2

BY = {
    "script": {"retarget", "update-branch", "ci-dispatch", "ci-rerun", "request-review", "merge"},
    "session": {"restack", "conflict", "ci-red", "fresh-review", "triage"},
    "user": {"ask"},
    "wait": {"done", "wait", "ready"},
}


# ---- reading -------------------------------------------------------------------------------------

def header(number):
    owner, name = lib.repo().split("/")
    try:
        out = json.loads(lib.gh(["api", "graphql", "-f", f"query={QUERY}", "-f", f"o={owner}", "-f", f"r={name}", "-F", f"n={number}"]))
    except GhError as e:
        if rest.REFUSED not in str(e):
            raise
        return rest.header(number)
    data = out["data"]
    pr = data["repository"]["pullRequest"]
    pr["default"] = data["repository"]["defaultBranchRef"]["name"]
    pr["permission"] = data["repository"]["viewerPermission"]
    pr["viewer"] = data["viewer"]["login"]
    nodes = pr["commits"]["nodes"]
    rollup = (nodes[0]["commit"]["statusCheckRollup"] if nodes else None) or {"contexts": {"totalCount": 0, "nodes": []}}
    pr["checks"] = rollup["contexts"]["nodes"]
    pr["checks_cut"] = rollup["contexts"]["totalCount"] > len(pr["checks"])
    return pr


def read_parent(pr, state):
    """The PR this one is stacked on, and what of it the branch still carries. None when not stacked."""
    known = state.get("parent")
    if known and pr["baseRefName"] not in (pr["default"], known["branch"]):
        known = None  # retargeted by hand onto another branch
    if pr["baseRefName"] == pr["default"] and not known:
        return None
    if known:
        p = lib.api(f"pulls/{known['number']}")
    else:
        owner = lib.repo().split("/")[0]
        found = lib.api(f"pulls?state=all&head={owner}:{pr['baseRefName']}")
        if not found:
            return {"number": None, "state": "absent", "head": None, "contained": True, "old_base": None}
        p = found[0]
    status = "merged" if p.get("merged_at") else p["state"]
    if status != "merged" and pr["baseRefName"] == pr["default"]:
        return None  # retargeted by hand onto the default branch: no longer stacked
    out = {"number": p["number"], "state": status, "head": p["head"]["sha"], "branch": p["head"]["ref"], "contained": True, "old_base": (known or {}).get("head")}
    if status == "merged":
        mine = {c["sha"] for c in lib.api(f"compare/{pr['default']}...{pr['headRefOid']}")["commits"]}
        out["contained"] = not mine & {c["sha"] for c in lib.pages(f"pulls/{p['number']}/commits")}
        out["old_base"] = out["old_base"] or p["head"]["sha"]
    elif status == "open":
        fork = lib.api(f"compare/{p['head']['sha']}...{pr['headRefOid']}")["merge_base_commit"]["sha"]
        out["contained"] = fork == p["head"]["sha"]
        out["old_base"] = out["old_base"] or fork
    return out


def expected_present(pr, workflow):
    return any((lib.workflow_run(c).get("workflow") or {}).get("resourcePath", "").endswith(f"/{workflow}") for c in pr["checks"])


def read_ci(pr, state, profile, stacked):
    """{state, failed, note?}. States: lib.fold's, plus `undispatched` (a stacked head whose declared CI never ran)."""
    ci = {"state": lib.checks_state(pr["checks"]), "failed": lib.failed_checks(pr["checks"])}
    if pr["checks_cut"]:
        return {**ci, "state": "unreadable"}
    workflow = profile.get("ci_workflow")
    if workflow and not expected_present(pr, workflow) and ci["state"] in ("none", "green", "cancelled"):
        # A dispatched run does not show among the PR's checks: it is read on its own.
        runs = lib.api(f"actions/workflows/{workflow}/runs?head_sha={pr['headRefOid']}")["workflow_runs"]
        run = next((r for r in runs if r["conclusion"] != "cancelled"), None)
        if not run:
            return {**ci, "state": "undispatched" if stacked else "none"}
        if run["status"] != "completed":
            return {**ci, "state": "running"}
        if run["conclusion"] == "success":
            return {**ci, "state": "green"}
        jobs = lib.api(f"actions/runs/{run['id']}/jobs")["jobs"]
        failed = [{"name": j["name"], "run": run["id"], "job": j["id"]} for j in jobs if j["conclusion"] in ("failure", "timed_out")]
        return {"state": "failed", "failed": failed}
    if ci["state"] == "none" and (stacked or state.get("no_ci") or profile.get("ci") == "none"):
        return {**ci, "state": "green", "note": "aucun check sur cette tête"}
    return ci


def read_facts(number, state, profile=None, now=None):
    pr = header(number)
    f = {"pr": pr, "state": state, "now": now or lib.now()}
    f["profile"] = profile or lib.read_profile(pr["default"])
    if pr["state"] != "OPEN":
        return f
    f["comments"] = lib.pages(f"issues/{number}/comments")
    f["reviews"] = lib.pages(f"pulls/{number}/reviews")
    f["parent"] = read_parent(pr, state)
    f["ci"] = read_ci(pr, state, f["profile"], stacked=pr["baseRefName"] != pr["default"])
    f["read"] = read_reviews(f)
    f["unread"] = read_unread(f)
    return f


def read_reviews(f):
    """What was said on the PR, and what of it is still waiting for an answer."""
    state = f["state"]
    handled = set(state.get("handled") or [])
    routine = sorted((lib.review_of(c) for c in f["comments"] if lib.kind(c) == "review"), key=lambda r: r["at"])
    triages = sorted((c for c in f["comments"] if lib.kind(c) == "triage"), key=lambda c: c["updated_at"])
    formal = [r for r in f["reviews"] if r["state"] != "PENDING" and r.get("author_association") in lib.TRUSTED]
    approvals = [{"key": f"r{r['id']}", "at": r["submitted_at"], "sha": r["commit_id"], "verdict": "🟢", "findings": []}
                 for r in formal if r["state"] == "APPROVED"]
    decisions = {}
    for r in formal:
        if r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            decisions[r["user"]["login"]] = r["state"]
    remarks = [{"id": str(c["id"]), "at": c["created_at"], "outside": c.get("author_association") not in lib.TRUSTED}
               for c in f["comments"] if lib.kind(c) == "human"]
    remarks += [{"id": f"r{r['id']}", "at": r["submitted_at"], "outside": r.get("author_association") not in lib.TRUSTED} for r in f["reviews"]
                if (r.get("body") or "").strip() and r["state"] != "PENDING" and (r.get("user") or {}).get("type") != "Bot"]
    if not state.get("go_at") and triages:
        # Answered before this skill was called: not triaged again (state.py go records it).
        last = triages[-1]["updated_at"]
        handled |= {x["id"] for x in remarks if x["at"] <= last} | {r["key"] for r in routine if r["at"] <= last}
    threads = [t for t in f["pr"]["reviewThreads"]["nodes"] if not t["isResolved"]]
    keys, strangers = [], [x["id"] for x in remarks if x["outside"]]
    for t in threads:
        last = t["comments"]["nodes"][-1]
        keys.append(f"{t['id']}:{last['databaseId']}")
        if last["authorAssociation"] not in lib.TRUSTED and (last["author"] or {}).get("__typename") != "Bot":
            strangers.append(keys[-1])
    latest = routine[-1] if routine else None
    rows = lib.open_rows(triages[-1]["body"]) if triages else []
    return {
        "handled": sorted(handled),
        "routine": latest,
        "latest": max(routine + approvals, key=lambda r: r["at"], default=None),
        "remarks": remarks,
        "new_remarks": [x["id"] for x in remarks if x["id"] not in handled],
        "untriaged": bool(latest and latest["findings"] and latest["key"] not in handled),
        "new_threads": [k for k in keys if k not in handled],
        "threads": keys,
        "strangers": [k for k in strangers if k not in handled and k not in (state.get("allowed") or [])],
        "threads_cut": f["pr"]["reviewThreads"]["totalCount"] > len(f["pr"]["reviewThreads"]["nodes"]),
        "triage_at": triages[-1]["updated_at"] if triages else None,
        "unfinished": [r for r in rows if "⏳" in r],
        "undecided": [r for r in rows if "🙋" in r],
        "changes_requested": sorted(who for who, s in decisions.items() if s == "CHANGES_REQUESTED"),
    }


def read_unread(f):
    """Lines of code of the head nobody read; None when it cannot be told, or when no review exists."""
    review, pr, state = f["read"]["latest"], f["pr"], f["state"]
    if same(state.get("accepted_head"), pr["headRefOid"]):
        return 0
    if not review or not review["sha"]:
        return None
    reads = state.get("reads") or {}
    segments = reads.get("segments", []) if reads.get("review") == review["key"] else []
    seen = {}

    def own_diff(sha):
        if sha not in seen:
            c = lib.api(f"compare/{pr['baseRefName']}...{sha}")
            seen[sha] = {"base": c["merge_base_commit"]["sha"], "files": c.get("files") or []}
        return seen[sha]

    return unread.measure(own_diff, review["sha"], pr["headRefOid"], segments)


# ---- merging -------------------------------------------------------------------------------------

def unread_text(f):
    n = f["unread"]
    return "code non relu : écart non mesurable avec la dernière review" if n is None else f"{n} lignes de code non relues ({unread.LIMIT} au plus)"


def blockers(f):
    """Why this PR cannot be merged now, on the one head it was read at. Empty: it can.

    `go` and `structure` are not defects of the PR: it is ready, and waits for someone else.
    """
    pr, state, read = f["pr"], f["state"], f["read"]
    accepted = same(state.get("accepted_head"), pr["headRefOid"])
    parent = f["parent"]
    checks = [
        ("go", not state.get("go_at"), "pas de go"),
        ("go", state.get("no_merge"), "mode no-merge"),
        ("structure", pr["baseRefName"] != pr["default"], f"base {pr['baseRefName']}"),
        ("structure", parent and not parent["contained"], "commits de la parente encore présents"),
        ("pr", pr["isDraft"], "brouillon"),
        ("pr", pr["mergeable"] != "MERGEABLE" or pr["mergeStateStatus"] not in ("CLEAN", "HAS_HOOKS"), f"GitHub : {pr['mergeable']} / {pr['mergeStateStatus']}"),
        ("pr", f["ci"]["state"] != "green", f"CI : {f['ci']['state']}"),
        ("pr", not read["latest"], "aucune review"),
        ("pr", read["latest"] and read["latest"]["verdict"] == "🔴", "dernière review 🔴"),
        ("pr", read["latest"] and (f["unread"] is None or f["unread"] > unread.LIMIT), unread_text(f)),
        ("pr", read["untriaged"] and not accepted, "review non triée"),
        ("pr", (read["unfinished"] or read["undecided"]) and not accepted, "triage avec un point ⏳ ou 🙋"),
        ("pr", read["new_remarks"], "commentaire humain sans réponse"),
        ("pr", read["threads"] or read["threads_cut"], "fil de review ouvert"),
        ("pr", read["changes_requested"], f"changements demandés par {', '.join(read['changes_requested'])}"),
    ]
    return [(group, text) for group, failing, text in checks if failing]


# ---- deciding ------------------------------------------------------------------------------------

def decide(f):
    """(action, why, data, record): the first thing this PR needs, and what the state must keep of it."""
    pr, s, now = f["pr"], f["state"], f["now"]
    head = pr["headRefOid"]
    record = {"wake_at": None}

    def out(action, why, **data):
        if "wake" in data:
            record["wake_at"] = iso(data.pop("wake"))
        return action, why, data, record

    def ask(kind, question, *choices, **data):
        record["waiting"] = {"kind": kind, "question": question, "choices": list(choices), "at": iso(now), "head": head,
                             "review": read["routine"]["key"] if read["routine"] else None, "triage_at": read["triage_at"], "strangers": read["strangers"]}
        return out("ask", question, choices=list(choices), **data)

    if pr["state"] != "OPEN":
        record["done"] = {"state": pr["state"], "commit": (pr.get("mergeCommit") or {}).get("oid")}
        return out("done", "mergée" if pr["state"] == "MERGED" else "fermée")
    read, ci, parent = f["read"], f["ci"], f["parent"]

    if not same((s.get("head_seen") or {}).get("sha"), head):
        record["head_seen"] = {"sha": head, "at": iso(now)}
    seen = parse((record.get("head_seen") or s.get("head_seen"))["at"])

    if s.get("agent"):
        until = parse(s["agent"]["started_at"]) + AGENT_TTL
        if now < until:
            return out("wait", f"agent {s['agent']['role']} au travail", wake=until)
        record["agent"] = None
    if s.get("waiting"):
        w = s["waiting"]
        news = [x["at"] for x in read["remarks"]] + ([read["latest"]["at"]] if read["latest"] else [])
        if same(w["head"], head) and not any(at > w["at"] for at in news):
            return out("wait", f"attend ta réponse : {w['question']}", choices=w["choices"])
        record["waiting"] = None

    # The stack, then the conflicts: both move the head, so nothing else is worth doing before.
    if parent:
        if parent["state"] == "absent":
            return ask("autre", f"base {pr['baseRefName']} sans PR ouverte : que faire de cette PR ?", "fait")
        if parent["state"] == "closed":
            return ask("autre", f"la parente #{parent['number']} a été fermée sans merge : que faire de cette PR ?", "fait")
        if parent["state"] == "merged" and pr["baseRefName"] != pr["default"]:
            return out("retarget", f"parente #{parent['number']} mergée : viser {pr['default']}", base=pr["default"])
        if not parent["contained"]:
            merged = parent["state"] == "merged"
            return out("restack", f"parente #{parent['number']} {'mergée' if merged else 'modifiée'}", old_base=parent["old_base"],
                       new_base=f"origin/{pr['default']}" if merged else parent["head"], branch=pr["headRefName"], lease=f"{pr['headRefName']}:{head}")
        record["parent"] = None if parent["state"] == "merged" else {"number": parent["number"], "head": parent["head"], "branch": parent["branch"]}
    if pr["mergeable"] == "CONFLICTING":
        if (s.get("attempts") or {}).get("conflit", 0) >= MAX_FIXES:
            return ask("echec", "deux résolutions du conflit ont échoué", "reessayer", "fait")
        return out("conflict", f"en conflit avec {pr['baseRefName']}", base=pr["baseRefName"])
    if pr["mergeStateStatus"] == "BEHIND":
        return out("update-branch", f"en retard sur {pr['baseRefName']}")

    reran = same(s.get("reran_head"), head)
    if ci["state"] == "unreadable":
        return ask("autre", "plus de 100 checks sur cette tête : la CI ne peut pas être lue en entier", "fait")
    if ci["state"] == "undispatched":
        return out("ci-dispatch", "la CI ne tourne pas seule sur une branche empilée", workflow=f["profile"]["ci_workflow"], ref=pr["headRefName"])
    if ci["state"] == "none":
        if now - seen < NO_CI_GRACE:
            return out("wait", "aucun check pour l'instant", wake=seen + NO_CI_GRACE)
        return ask("sans-ci", "aucune CI n'a tourné sur cette tête : continuer sans CI ?", "sans-ci", "fait")
    if ci["state"] == "running":
        return out("wait", "CI en cours")
    if ci["state"] == "cancelled":
        if reran:
            return ask("autre", "CI annulée une seconde fois sur cette tête", "fait")
        return out("ci-rerun", "CI annulée : une relance par tête")
    if ci["state"] in ("failing", "failed"):
        tries = s.get("attempts") or {}
        jobs = [{**j, "fixes": tries.get(j["name"], 0)} for j in ci["failed"]]
        if any(j["fixes"] >= MAX_FIXES for j in jobs):
            return ask("echec", "deux corrections ont échoué sur " + ", ".join(j["name"] for j in jobs), "reessayer", "fait", failed=jobs)
        return out("ci-red", "un job a échoué" + (", le run continue" if ci["state"] == "failing" else ""), failed=jobs, reran=reran, over=ci["state"] == "failed")
    if now - seen < CHECKS_GRACE:
        return out("wait", "tête toute récente : laisser les checks s'inscrire", wake=seen + CHECKS_GRACE)
    if pr["isDraft"]:
        return out("wait", "brouillon : à toi de le passer en ready")

    # The review asked for, or the first one.
    asked, tries = s.get("requested_at"), s.get("request_attempts", 0)
    label = f["profile"]["review_label"]

    def request(why, attempt=1, **data):
        if attempt > 2 or not label:
            return out("fresh-review", why if label else f"{why} ; label de review absent du dépôt", **data)
        return out("request-review", why, label=label, attempt=attempt, present=label.lower() in [x["name"].lower() for x in pr["labels"]["nodes"]], **data)

    if asked and not (read["latest"] and read["latest"]["at"] > asked):
        deadline = parse(asked) + REVIEW_DELAY
        if now < deadline:
            return out("wait", "review demandée", wake=deadline)
        if tries >= 3:
            return ask("autre", "aucune review postée, même par un agent neuf", "relire", "fait")
        return request("pas de review 20 min après la demande", attempt=tries + 1)
    if not read["latest"]:
        return request("CI verte, aucune review")

    accepted = same(s.get("accepted_head"), head)
    routine = read["routine"]
    red = routine and routine["verdict"] == "🔴" and read["latest"] is routine
    if red and routine["key"] not in read["handled"] and s.get("red_go") != routine["key"]:
        return ask("rouge", "review 🔴 : je trie et je corrige, ou tu t'en occupes ?", "trier", "moi",
                   blocking=[t for sev, t in routine["findings"] if sev == "🔴"])

    if read["strangers"]:
        return ask("externe", f"{len(read['strangers'])} message(s) de quelqu'un d'extérieur au dépôt : les donner au triage, ou les ignorer ?", "trier", "ignorer",
                   items=read["strangers"])
    untriaged = read["untriaged"] and not accepted
    answered = s.get("decided_at") and s["decided_at"] == read["triage_at"]
    resume = (read["unfinished"] or (read["undecided"] and answered)) and not accepted
    if untriaged or read["new_remarks"] or read["new_threads"] or resume:
        if s.get("triages", 0) >= MAX_TRIAGES:
            choices = ["trier"] + ([] if read["new_remarks"] or read["new_threads"] else ["merger"])
            return ask("triages", f"{MAX_TRIAGES} triages déjà faits et il reste des points : encore un, ou merger en l'état ?", *choices, "fait")
        return out("triage", "à trier" if not resume else "triage à reprendre", head=head, review=routine["key"] if untriaged else None,
                   sha=routine["sha"] if untriaged else None, remarks=read["new_remarks"], threads=read["new_threads"], resume=bool(resume))
    if read["undecided"] and not accepted:
        return ask("points", "points à trancher : " + " ; ".join(read["undecided"]), "trier", "merger")
    if red:
        return request("review 🔴 triée : la faire relire")

    if f["unread"] is None or f["unread"] > unread.LIMIT:
        if s.get("rereviews", 0) and not same(s.get("reread_head"), head):
            return ask("relire", f"{unread_text(f)}, après une re-review déjà faite : merger en l'état, ou relire encore ?", "merger", "relire")
        return request(unread_text(f), rereview=True)

    unasked = [k for k in read["threads"] if k not in (s.get("asked_threads") or [])]
    if unasked:
        record["asked_threads"] = sorted({*(s.get("asked_threads") or []), *unasked})
        return ask("autre", f"{len(unasked)} fil(s) répondu(s) mais encore ouvert(s) : à fermer par leur auteur, ou par toi", "fait", threads=unasked)

    left = blockers(f)
    if not left:
        record["blocked"] = None
        return out("merge", "tout est vert, relu et trié", head=head)
    if all(group != "pr" for group, _ in left):
        return out("ready", "prête à merger (" + ", ".join(text for _, text in left) + ")", head=head)
    text = " ; ".join(t for group, t in left if group == "pr")
    blocked = s.get("blocked") or {}
    if blocked.get("text") != text or not same(blocked.get("head"), head):
        blocked = record["blocked"] = {"text": text, "head": head, "at": iso(now)}
    until = parse(blocked["at"]) + STUCK
    if now >= until:
        record["blocked"] = None
        return ask("autre", f"bloquée depuis deux heures : {text}", "fait")
    return out("wait", text, wake=until)


def who(action):
    return next(by for by, actions in BY.items() if action in actions)


def evaluate(number, profile=None, now=None):
    """Facts and decision for one PR, with the state updated from what was seen."""
    state = lib.load(number)
    f = read_facts(number, state, profile, now)
    action, why, data, record = decide(f)
    if state.get("go_at"):
        if action in ("triage", "fresh-review"):
            record["todo"] = data
        state = {**state, **record, "seen_at": iso(f["now"])}
        lib.save(number, state)
    elif record.get("head_seen"):
        lib.save(number, {**state, "head_seen": record["head_seen"]})
    return f, {"pr": int(number), "title": f["pr"]["title"], "action": action, "by": who(action), "why": why, "data": data}


def main():
    numbers = [int(a) for a in sys.argv[1:]] or lib.followed()
    if not numbers:
        print("aucune PR confiée à cette session : donner des numéros", file=sys.stderr)
        sys.exit(2)
    out, profile, code = {"repo": lib.repo()}, None, 0
    prs = []
    for n in numbers:
        try:
            f, entry = evaluate(n, profile)
            profile = f["profile"]
            out.update(account=f["pr"]["viewer"], permission=f["pr"]["permission"], profile=profile)
            state = lib.load(n)
            if not state.get("go_at"):
                entry.update(go=False, author=f["pr"]["author"]["login"], fork=f["pr"]["isCrossRepository"], branch=f["pr"]["headRefName"], base=f["pr"]["baseRefName"])
            prs.append(entry)
        except GhError as e:
            code = 1
            prs.append({"pr": n, "action": "error", "by": "wait", "why": str(e), "data": {}})
    print(json.dumps({**out, "prs": prs}, indent=2, ensure_ascii=False))
    sys.exit(code)


if __name__ == "__main__":
    main()
