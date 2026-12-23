"""An installation token of the review's own GitHub App, minted when the routine posts.

A cloud session no longer carries a usable token: `GITHUB_TOKEN` reads `proxy-injected`,
and what goes through the GitHub proxy is signed as the person who owns the routine. With
these two variables in the routine's environment, the review is signed `<app>[bot]`:

    REVIEW_APP_ID                 the app's ID (or client ID)
    REVIEW_APP_PRIVATE_KEY_B64    its private key: the .pem file, in base64, on one line

The token lasts one hour, and is limited to the reviewed repository and to
`pull_requests: write`. Nothing here prints the key, the JWT or the token.
"""
import base64
import binascii
import json
import os
import subprocess
import tempfile
import time

from ghapi import GitHubError, api, repo

ID, KEY = "REVIEW_APP_ID", "REVIEW_APP_PRIVATE_KEY_B64"


class AppTokenError(RuntimeError):
    pass


def configured():
    """True as soon as one variable is set: half a configuration is an error, not an absence."""
    return bool(os.environ.get(ID) or os.environ.get(KEY))


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _sign(message, pem):
    # The standard library has no RSA. mkstemp files are readable by their owner only.
    with tempfile.NamedTemporaryFile(suffix=".pem") as key:
        key.write(pem)
        key.flush()
        try:
            r = subprocess.run(["openssl", "dgst", "-sha256", "-sign", key.name], input=message, capture_output=True)
        except FileNotFoundError:
            raise AppTokenError("openssl est introuvable") from None
    if r.returncode != 0:
        raise AppTokenError(f"{KEY} n'est pas une clé privée utilisable")
    return r.stdout


def _jwt():
    missing = [name for name in (ID, KEY) if not os.environ.get(name)]
    if missing:
        raise AppTokenError(f"{missing[0]} manque dans l'environnement")
    try:
        pem = base64.b64decode("".join(os.environ[KEY].split()), validate=True)
    except (binascii.Error, ValueError):
        raise AppTokenError(f"{KEY} n'est pas du base64") from None
    now = int(time.time())
    # Issued a minute ago, against clock drift; GitHub refuses more than ten minutes.
    claims = {"iat": now - 60, "exp": now + 480, "iss": os.environ[ID].strip()}
    signed = ".".join(_b64url(json.dumps(part).encode()) for part in ({"alg": "RS256", "typ": "JWT"}, claims))
    return f"{signed}.{_b64url(_sign(signed.encode(), pem))}"


def mint():
    """A token that can comment on the pull requests of the reviewed repository, and no more."""
    jwt = _jwt()
    try:
        installation = api("repos/{owner}/{repo}/installation", transport="token", bearer=jwt)["id"]
        return api(f"app/installations/{installation}/access_tokens", method="POST", transport="token", bearer=jwt,
                   data={"repositories": [repo()[1]], "permissions": {"pull_requests": "write"}})["token"]
    except GitHubError as e:
        raise AppTokenError(str(e)) from None
