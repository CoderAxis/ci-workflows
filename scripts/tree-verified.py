#!/usr/bin/env python3
"""Decide whether a push to the default branch carries a tree a pull request ALREADY VERIFIED.

WHY THIS EXISTS. Service CI runs on both `pull_request` and `push: main`, and the push run
re-verifies bytes the pull request run already verified. Measured over 24 hours on 2026-11-29/30:
480 of 542 push-to-main runs checked out exactly the tree (`git rev-parse HEAD^{tree}`) of a
pull_request run of the same repository that had already passed. Those 480 runs spent 4,371
job-minutes a day re-verifying identical bytes (Build and test 1,524, Vulnerabilities 1,100,
CodeQL 420, API contract 184, the rest spread over the other gates), on a self-hosted CI host
that sits at 100% CPU.

WHAT IT ANSWERS. `verified=true` when, and only when, all of this holds:

  1. the event is a push to the repository's default branch;
  2. an unexpired artifact named `verified-tree-<tree of this push>` exists in this repository,
     uploaded by a run whose head is this repository (not a fork);
  3. that run is a `pull_request` run whose head is this repository, and it has COMPLETED with
     conclusion `success` (every job in it, advisory ones included);
  4. the artifact holds a GitHub Actions OIDC token, signed by GitHub's issuer, with this
     audience, this repository_id, event_name `pull_request`, a `refs/pull/<n>/merge` ref, the
     run_id of that run, and job_workflow_ref naming service-ci.yaml at refs/tags/v1;
  5. the commit in the token's `sha` claim (the merge commit the run checked out) has exactly
     this push's tree.

Everything else is `false`, and `false` runs every gate, which is the behaviour before this
existed.

WHY A SIGNED TOKEN AND NOT JUST AN ARTIFACT NAME. Any job in any run of the repository can upload
an artifact with any name, and a pull request's author controls the repository's thin ci.yaml,
so they can add a job to it that uploads `verified-tree-<anything>`. The name alone would let one
green run vouch for a different tree. The OIDC token closes that: `job_workflow_ref` names the
workflow file a job is DEFINED in, so only a job defined in service-ci.yaml can obtain one that
names service-ci.yaml (the same claim the platform's AWS roles already condition on, ADR-0110),
and `sha` binds it to the commit that run checked out. A record can therefore vouch only for the
tree of the run it came from, and (3) requires that run to have passed. Code that runs INSIDE a
service-ci job (a repository's own tests) can mint the same token, but only about its own run's
tree, and only a run that then passes is accepted: that is exactly the statement a record makes.

The token is not a credential: its audience is this classifier's own, which no role trusts, and
it expired minutes after it was minted. It is kept as a signed statement, so `exp` is not checked;
`iat` is, against the 7 days the artifact is retained.

FAIL SAFE, ALWAYS. This job's purpose is to SKIP things, so every doubt answers `false`: a missing
record, an API error, a missing permission, an unreachable issuer, an unparseable token, a run
still going after a short wait. A wrong `false` costs one pipeline; a wrong `true` lets a tree
nobody verified build an image. Same asymmetry as docs-only-diff.py and pin-only-diff.py.

Exit code: always 0 once arguments parse; `verified=` on stdout and in $GITHUB_OUTPUT says which.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import http_retry  # noqa: E402

# The record. The PR half (service-ci.yaml's `ci-passed`) writes these; keep the two in step.
# scripts/test_tree_verified.py asserts the workflow uses the same audience and name prefix.
RECORD_PREFIX = "verified-tree-"
RECORD_FILE = "tree-verified.jwt"
AUDIENCE = "coderaxis-ci-workflows-tree-verified"

# Who may vouch. Compared lowercased: GitHub owner and repository names are case-insensitive.
ISSUER = "https://token.actions.githubusercontent.com"
JWKS_URL = ISSUER + "/.well-known/jwks"
SIGNER = "coderaxis/ci-workflows/.github/workflows/service-ci.yaml@refs/tags/v1"

MAX_AGE_SECONDS = 7 * 24 * 3600  # the artifact's retention-days
CLOCK_SKEW_SECONDS = 300
MAX_CANDIDATES = 5  # newest first; a tree re-verified by several runs needs only one
MAX_RECORD_BYTES = 64 * 1024  # a zipped JWT is ~1 KiB; anything near this is not one of ours
MAX_JSON_BYTES = 8 * 1024 * 1024
WAIT_SECONDS = 120  # for a pull_request run whose last job finished seconds before the merge
POLL_SECONDS = 10

SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
B64URL_RE = re.compile(r"[A-Za-z0-9_-]*")
# DER prefix of DigestInfo for SHA-256 (RFC 8017, section 9.2, note 1).
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class Reject(Exception):
    """A reason this record does not vouch for this tree."""


# ---------------------------------------------------------------------------
# RS256, verified with the standard library
# ---------------------------------------------------------------------------

def rsa_sha256_verify(n: int, e: int, message: bytes, signature: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 with SHA-256 (RFC 8017, 8.2.2), by full re-encoding.

    The encoded message is rebuilt from the digest and compared whole, in constant time, rather
    than parsed out of the decrypted signature: parsing is where PKCS#1 v1.5 verifiers have gone
    wrong. Keys under 2048 bits and any exponent but 65537 are refused outright.
    """
    k = (n.bit_length() + 7) // 8
    if n.bit_length() < 2048 or e != 65537 or len(signature) != k:
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    em = pow(s, e, n).to_bytes(k, "big")
    t = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return hmac.compare_digest(em, expected)


def b64url(segment: str) -> bytes:
    if not B64URL_RE.fullmatch(segment):
        raise Reject("the token is not base64url")
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def verify_jwt(token: str, jwks: dict) -> dict:
    """The token's claims, if and only if the issuer's published key signed it."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise Reject("the record is not a JWT")
    try:
        header = json.loads(b64url(parts[0]))
    except ValueError as exc:
        raise Reject(f"unreadable token header: {exc}") from None
    if not isinstance(header, dict) or header.get("alg") != "RS256":
        raise Reject("the token is not RS256")
    kid = header.get("kid")
    keys = [k for k in (jwks.get("keys") or [])
            if isinstance(k, dict) and k.get("kid") == kid and k.get("kty") == "RSA"
            and k.get("use", "sig") == "sig"]
    if len(keys) != 1:
        raise Reject(f"the issuer publishes no signing key {kid!r} (rotated out, or never its key)")
    try:
        n = int.from_bytes(b64url(keys[0]["n"]), "big")
        e = int.from_bytes(b64url(keys[0]["e"]), "big")
    except (KeyError, TypeError):
        raise Reject("the issuer's key is malformed") from None
    signed = f"{parts[0]}.{parts[1]}".encode("ascii")
    if not rsa_sha256_verify(n, e, signed, b64url(parts[2])):
        raise Reject("the token's signature does not verify against the issuer's key")
    try:
        claims = json.loads(b64url(parts[1]))
    except ValueError as exc:
        raise Reject(f"unreadable token claims: {exc}") from None
    if not isinstance(claims, dict):
        raise Reject("the token's claims are not an object")
    return claims


def check_claims(claims: dict, *, repository_id: int, run_id: int, now: float) -> str:
    """The merge commit the token vouches for, once every claim matches this record's story."""
    if claims.get("iss") != ISSUER:
        raise Reject(f"issuer {claims.get('iss')!r} is not GitHub Actions")
    aud = claims.get("aud")
    if AUDIENCE not in (aud if isinstance(aud, list) else [aud]):
        raise Reject(f"audience {aud!r} is not this classifier's")
    if str(claims.get("repository_id")) != str(repository_id):
        raise Reject("the token was minted in another repository")
    if claims.get("event_name") != "pull_request":
        raise Reject(f"the token was minted on {claims.get('event_name')!r}, not pull_request")
    if not re.fullmatch(r"refs/pull/[0-9]+/merge", str(claims.get("ref", ""))):
        raise Reject(f"the token's ref {claims.get('ref')!r} is not a pull request's merge ref")
    if str(claims.get("run_id")) != str(run_id):
        raise Reject("the token was minted in a different run from the one that uploaded it")
    if str(claims.get("job_workflow_ref", "")).lower() != SIGNER:
        raise Reject(f"the token was minted by {claims.get('job_workflow_ref')!r}, "
                     f"not by a job defined in {SIGNER}")
    iat = claims.get("iat")
    if not isinstance(iat, (int, float)) or isinstance(iat, bool):
        raise Reject("the token carries no issue time")
    if iat > now + CLOCK_SKEW_SECONDS or iat < now - MAX_AGE_SECONDS - CLOCK_SKEW_SECONDS:
        raise Reject("the token was issued outside the record's retention window")
    sha = str(claims.get("sha", ""))
    if not SHA_RE.fullmatch(sha):
        raise Reject("the token names no commit")
    return sha


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------

def read_record(blob: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as zf:
            infos = zf.infolist()
            if len(infos) != 1 or infos[0].filename != RECORD_FILE:
                raise Reject(f"the artifact does not hold exactly {RECORD_FILE}")
            if infos[0].file_size > MAX_RECORD_BYTES:
                raise Reject("the record is too large to be a token")
            return zf.read(infos[0]).decode("ascii")
    except (zipfile.BadZipFile, UnicodeDecodeError) as exc:
        raise Reject(f"unreadable record: {exc}") from None


def commit_tree(api, repository: str, sha: str) -> str:
    tree = str(((api.json(f"/repos/{repository}/git/commits/{sha}") or {}).get("tree") or {})
               .get("sha", ""))
    if not SHA_RE.fullmatch(tree):
        raise Reject(f"the API returned no tree for commit {sha}")
    return tree


def vouch(api, artifact: dict, *, tree: str, repository: str, repository_id: int,
          now: float, deadline: float, clock: Callable[[], float],
          sleep: Callable[[float], None]) -> str:
    """The URL of the passing pull_request run behind this record, or Reject."""
    if artifact.get("expired") is not False:
        raise Reject("expired")
    origin = artifact.get("workflow_run") or {}
    if origin.get("repository_id") != repository_id:
        raise Reject("uploaded by a run of another repository")
    if origin.get("head_repository_id") != repository_id:
        raise Reject("uploaded by a run whose head is a fork")
    run_id = origin.get("id")
    if not isinstance(run_id, int) or isinstance(run_id, bool):
        raise Reject("names no run")
    size = artifact.get("size_in_bytes")
    if not isinstance(size, int) or size > MAX_RECORD_BYTES:
        raise Reject("too large to be a record")

    path = f"/repos/{repository}/actions/runs/{run_id}"
    run = api.json(path)
    # The record is the last thing `CI passed` does, and an auto-merge can fire on that check
    # while the run itself is still closing. Wait briefly rather than lose the record.
    while run.get("status") != "completed" and clock() < deadline:
        sleep(POLL_SECONDS)
        run = api.json(path)
    if run.get("event") != "pull_request":
        raise Reject(f"run {run_id} is a {run.get('event')!r} run, not pull_request")
    if (run.get("repository") or {}).get("id") != repository_id:
        raise Reject(f"run {run_id} belongs to another repository")
    if (run.get("head_repository") or {}).get("id") != repository_id:
        raise Reject(f"run {run_id} ran a fork's head")
    if run.get("status") != "completed":
        raise Reject(f"run {run_id} is still {run.get('status')!r}")
    if run.get("conclusion") != "success":
        raise Reject(f"run {run_id} concluded {run.get('conclusion')!r}, not success")

    token = read_record(api.download(f"/repos/{repository}/actions/artifacts/{artifact.get('id')}/zip",
                                     MAX_RECORD_BYTES))
    claims = verify_jwt(token, api.jwks())
    merge_sha = check_claims(claims, repository_id=repository_id, run_id=run_id, now=now)
    recorded = commit_tree(api, repository, merge_sha)
    if recorded != tree:
        raise Reject(f"named tree {tree}, but its run checked out {merge_sha}, whose tree is {recorded}")
    return str(run.get("html_url") or f"run {run_id}")


def decide(*, event_name: str, ref: str, default_branch: str, repository: str,
           repository_id: int, head_sha: str, api, now: float | None = None,
           clock: Callable[[], float] = time.monotonic,
           sleep: Callable[[float], None] = time.sleep,
           wait_seconds: float = WAIT_SECONDS) -> tuple[bool, str]:
    if event_name != "push":
        return False, f"{event_name or 'an unknown event'} is not a push; nothing to reuse"
    if not default_branch or ref != f"refs/heads/{default_branch}":
        return False, f"{ref} is not the default branch"
    if not SHA_RE.fullmatch(head_sha or ""):
        return False, "no head commit"
    now = time.time() if now is None else now

    tree = commit_tree(api, repository, head_sha)
    name = RECORD_PREFIX + tree
    listing = api.json(f"/repos/{repository}/actions/artifacts?"
                       + urllib.parse.urlencode({"name": name, "per_page": 100}))
    candidates = [a for a in (listing.get("artifacts") or [])
                  if isinstance(a, dict) and a.get("name") == name]
    if not candidates:
        return False, f"no pull_request run recorded tree {tree} as verified"
    candidates.sort(key=lambda a: str(a.get("created_at") or ""), reverse=True)

    deadline = clock() + wait_seconds
    reasons = []
    for artifact in candidates[:MAX_CANDIDATES]:
        try:
            url = vouch(api, artifact, tree=tree, repository=repository,
                        repository_id=repository_id, now=now, deadline=deadline,
                        clock=clock, sleep=sleep)
        except Exception as exc:  # noqa: BLE001 - any doubt about one record discards it
            reasons.append(f"record {artifact.get('id')}: {exc}")
            continue
        return True, f"tree {tree} passed pull_request run {url}"
    return False, f"tree {tree}: no record vouches for it ({'; '.join(reasons)})"


# ---------------------------------------------------------------------------
# GitHub, over the network
# ---------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401, ANN001
        return None  # surfaces the 302 as an HTTPError, so the token is never forwarded


class GitHubApi:
    def __init__(self, api_url: str, token: str, jwks_url: str = JWKS_URL) -> None:
        if not api_url.startswith("https://"):
            raise Reject(f"the API URL {api_url!r} is not https")
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.jwks_url = jwks_url
        self._jwks: dict | None = None
        self._no_redirect = urllib.request.build_opener(_NoRedirect).open

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "ci-workflows-tree-verified"}

    @staticmethod
    def _read(resp, limit: int) -> bytes:
        body = resp.read(limit + 1)
        if len(body) > limit:
            raise Reject(f"response larger than {limit} bytes")
        return body

    def json(self, path: str) -> dict:
        url = self.api_url + path
        with http_retry.request(lambda: urllib.request.Request(url, headers=self._headers()),
                                description=f"GET {path}", endpoint=self.api_url) as resp:
            doc = json.loads(self._read(resp, MAX_JSON_BYTES))
        if not isinstance(doc, dict):
            raise Reject(f"GET {path} did not return an object")
        return doc

    def download(self, path: str, limit: int) -> bytes:
        url = self.api_url + path
        try:
            with http_retry.request(lambda: urllib.request.Request(url, headers=self._headers()),
                                    description=f"GET {path}", endpoint=self.api_url,
                                    opener=self._no_redirect) as resp:
                return self._read(resp, limit)
        except urllib.error.HTTPError as exc:
            if exc.code not in (301, 302, 303, 307, 308):
                raise
            location = exc.headers.get("Location", "")
        if not location.startswith("https://"):
            raise Reject("the artifact download did not redirect to https")
        # Signed blob URL: no Authorization header, so the token stays with api.github.com.
        with http_retry.request(lambda: urllib.request.Request(location),
                                description="artifact download",
                                endpoint=urllib.parse.urlsplit(location).netloc) as resp:
            return self._read(resp, limit)

    def jwks(self) -> dict:
        if self._jwks is None:
            with http_retry.request(lambda: urllib.request.Request(
                                        self.jwks_url, headers={"User-Agent": "ci-workflows-tree-verified"}),
                                    description="GET the OIDC issuer's keys",
                                    endpoint=self.jwks_url) as resp:
                self._jwks = json.loads(self._read(resp, MAX_JSON_BYTES))
        return self._jwks


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def emit(github_output: str | None, summary: str | None, verified: bool, reason: str) -> None:
    line = f"verified={'true' if verified else 'false'}"
    print(line)
    print(f"reason: {reason}")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                verdict = ("verification gates skipped: this exact tree already passed"
                           if verified else "every gate runs")
                fh.write(f"### Tree verified by its pull request\n\n{verdict}.\n\n{reason}\n")
        except OSError:
            pass
    # Last, and once: nothing after this line can turn a `false` into a `true`.
    if github_output:
        with open(github_output, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def main(argv: list[str] | None = None, *, decide_fn=decide, api_factory=GitHubApi) -> int:
    env = os.environ
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--event-name", default=env.get("GITHUB_EVENT_NAME", ""))
    ap.add_argument("--event-path", default=env.get("GITHUB_EVENT_PATH", ""))
    ap.add_argument("--ref", default=env.get("GITHUB_REF", ""))
    ap.add_argument("--head-sha", default=env.get("GITHUB_SHA", ""))
    ap.add_argument("--repository", default=env.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--repository-id", default=env.get("GITHUB_REPOSITORY_ID", ""))
    ap.add_argument("--api-url", default=env.get("GITHUB_API_URL", "https://api.github.com"))
    ap.add_argument("--github-output", default=env.get("GITHUB_OUTPUT"))
    ap.add_argument("--step-summary", default=env.get("GITHUB_STEP_SUMMARY"))
    args = ap.parse_args(argv)

    try:
        if args.event_name != "push":
            verified, reason = False, f"{args.event_name or 'an unknown event'} is not a push; nothing to reuse"
        else:
            token = env.get("GH_TOKEN", "")
            if not token:
                raise Reject("no GH_TOKEN")
            if not re.fullmatch(r"[0-9]+", args.repository_id):
                raise Reject("no repository id")
            event = {}
            if args.event_path:
                with open(args.event_path, encoding="utf-8") as fh:
                    event = json.load(fh)
            default_branch = str(((event.get("repository") or {}).get("default_branch")) or "")
            verified, reason = decide_fn(
                event_name=args.event_name, ref=args.ref, default_branch=default_branch,
                repository=args.repository, repository_id=int(args.repository_id),
                head_sha=args.head_sha, api=api_factory(args.api_url, token))
    except Exception as exc:  # noqa: BLE001 - fail safe: any doubt runs every gate
        verified, reason = False, f"could not decide ({type(exc).__name__}: {exc}); running every gate"
    emit(args.github_output, args.step_summary, verified, reason)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
