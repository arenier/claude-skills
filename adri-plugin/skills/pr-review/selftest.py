#!/usr/bin/env python3
"""Checks of the review app's token and of post-auto.py, against a local fake of the GitHub API.

    python3 selftest.py

Needs `openssl`; touches neither the network nor the user's credentials. The key is generated
for the run, and the fake server verifies the JWT's signature with its public half.
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
SHA = "a" * 40
SHA256 = "a" * 64  # the commit names of a repository created with --object-format=sha256
MINTED = "ghs_minted"


def unb64url(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class FakeGitHub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_call(self):
        length = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(length)) if length else None
        bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
        path = self.path.split("?")[0]
        self.server.calls.append((self.command, path, bearer, data))
        if path == "/repos/o/r/pulls/7":
            return self.answer(200, {"head": {"sha": self.server.sha}, "state": "open", "labels": [{"name": "claude"}]})
        if path == "/repos/o/r/issues/7/comments" and self.command == "GET":
            return self.answer(200, self.server.posted)
        if path == "/repos/o/r/issues/7/comments":
            login = "review-app[bot]" if bearer == MINTED else "ambient[bot]"
            return self.answer(201, {"user": {"login": login}, "html_url": "http://comment"})
        if path == "/repos/o/r/installation":
            return self.answer(200, {"id": 42})
        if path == "/app/installations/42/access_tokens":
            if self.server.refuse_mint:
                return self.answer(403, {"message": "not enabled for this session"})
            return self.answer(201, {"token": MINTED})
        return self.answer(404, {"message": "unexpected call"})

    do_GET = do_POST = handle_call


class PostAuto(unittest.TestCase):
    sha = SHA

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        root = Path(cls.dir.name)
        cls.key, cls.public = root / "key.pem", root / "public.pem"
        subprocess.run(["openssl", "genrsa", "-out", cls.key, "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", cls.key, "-pubout", "-out", cls.public], check=True, capture_output=True)
        cls.key_b64 = base64.b64encode(cls.key.read_bytes()).decode()
        (root / "comment.md").write_text(f"**Review**\n\n<!-- pr-review-auto: {cls.sha} -->\n")
        (root / "pr.json").write_text(json.dumps({"headRefOid": cls.sha}))

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), FakeGitHub)
        self.server.calls, self.server.refuse_mint = [], False
        self.server.sha, self.server.posted = self.sha, []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, **env):
        return subprocess.run(
            [sys.executable, HERE / "post-auto.py", "7", self.dir.name], capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "PR_REVIEW_TRANSPORT": "token", "CCR_TRIGGER_REPO": "o/r", "NO_PROXY": "127.0.0.1",
                 "GITHUB_API_URL": f"http://127.0.0.1:{self.server.server_port}", "GITHUB_TOKEN": "proxy-injected", **env})

    def app(self, **over):
        return {"REVIEW_APP_ID": "123", "REVIEW_APP_PRIVATE_KEY_B64": self.key_b64, **over}

    def comments(self):
        return [c for c in self.server.calls if c[0] == "POST" and c[1].endswith("/comments")]

    def test_the_comment_is_posted_with_the_app_token_though_the_ambient_one_is_a_placeholder(self):
        r = self.post(**self.app())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("auteur=review-app[bot]", r.stdout)
        self.assertEqual([c[2] for c in self.comments()], [MINTED])

    def test_the_minted_token_is_limited_to_the_repository_and_to_pull_requests(self):
        self.post(**self.app())
        mint = next(c for c in self.server.calls if c[1].endswith("/access_tokens"))
        self.assertEqual(mint[3], {"repositories": ["r"], "permissions": {"pull_requests": "write"}})

    def test_the_jwt_is_signed_by_the_key_and_within_githubs_ten_minutes(self):
        self.post(**self.app())
        jwt = next(c for c in self.server.calls if c[1].endswith("/installation"))[2]
        signed, _, signature = jwt.rpartition(".")
        sig = Path(self.dir.name) / "sig"
        sig.write_bytes(unb64url(signature))
        check = subprocess.run(["openssl", "dgst", "-sha256", "-verify", self.public, "-signature", sig], input=signed.encode(), capture_output=True)
        self.assertEqual(check.returncode, 0, check.stdout)
        header, claims = (json.loads(unb64url(part)) for part in signed.split("."))
        self.assertEqual(header["alg"], "RS256")
        self.assertEqual(claims["iss"], "123")
        self.assertLessEqual(claims["exp"] - claims["iat"], 600)
        self.assertLess(claims["iat"], time.time())

    def test_a_refused_exchange_posts_nothing_and_never_falls_back_to_the_ambient_token(self):
        self.server.refuse_mint = True
        r = self.post(**self.app(GITHUB_TOKEN="ghs_ambient"))
        self.assertEqual(r.returncode, 12)
        self.assertIn("403", r.stderr)
        self.assertEqual(self.comments(), [])

    def test_an_unusable_key_posts_nothing_and_is_never_printed(self):
        for bad in ("bm90IGEga2V5", "%%%"):
            r = self.post(**self.app(REVIEW_APP_PRIVATE_KEY_B64=bad))
            self.assertEqual(r.returncode, 12, r.stderr)
            self.assertNotIn(bad, r.stdout + r.stderr)
            self.assertEqual(self.comments(), [])

    def test_half_a_configuration_is_refused(self):
        r = self.post(REVIEW_APP_ID="123")
        self.assertEqual(r.returncode, 12)
        self.assertIn("REVIEW_APP_PRIVATE_KEY_B64", r.stderr)
        self.assertEqual(self.comments(), [])

    def test_without_an_app_the_placeholder_is_refused(self):
        r = self.post()
        self.assertEqual(r.returncode, 11)
        self.assertEqual(self.comments(), [])

    def test_without_an_app_an_installation_token_still_posts(self):
        r = self.post(GITHUB_TOKEN="ghs_ambient")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c[2] for c in self.comments()], ["ghs_ambient"])

    def test_a_review_already_posted_at_this_commit_is_not_posted_twice(self):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.server.posted = [{"created_at": now, "body": f"<!-- pr-review-auto: {self.sha} -->"}]
        r = self.post(GITHUB_TOKEN="ghs_ambient")
        self.assertEqual(r.returncode, 10, r.stdout + r.stderr)
        self.assertEqual(self.comments(), [])


class PostAutoOnASha256Repository(PostAuto):
    sha = SHA256


if __name__ == "__main__":
    unittest.main()
