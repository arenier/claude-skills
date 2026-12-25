#!/usr/bin/env python3
"""Post the routine's review comment as a bot, after a last dedup check.

    python3 post-auto.py <PR#> <workdir>

Only a routine uses this. It posts as a bot, never as a person: the review must be
recognisable as automatic at a glance. The token is, in this order:
  - the review app's own, minted here, when REVIEW_APP_ID and REVIEW_APP_PRIVATE_KEY_B64
    are set (apptoken.py). If it cannot be minted nothing is posted, exit 12: falling back
    to the ambient token would change who signs;
  - else the ambient GITHUB_TOKEN / GH_TOKEN.
It never falls back to `gh`, whose credentials are a person's.

Before posting it re-runs dedup.py: another run may have commented while the review was
being written. It refuses when:
  - the dedup decision is now SKIP (nothing is posted, exit 10);
  - the comment does not end with `<!-- pr-review-auto: SHA -->` at the SHA that was
    reviewed (pr.json), or the PR head has moved since (the review is stale).

It also refuses an ambient token that is not an installation token (`ghs_…`): a user-to-server
(`ghu_…`) or personal token (`ghp_…`, `github_pat_…`) would sign the review as a person,
and so would the `proxy-injected` placeholder of a cloud session.
Exit code 11; `PR_REVIEW_ALLOW_USER_TOKEN=1` lifts it, for a manual test or when the owner of the
routine accepts to sign the review: it is theirs to set, never the run's.

It posts one comment and nothing else: no review, no merge, no label.
"""
import os
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from apptoken import AppTokenError, configured, mint  # noqa: E402
from dedup import decide  # noqa: E402
from ghapi import api, token  # noqa: E402

import json  # noqa: E402


def main():
    number, workdir = sys.argv[1], Path(sys.argv[2])
    if not configured() and not token():
        sys.exit("refus : ni app de review (REVIEW_APP_ID, REVIEW_APP_PRIVATE_KEY_B64), ni GITHUB_TOKEN / GH_TOKEN. La review doit être postée par un bot, jamais par une personne.")
    if not configured() and not token().startswith("ghs_") and os.environ.get("PR_REVIEW_ALLOW_USER_TOKEN") != "1":
        print("refus : le token ambiant n'est pas un token d'installation (ghs_…) : la review serait signée par une personne. "
              "Rien n'est posté, et aucun autre canal d'écriture n'est à tenter.", file=sys.stderr)
        sys.exit(11)
    body = (workdir / "comment.md").read_text()
    reviewed = json.loads((workdir / "pr.json").read_text())["headRefOid"]
    last = [line for line in body.splitlines() if line.strip()][-1]
    m = re.fullmatch(r"<!-- pr-review-auto: ([0-9a-f]{7,40}) -->", last.strip())
    if not m or m.group(1) != reviewed:
        sys.exit(f"refus : le commentaire doit finir par `<!-- pr-review-auto: {reviewed} -->` (render.py --routine).")

    result = decide(number)
    if result["sha"] != reviewed:
        sys.exit(f"refus : la PR a avancé ({reviewed[:12]} → {result['sha'][:12]}), cette review est périmée. Relancer collect.sh.")
    if result["decision"] == "SKIP":
        print(f"SKIP {result['reason']} : rien n'est posté.")
        sys.exit(10)

    try:
        bearer = mint() if configured() else token()
    except AppTokenError as e:
        print(f"refus : pas de token pour l'app de review ({e}). Rien n'est posté, et aucun autre canal d'écriture n'est à tenter.", file=sys.stderr)
        sys.exit(12)
    posted = api(f"repos/{{owner}}/{{repo}}/issues/{number}/comments", method="POST", data={"body": body}, transport="token", bearer=bearer)
    login = posted["user"]["login"]
    print(f"auteur={login}")
    if not login.endswith("[bot]"):
        print(f"⚠️ commentaire posté sous `{login}`, pas sous une identité de bot : à signaler dans le rapport.", file=sys.stderr)
    print(f"url={posted['html_url']}")


if __name__ == "__main__":
    main()
