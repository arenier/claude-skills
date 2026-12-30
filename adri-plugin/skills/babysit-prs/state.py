#!/usr/bin/env python3
"""Record what the session decides. The only way it writes the state: never by hand.

    state.py account <login>                 the gh account every script uses on this repo
    state.py go <PR#> [--no-merge | --merge] [--worktree PATH] [--context PATH]... [--other-author] [--take-over]
                                             the user gave their go; run again to change a value:
                                             what is not named stays as it was
    state.py agent <PR#> triager|reviewer|fixer [--job NAME]...     before launching it
    state.py agent-done <PR#>                at a fixer's or a reviewer's report (a triager: triaged.py)
    state.py ask <PR#> "<question>"          a question evaluate.py did not ask itself
    state.py answer <PR#> <choice>           the user's answer, one of the choices of the question
    state.py stop [PR#...]                   stop following these PRs, or all of this session's
    state.py show <PR#>

Exit: 0 done · 1 GitHub could not be read · 2 usage · 3 refused, nothing written.
"""
import argparse
import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import lib  # noqa: E402
from evaluate import AGENT_TTL, read_facts  # noqa: E402
from lib import GhError, iso, parse  # noqa: E402


class Refused(Exception):
    pass


def account(a):
    known = subprocess.run(["gh", "auth", "token", "-u", a.login], capture_output=True, text=True)
    if known.returncode != 0:
        raise Refused(f"gh ne connaît pas le compte {a.login} : gh auth login")
    lib.write_json(lib.folder() / "repo.json", {"account": a.login})
    return {"account": a.login}


def go(a):
    s, now = lib.load(a.pr), lib.now()
    if s.get("owner") and s["owner"] != lib.session() and not s.get("done") and not a.take_over \
            and s.get("seen_at") and now - parse(s["seen_at"]) < timedelta(hours=3):
        raise Refused(f"une autre session suit cette PR ({s['owner']}) : --take-over pour la reprendre")
    if not s.get("go_at"):
        f = read_facts(a.pr, s, now=now)
        if f["pr"]["state"] != "OPEN":
            raise Refused("la PR n'est pas ouverte")
        author = f["pr"]["author"]["login"]
        if author != f["pr"]["viewer"] and not a.other_author:
            raise Refused(f"PR de {author} : --other-author une fois que l'utilisateur l'a confirmé")
        s["handled"] = f["read"]["handled"]
        s["go_at"] = iso(now)
    s.pop("done", None)
    s.update(owner=lib.session(), seen_at=iso(now))
    if a.no_merge is not None:
        s["no_merge"] = a.no_merge
    if a.worktree:
        s["worktree"] = str(Path(a.worktree).resolve())
    if a.context:
        s["context"] = sorted({*(s.get("context") or []), *(str(Path(c).resolve()) for c in a.context)})
    return s


def agent(a):
    s, now = given(a.pr), lib.now()
    running = s.get("agent")
    if running and now - parse(running["started_at"]) < AGENT_TTL:
        raise Refused(f"un agent {running['role']} travaille déjà sur cette PR")
    s["agent"] = {"role": a.role, "started_at": iso(now), "head": (s.get("head_seen") or {}).get("sha")}
    if a.role == "fixer":
        if not a.job:
            raise Refused("--job requis : le nom du job rouge, « conflit » ou « pre-push »")
        tries = dict(s.get("attempts") or {})
        for job in a.job:
            tries[job] = tries.get(job, 0) + 1
        s["attempts"] = tries
    if a.role == "triager":
        todo = s.get("todo") or {}
        if "remarks" not in todo:
            raise Refused("rien à trier : lancer evaluate.py d'abord")
        s["agent"]["given"] = todo
    if a.role == "reviewer":
        # The third and last way to get a review: evaluate.py asks the user if it does not come either.
        s.update(requested_at=iso(now), request_attempts=3)
        s["rereviews"] = s.get("rereviews", 0) + (1 if (s.get("todo") or {}).get("rereview") else 0)
    return s


def agent_done(a):
    s = given(a.pr)
    if (s.get("agent") or {}).get("role") == "triager":
        raise Refused("un triage se clôt par triaged.py, qui vérifie ce qu'il a laissé")
    s["agent"] = None
    return s


def ask(a):
    s = given(a.pr)
    s["waiting"] = {"kind": "autre", "question": a.question, "choices": ["fait"], "at": iso(lib.now()), "head": (s.get("head_seen") or {}).get("sha")}
    return s


def answer(a):
    s = given(a.pr)
    w = s.get("waiting")
    if not w:
        raise Refused("aucune question en attente sur cette PR")
    if a.choice not in w["choices"]:
        raise Refused(f"réponses possibles : {', '.join(w['choices'])}")
    s["waiting"] = None
    if a.choice == "merger":
        s["accepted_head"] = w["head"]
    elif a.choice == "relire":
        s.update(reread_head=w["head"], requested_at=None, request_attempts=0)
    elif a.choice == "sans-ci":
        s["no_ci"] = True
    elif a.choice == "reessayer":
        s["attempts"] = {}
    elif a.choice == "ignorer":
        s["handled"] = sorted({*(s.get("handled") or []), *w["strangers"]})
    elif a.choice == "moi":
        # Theirs to fix: nothing more is asked until the head moves or a new review lands, then it is reviewed again.
        s["handled"] = sorted({*(s.get("handled") or []), w["review"]})
        s["waiting"] = {**w, "kind": "moi", "question": "tu t'occupes de la review 🔴", "choices": ["fait"], "at": iso(lib.now())}
    elif a.choice == "trier":
        if w["kind"] == "rouge":
            s["red_go"] = w["review"]
        elif w["kind"] == "externe":
            s["allowed"] = sorted({*(s.get("allowed") or []), *w["strangers"]})
        elif w["kind"] == "points":
            s["decided_at"] = w["triage_at"]
        elif w["kind"] == "triages":
            s["triages"] = 0
    return s


def given(number):
    s = lib.load(number)
    if not s.get("go_at"):
        raise Refused("pas de go pour cette PR : state.py go d'abord")
    return s


def stop(a):
    for n in a.prs or lib.followed():
        s = lib.load(n)
        if s:
            lib.save(n, {**s, "go_at": None, "owner": None, "agent": None, "waiting": None})
    lib.write_json(lib.session_file("watcher"), {"token": None})
    return {"stopped": True}


def main():
    p = argparse.ArgumentParser(prog="state.py", description="Écrit ce que la session décide.")
    sub = p.add_subparsers(dest="verb", required=True)
    sub.add_parser("account").add_argument("login")
    g = sub.add_parser("go")
    g.add_argument("pr", type=int)
    g.add_argument("--worktree")
    g.add_argument("--context", action="append")
    mode = g.add_mutually_exclusive_group()
    mode.add_argument("--no-merge", dest="no_merge", action="store_true", default=None)
    mode.add_argument("--merge", dest="no_merge", action="store_false")
    for flag in ("--other-author", "--take-over"):
        g.add_argument(flag, action="store_true")
    ag = sub.add_parser("agent")
    ag.add_argument("pr", type=int)
    ag.add_argument("role", choices=["triager", "reviewer", "fixer"])
    ag.add_argument("--job", action="append")
    for verb in ("agent-done", "show"):
        sub.add_parser(verb).add_argument("pr", type=int)
    q = sub.add_parser("ask")
    q.add_argument("pr", type=int)
    q.add_argument("question")
    an = sub.add_parser("answer")
    an.add_argument("pr", type=int)
    an.add_argument("choice")
    sub.add_parser("stop").add_argument("prs", type=int, nargs="*")
    a = p.parse_args()
    verbs = {"go": go, "agent": agent, "agent-done": agent_done, "ask": ask, "answer": answer}
    try:
        if a.verb in verbs:
            result = verbs[a.verb](a)
            lib.save(a.pr, result)
        else:
            result = {"account": account, "stop": stop, "show": lambda x: lib.load(x.pr)}[a.verb](a)
    except Refused as e:
        print(f"refusé : {e}", file=sys.stderr)
        sys.exit(3)
    except GhError as e:
        print(f"GitHub illisible : {e}", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({k: v for k, v in result.items() if v is not None}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
