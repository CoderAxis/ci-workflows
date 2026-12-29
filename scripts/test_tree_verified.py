#!/usr/bin/env python3
"""Self-test for the tree-verified fast path: main skips re-verifying a tree its PR verified.

Two halves, like test_docs_only_diff.py and test_pin_only_diff.py.

THE CLASSIFIER, scripts/tree-verified.py, against a fake GitHub API and a real RSA key. One
record is built the way a passing pull_request run builds it, and accepted; then every way a
record can fail to vouch for the tree is applied to it, one at a time, and each must answer
`false`: no record, an API error, a fork, a run that was not a pull_request or did not pass,
an expired record, a token signed by another key or by a job the caller defined, a token
minted in another run or repository, and a record whose NAME claims a tree its run never
checked out. The key is generated here, in pure Python, so nothing secret is stored.

THE WIRING, against service-ci.yaml, by EVALUATING each job's `if:` (scripts/lib/gh_expr.py)
rather than grepping it: every job docs-only or pin-only may skip, less the keep-list, must not
run when the tree is verified and must run otherwise; no job on the keep-list may change its
answer; and the record, the permissions and the needs lists that make a crash fail closed are
held in place.

The bias under test is one-directional. A wrong `false` costs one pipeline; a wrong `true`
lets a tree nobody verified build an image.
"""

from __future__ import annotations

import contextlib
import copy
import functools
import hashlib
import importlib.util
import io
import json
import os
import random
import sys
import tempfile
import urllib.error
import zipfile
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "service-ci.yaml"
sys.path.insert(0, str(REPO / "scripts" / "lib"))
import gh_expr  # noqa: E402

_spec = importlib.util.spec_from_file_location("tree_verified", REPO / "scripts" / "tree-verified.py")
tv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tv)  # type: ignore[union-attr]

FAILURES: list[str] = []


def expect(condition: bool, message: str) -> None:
    if not condition:
        FAILURES.append(message)


# ---------------------------------------------------------------------------
# A real RSA key and real RS256 tokens, with the standard library only
# ---------------------------------------------------------------------------

_RNG = random.Random(20261130)


def _probable_prime(n: int) -> bool:
    for p in (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47):
        if n % p == 0:
            return n == p
    d, r = n - 1, 0
    while d % 2 == 0:
        d //= 2
        r += 1
    for _ in range(24):
        x = pow(_RNG.randrange(2, n - 2), d, n)
        if x in (1, n - 1):
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def _prime(bits: int, e: int) -> int:
    while True:
        c = _RNG.getrandbits(bits) | (3 << (bits - 2)) | 1
        if (c - 1) % e and _probable_prime(c):
            return c


def make_key(bits: int = 2048, e: int = 65537) -> tuple[int, int, int]:
    p, q = _prime(bits // 2, e), _prime(bits // 2, e)
    n = p * q
    return n, e, pow(e, -1, (p - 1) * (q - 1))


def _b64(data: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_b64(i: int) -> str:
    return _b64(i.to_bytes((i.bit_length() + 7) // 8, "big"))


def sign(n: int, d: int, message: bytes) -> bytes:
    k = (n.bit_length() + 7) // 8
    t = tv.SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def make_jwt(key: tuple[int, int, int], claims: dict, kid: str = "gh-1") -> str:
    n, _, d = key
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT", "kid": kid}).encode())
    body = _b64(json.dumps(claims).encode())
    return f"{head}.{body}.{_b64(sign(n, d, f'{head}.{body}'.encode()))}"


def jwks_for(key: tuple[int, int, int], kid: str = "gh-1") -> dict:
    n, e, _ = key
    return {"keys": [{"kty": "RSA", "alg": "RS256", "use": "sig", "kid": kid,
                      "n": _int_b64(n), "e": _int_b64(e)}]}


GITHUB_KEY = make_key()
ATTACKER_KEY = make_key()

# ---------------------------------------------------------------------------
# A fake GitHub
# ---------------------------------------------------------------------------

REPOSITORY = "coderaxis/example-service"
REPO_ID = 4242
FORK_ID = 9999
HEAD = "a" * 40          # the commit pushed to main
TREE = "b" * 40          # its tree
MERGE = "c" * 40         # the merge commit the pull_request run checked out; same tree
OTHER = "e" * 40         # a commit with a different tree
OTHER_TREE = "f" * 40
RUN_ID = 777
ART_ID = 9001
NOW = 1_800_000_000.0


def zipped(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def good_claims(**over) -> dict:
    c = {"iss": tv.ISSUER, "aud": tv.AUDIENCE, "repository": REPOSITORY,
         "repository_id": str(REPO_ID), "event_name": "pull_request",
         "ref": "refs/pull/12/merge", "run_id": str(RUN_ID), "run_attempt": "1",
         "job_workflow_ref": "coderaxis/ci-workflows/.github/workflows/service-ci.yaml@refs/tags/v1",
         "sha": MERGE, "iat": int(NOW - 3600), "exp": int(NOW - 3300)}
    c.update(over)
    return c


class FakeApi:
    def __init__(self) -> None:
        self.commits = {HEAD: TREE, MERGE: TREE, OTHER: OTHER_TREE}
        self.artifacts = [self.artifact(ART_ID, RUN_ID)]
        self.runs = {RUN_ID: [self.run(RUN_ID)]}
        self.blobs = {ART_ID: zipped({tv.RECORD_FILE: make_jwt(GITHUB_KEY, good_claims())})}
        self.keys = jwks_for(GITHUB_KEY)
        self.fail: dict[str, Exception] = {}
        self.calls: list[str] = []

    @staticmethod
    def artifact(art_id: int, run_id: int, created: str = "2026-11-30T10:00:00Z", **over) -> dict:
        a = {"id": art_id, "name": tv.RECORD_PREFIX + TREE, "size_in_bytes": 900,
             "expired": False, "created_at": created,
             "workflow_run": {"id": run_id, "repository_id": REPO_ID,
                              "head_repository_id": REPO_ID, "head_sha": "d" * 40}}
        a.update(over)
        return a

    @staticmethod
    def run(run_id: int, **over) -> dict:
        r = {"id": run_id, "event": "pull_request", "status": "completed", "conclusion": "success",
             "repository": {"id": REPO_ID}, "head_repository": {"id": REPO_ID},
             "html_url": f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"}
        r.update(over)
        return r

    def _maybe_fail(self, what: str) -> None:
        self.calls.append(what)
        for key, exc in self.fail.items():
            if key in what:
                raise exc

    def json(self, path: str) -> dict:
        self._maybe_fail(path)
        prefix = f"/repos/{REPOSITORY}"
        assert path.startswith(prefix), path
        rest = path[len(prefix):]
        if rest.startswith("/git/commits/"):
            sha = rest.rsplit("/", 1)[1]
            if sha not in self.commits:
                raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)
            return {"sha": sha, "tree": {"sha": self.commits[sha]}}
        if rest.startswith("/actions/artifacts?"):
            from urllib.parse import parse_qs
            name = parse_qs(rest.split("?", 1)[1])["name"][0]
            arts = [a for a in self.artifacts if a.get("name") == name]
            return {"total_count": len(arts), "artifacts": copy.deepcopy(arts)}
        if rest.startswith("/actions/runs/"):
            seq = self.runs[int(rest.rsplit("/", 1)[1])]
            return copy.deepcopy(seq.pop(0) if len(seq) > 1 else seq[0])
        raise AssertionError(f"unexpected API path {path}")

    def download(self, path: str, limit: int) -> bytes:
        self._maybe_fail(path)
        art_id = int(path.split("/")[-2])
        return self.blobs[art_id]

    def jwks(self) -> dict:
        self._maybe_fail("jwks")
        return self.keys


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def verdict(api: FakeApi, *, event: str = "push", ref: str = "refs/heads/main",
            default_branch: str = "main", head: str = HEAD) -> tuple[str, str]:
    """Run main() the way the job does, with the fake API injected; return (verified, log)."""
    clock = Clock()

    def decide(**kw):
        return tv.decide(now=NOW, clock=clock, sleep=clock.sleep, **kw)

    with tempfile.TemporaryDirectory() as tmp:
        event_path = Path(tmp) / "event.json"
        event_path.write_text(json.dumps({"repository": {"default_branch": default_branch}}))
        out = Path(tmp) / "out"
        out.write_text("")
        argv = ["--event-name", event, "--event-path", str(event_path), "--ref", ref,
                "--head-sha", head, "--repository", REPOSITORY, "--repository-id", str(REPO_ID),
                "--github-output", str(out), "--step-summary", ""]
        buf = io.StringIO()
        old = os.environ.get("GH_TOKEN")
        os.environ["GH_TOKEN"] = "test-token"
        try:
            with contextlib.redirect_stdout(buf):
                rc = tv.main(argv, decide_fn=decide, api_factory=lambda url, token: api)
        finally:
            if old is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = old
        lines = [ln for ln in out.read_text().splitlines() if ln.startswith("verified=")]
        expect(rc == 0, f"the classifier must exit 0 whatever it decides, got {rc}")
        expect(len(lines) == 1, f"the classifier must write verified= exactly once: {lines}")
        return (lines[-1].split("=", 1)[1] if lines else ""), buf.getvalue()


def accepted(api: FakeApi, what: str, **kw) -> None:
    got, log = verdict(api, **kw)
    expect(got == "true", f"{what} must count as verified:\n{log}")


def refused(api: FakeApi, what: str, **kw) -> None:
    got, log = verdict(api, **kw)
    expect(got == "false", f"{what} must NOT count as verified (got {got!r}):\n{log}")


def with_claims(api: FakeApi, key=GITHUB_KEY, kid: str = "gh-1", **over) -> FakeApi:
    api.blobs[ART_ID] = zipped({tv.RECORD_FILE: make_jwt(key, good_claims(**over), kid=kid)})
    return api


# ---------------------------------------------------------------------------
# The classifier
# ---------------------------------------------------------------------------

def test_a_record_from_a_passing_pull_request_run_skips() -> None:
    accepted(FakeApi(), "a record a passing same-repository pull_request run wrote for this tree")


def test_the_signer_is_matched_without_regard_to_case() -> None:
    api = with_claims(FakeApi(), job_workflow_ref=
                      "CoderAxis/ci-workflows/.github/workflows/service-ci.yaml@refs/tags/v1")
    accepted(api, "an owner spelled CoderAxis (GitHub names are case-insensitive)")


def test_no_record_means_no_skip() -> None:
    api = FakeApi()
    api.artifacts = []
    refused(api, "a tree no pull_request run recorded")


def test_an_api_error_means_no_skip() -> None:
    for where, exc in [
        ("/actions/artifacts?", urllib.error.HTTPError("u", 500, "Server Error", {}, None)),
        ("/actions/artifacts?", urllib.error.HTTPError("u", 403, "Resource not accessible by integration", {}, None)),
        ("/actions/runs/", urllib.error.HTTPError("u", 404, "Not Found", {}, None)),
        (f"/git/commits/{HEAD}", urllib.error.URLError("timed out")),
        (f"/git/commits/{MERGE}", urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None)),
        ("/zip", urllib.error.HTTPError("u", 410, "Gone", {}, None)),
        ("jwks", urllib.error.URLError("unreachable")),
    ]:
        api = FakeApi()
        api.fail[where] = exc
        refused(api, f"an API failure at {where} ({exc})")


def test_a_fork_means_no_skip() -> None:
    api = FakeApi()
    api.artifacts[0]["workflow_run"]["head_repository_id"] = FORK_ID
    refused(api, "a record uploaded by a run of a fork's head")
    api = FakeApi()
    api.runs[RUN_ID] = [FakeApi.run(RUN_ID, head_repository={"id": FORK_ID})]
    refused(api, "a record whose run's head repository is a fork")
    api = FakeApi()
    api.runs[RUN_ID] = [FakeApi.run(RUN_ID, head_repository=None)]
    refused(api, "a record whose run's head repository was deleted")
    api = FakeApi()
    api.artifacts[0]["workflow_run"]["repository_id"] = FORK_ID
    refused(api, "a record from another repository's run")


def test_a_run_that_was_not_a_pull_request_means_no_skip() -> None:
    for event in ("push", "workflow_dispatch", "pull_request_target", "schedule"):
        api = FakeApi()
        api.runs[RUN_ID] = [FakeApi.run(RUN_ID, event=event)]
        refused(api, f"a record uploaded by a {event} run")
    refused(with_claims(FakeApi(), event_name="push"), "a token minted on a push")
    refused(with_claims(FakeApi(), ref="refs/heads/feature"), "a token whose ref is a branch")


def test_a_run_that_did_not_pass_means_no_skip() -> None:
    """Covers the advisory jobs too: the verdict of `CI passed` does not read them, the run's
    conclusion does."""
    for conclusion in ("failure", "cancelled", "timed_out", "startup_failure", None):
        api = FakeApi()
        api.runs[RUN_ID] = [FakeApi.run(RUN_ID, conclusion=conclusion)]
        refused(api, f"a record whose run concluded {conclusion}")


def test_a_run_still_closing_is_waited_for_briefly() -> None:
    api = FakeApi()
    api.runs[RUN_ID] = [FakeApi.run(RUN_ID, status="in_progress", conclusion=None),
                        FakeApi.run(RUN_ID)]
    accepted(api, "a run that completes with success while the classifier waits")
    api = FakeApi()
    api.runs[RUN_ID] = [FakeApi.run(RUN_ID, status="in_progress", conclusion=None)]
    refused(api, "a run still in progress when the wait runs out")


def test_an_expired_record_means_no_skip() -> None:
    api = FakeApi()
    api.artifacts[0]["expired"] = True
    refused(api, "an expired record")
    api = FakeApi()
    del api.artifacts[0]["expired"]
    refused(api, "a record whose expiry the API did not state")
    refused(with_claims(FakeApi(), iat=int(NOW - tv.MAX_AGE_SECONDS - 3600)),
            "a token issued before the retention window")
    refused(with_claims(FakeApi(), iat=int(NOW + 3600)), "a token issued in the future")


def test_a_forged_token_means_no_skip() -> None:
    refused(with_claims(FakeApi(), key=ATTACKER_KEY), "a token signed by a key GitHub did not publish")
    refused(with_claims(FakeApi(), key=ATTACKER_KEY, kid="attacker"), "a token naming an unpublished key")
    api = FakeApi()
    good = make_jwt(GITHUB_KEY, good_claims(run_id="1"))
    head, _, sig = good.split(".")
    body = _b64(json.dumps(good_claims()).encode())
    api.blobs[ART_ID] = zipped({tv.RECORD_FILE: f"{head}.{body}.{sig}"})
    refused(api, "a token whose claims were edited after signing")
    api = FakeApi()
    api.blobs[ART_ID] = zipped({tv.RECORD_FILE: "not-a-token"})
    refused(api, "a record that is not a JWT")
    api = FakeApi()
    api.blobs[ART_ID] = zipped({tv.RECORD_FILE: make_jwt(GITHUB_KEY, good_claims()), "extra": "x"})
    refused(api, "an artifact carrying anything besides the token")


def test_a_token_from_a_job_the_caller_defined_means_no_skip() -> None:
    """The PR author controls ci.yaml. A job they add there carries ci.yaml's ref."""
    for ref in (f"{REPOSITORY}/.github/workflows/ci.yaml@refs/pull/12/merge",
                "coderaxis/ci-workflows/.github/workflows/service-ci.yaml@refs/heads/main",
                "someone/ci-workflows/.github/workflows/service-ci.yaml@refs/tags/v1",
                "coderaxis/ci-workflows/.github/workflows/deploy-reusable.yaml@refs/tags/v1"):
        refused(with_claims(FakeApi(), job_workflow_ref=ref), f"a token minted by {ref}")


def test_a_token_from_another_run_repository_or_audience_means_no_skip() -> None:
    refused(with_claims(FakeApi(), run_id="778"), "a token minted in a different run")
    refused(with_claims(FakeApi(), repository_id=str(FORK_ID)), "a token minted in another repository")
    refused(with_claims(FakeApi(), aud="sts.amazonaws.com"), "a token with another audience")
    refused(with_claims(FakeApi(), iss="https://example.test"), "a token from another issuer")


def test_a_record_whose_name_claims_another_tree_means_no_skip() -> None:
    """The forgery the token exists to stop: a green run uploading `verified-tree-<X>` for a
    tree X it never checked out. Its token names its own merge commit, whose tree is not X."""
    refused(with_claims(FakeApi(), sha=OTHER), "a record named for this tree whose run checked out another")


def test_one_good_record_among_forged_ones_is_found() -> None:
    api = FakeApi()
    api.artifacts.insert(0, FakeApi.artifact(ART_ID + 1, RUN_ID + 1, created="2026-11-30T11:00:00Z"))
    api.runs[RUN_ID + 1] = [FakeApi.run(RUN_ID + 1)]
    api.blobs[ART_ID + 1] = zipped({tv.RECORD_FILE: make_jwt(
        GITHUB_KEY, good_claims(run_id=str(RUN_ID + 1), sha=OTHER))})
    accepted(api, "a valid older record behind a newer forged one")


def test_only_a_push_to_the_default_branch_is_considered() -> None:
    for kw, what in [({"event": "pull_request"}, "a pull_request run"),
                     ({"event": "workflow_dispatch"}, "a dispatch"),
                     ({"ref": "refs/heads/feature"}, "a push to another branch"),
                     ({"default_branch": ""}, "a push whose payload names no default branch")]:
        api = FakeApi()
        refused(api, what, **kw)
        expect(not api.calls, f"{what} must decide without calling the API: {api.calls}")


def test_main_fails_safe_without_its_inputs() -> None:
    """The real API client and argument handling, with nothing reachable."""
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out"
        for env, argv, what in [
            ({}, ["--api-url", "https://api.github.com"], "no GH_TOKEN"),
            ({"GH_TOKEN": "t"}, ["--api-url", "http://127.0.0.1:9"], "an API URL that is not https"),
            ({"GH_TOKEN": "t"}, ["--api-url", "https://api.github.com", "--repository-id", ""],
             "no repository id"),
        ]:
            out.write_text("")
            saved = {k: os.environ.pop(k, None) for k in ("GH_TOKEN",)}
            os.environ.update(env)
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = tv.main(["--event-name", "push", "--repository", REPOSITORY,
                                  "--repository-id", str(REPO_ID), "--head-sha", HEAD,
                                  "--ref", "refs/heads/main", "--github-output", str(out),
                                  "--step-summary", "", *argv])
            finally:
                os.environ.pop("GH_TOKEN", None)
                for k, v in saved.items():
                    if v is not None:
                        os.environ[k] = v
            expect(rc == 0 and out.read_text() == "verified=false\n",
                   f"{what} must answer verified=false and exit 0: rc={rc} out={out.read_text()!r}")


def test_a_crash_inside_the_decision_answers_false() -> None:
    def boom(**_):
        raise RuntimeError("unexpected")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out"
        out.write_text("")
        os.environ["GH_TOKEN"] = "t"
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = tv.main(["--event-name", "push", "--repository", REPOSITORY,
                              "--repository-id", str(REPO_ID), "--github-output", str(out),
                              "--step-summary", ""],
                             decide_fn=boom, api_factory=lambda u, t: None)
        finally:
            os.environ.pop("GH_TOKEN", None)
        expect(rc == 0 and out.read_text() == "verified=false\n",
               f"a crash must answer verified=false and exit 0: {out.read_text()!r}")


def test_the_signature_check_itself() -> None:
    n, e, _ = GITHUB_KEY
    msg = b"header.claims"
    sig = sign(GITHUB_KEY[0], GITHUB_KEY[2], msg)
    expect(tv.rsa_sha256_verify(n, e, msg, sig), "a genuine RS256 signature must verify")
    expect(not tv.rsa_sha256_verify(n, e, msg + b"x", sig), "a signature over other bytes must not")
    expect(not tv.rsa_sha256_verify(n, e, msg, sig[:-1] + bytes([sig[-1] ^ 1])),
           "a corrupted signature must not")
    expect(not tv.rsa_sha256_verify(n, e, msg, b"\x00" + sig), "a signature of the wrong length must not")
    small = make_key(1024)
    expect(not tv.rsa_sha256_verify(small[0], small[1], msg, sign(small[0], small[2], msg)),
           "a key under 2048 bits must be refused even with a valid signature")
    weak = make_key(2048, 3)
    expect(not tv.rsa_sha256_verify(weak[0], weak[1], msg, sign(weak[0], weak[2], msg)),
           "an exponent other than 65537 must be refused")


# ---------------------------------------------------------------------------
# The wiring in service-ci.yaml
# ---------------------------------------------------------------------------

# Re-verification: every job docs-only or pin-only may skip, less the keep-list below.
TREE_SKIPPED = {
    "standards", "build-test", "events", "seeding", "schema", "dockerfile", "structure", "lint",
    "vulnerabilities", "uuid-policy", "org-vocabulary", "sqlc", "contracts", "integration",
    "docker-tests", "contract-classification", "gateway-baseline", "openapi-generator", "e2e",
    "source-invariants", "docs",
}

# The keep-list. Each runs on a verified tree, for the reason given.
TREE_KEPT = {
    "resolve",             # identity; everything reads it
    "docs-only",           # a classifier
    "pin-only",            # a classifier
    "tree-verified",       # this classifier
    "supported-language",  # decides, does not verify: the guard against a silent green
    "lanes",               # decides which workflow files a repo may hold; not a fast-path job
    "codeql",              # code scanning's default-branch alerts come from main's own analyses
    "contract",            # on main it publishes the spec and hands artifact the version
    "dependency-review",   # pull_request only, where tree-verified always answers false
    "artifact",            # the image and the GitOps pin: delivery, not verification
    "ci-passed",           # the required check
    "notify",              # always()
}

# What every caller's thin ci.yaml grants service-ci.yaml (WFC-0004 holds them to it). A job
# here asking for more is a startup_failure for the whole fleet.
CALLER_GRANT = {"contents": "read", "actions": "read", "id-token": "write",
                "security-events": "write"}

CLAUSE_DOCS = "needs.docs-only.outputs.docs_only != 'true'"
CLAUSE_PIN = "needs.pin-only.outputs.pin_only != 'true'"


@functools.lru_cache(maxsize=1)
def _workflow() -> dict:
    """Parsed once: the evaluations below build several hundred contexts from it."""
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _needs(job: dict) -> list[str]:
    n = job.get("needs") or []
    return [n] if isinstance(n, str) else list(n)


def _cond(job: dict) -> str:
    return " ".join(str(job.get("if", "")).split())


PROFILES = {
    "deployable": {"language": "go", "deployable": "true", "repo_kind": "deployable",
                   "has_rest": "true"},
    "library": {"language": "go", "deployable": "false", "repo_kind": "core", "has_rest": "false"},
    "schema": {"language": "sql", "deployable": "false", "repo_kind": "schema", "has_rest": "false"},
    # What resolve_service_identity.py answers for client-skeleton-service: a deployable's shape,
    # never deployable. An artifact entry declares no interfaces, so has_rest is always false.
    "template": {"language": "go", "deployable": "false", "repo_kind": "template",
                 "has_rest": "false"},
}


def _ctx(event: str, profile: str, verified: str) -> dict:
    needs = {name: {"result": "success", "outputs": {}} for name in _workflow()["jobs"]}
    needs["resolve"]["outputs"] = dict(PROFILES[profile])
    needs["docs-only"]["outputs"] = {"docs_only": "false"}
    needs["pin-only"]["outputs"] = {"pin_only": "false"}
    needs["tree-verified"]["outputs"] = {"verified": verified}
    needs["build-test"]["outputs"] = {"docker_packages": "./internal/store"}
    ref = "refs/heads/main" if event != "pull_request" else "refs/pull/12/merge"
    return {"github": {"event_name": event, "ref": ref,
                       "event": {"repository": {"default_branch": "main", "id": REPO_ID},
                                 "pull_request": {"head": {"repo": {"id": REPO_ID}}}}},
            "needs": needs, "inputs": {"go_race": True}}


def test_every_job_is_classified_for_the_tree_path() -> None:
    jobs = set(_workflow()["jobs"])
    expect(not (TREE_SKIPPED & TREE_KEPT), f"a job is both skipped and kept: {TREE_SKIPPED & TREE_KEPT}")
    unaccounted = jobs - TREE_SKIPPED - TREE_KEPT
    expect(not unaccounted, f"service-ci.yaml has job(s) this test does not classify: "
                            f"{sorted(unaccounted)}. Add each to TREE_SKIPPED or TREE_KEPT.")
    missing = (TREE_SKIPPED | TREE_KEPT) - jobs
    expect(not missing, f"this test names job(s) service-ci.yaml no longer has: {sorted(missing)}")


def test_the_skip_set_is_the_fast_path_set_less_the_keep_list() -> None:
    """Every job docs-only or pin-only may skip, and that is not on the keep-list, skips for
    tree-verified too; nothing outside that set does."""
    jobs = _workflow()["jobs"]
    fast = {n for n, j in jobs.items() if CLAUSE_DOCS in _cond(j) or CLAUSE_PIN in _cond(j)}
    expect(fast - TREE_KEPT == TREE_SKIPPED,
           f"the jobs a fast path skips, less the keep-list, must be exactly the ones tree-verified "
           f"skips. Fast-path-skipped but not here: {sorted(fast - TREE_KEPT - TREE_SKIPPED)}; "
           f"here but no fast path skips them: {sorted(TREE_SKIPPED - fast)}")


def test_a_verified_tree_skips_each_skipped_job() -> None:
    """Evaluated: each job runs on an unverified push in some profile, and in no profile on a
    verified one. A clause inside an `||`, or reading a `needs` the job does not list, fails here."""
    jobs = _workflow()["jobs"]
    for name in sorted(TREE_SKIPPED & set(jobs)):
        job = jobs[name]
        expect("tree-verified" in _needs(job),
               f"{name} must list tree-verified in needs, or its clause reads null and it runs regardless")
        ran = [p for p in PROFILES if gh_expr.job_runs(job, _ctx("push", p, "false"))]
        expect(ran, f"{name} runs in no profile even unverified; this test cannot judge its clause")
        for p in PROFILES:
            expect(not gh_expr.job_runs(job, _ctx("push", p, "true")),
                   f"{name} must not run on a push of a verified tree ({p}); if: {_cond(job)!r}")
        for event in ("pull_request", "workflow_dispatch"):
            for p in PROFILES:
                expect(gh_expr.job_runs(job, _ctx(event, p, "")) == gh_expr.job_runs(
                       job, _ctx(event, p, "false")),
                       f"{name}: an unset tree-verified output on {event} must read as 'run'")


def test_the_keep_list_never_skips_for_a_verified_tree() -> None:
    jobs = _workflow()["jobs"]
    for name in sorted(TREE_KEPT & set(jobs)):
        expect("tree-verified.outputs" not in _cond(jobs[name]),
               f"{name} is on the keep-list and must not read tree-verified; if: {_cond(jobs[name])!r}")
        for event in ("push", "pull_request", "workflow_dispatch"):
            for p in PROFILES:
                a = gh_expr.job_runs(jobs[name], _ctx(event, p, "true"))
                b = gh_expr.job_runs(jobs[name], _ctx(event, p, "false"))
                expect(a == b, f"{name} changes its answer on a verified tree ({event}, {p})")


def test_the_keep_list_reasons_still_hold() -> None:
    jobs = _workflow()["jobs"]
    artifact = jobs["artifact"]
    read = {n for n in jobs if f"needs.{n}.outputs" in json.dumps(artifact.get("with") or {})}
    expect(read <= TREE_KEPT, f"artifact reads the outputs of {sorted(read - TREE_KEPT)}; a job "
                              f"the image build reads from must stay on the keep-list")
    expect("contract" in read, "artifact no longer reads contract's version; revisit keeping contract")
    for p in PROFILES:
        expect(not gh_expr.job_runs(jobs["dependency-review"], _ctx("push", p, "false")),
               "dependency-review is kept only because it never runs on a push; it now does")
    expect(jobs["codeql"].get("permissions", {}).get("security-events") == "write",
           "codeql is kept to upload main's analysis; it no longer uploads")


def _step(job: str, name: str) -> dict:
    for s in _workflow()["jobs"][job].get("steps") or []:
        if s.get("name") == name:
            return s
    raise KeyError(f"service-ci.yaml job {job} has no step named {name!r}")


def _run_step(job: str, name: str, workdir: Path, **env: str) -> int:
    """Run one step's `run:` block the way GitHub runs `shell: bash` (test_docker_test_packages.py)."""
    import subprocess

    script = workdir.parent / "step.sh"
    script.write_text(_step(job, name)["run"], encoding="utf-8")
    proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
                          cwd=workdir, env={"PATH": os.environ["PATH"], **env},
                          capture_output=True, text=True)
    return proc.returncode


STRUCTURE_STEP = "Required files, directories and Make targets"
LANES_STEP = "Required and forbidden workflow lanes"


def _deployable_shaped_tree(root: Path) -> Path:
    tree = root / "client-template"
    for d in ("cmd", "internal", "scripts", "tests", "docs", ".github/workflows"):
        (tree / d).mkdir(parents=True)
    for f in ("README.md", "go.mod", "Dockerfile", "service.contract.yaml",
              ".github/workflows/ci.yaml"):
        (tree / f).write_text("x\n", encoding="utf-8")
    (tree / "Makefile").write_text(
        "".join(f"{t}:\n\t@true\n" for t in ("build", "run", "clean", "test", "lint", "fmt", "ci")),
        encoding="utf-8")
    return tree


def test_a_template_is_checked_in_its_templates_shape_and_never_delivered() -> None:
    """The template kind: every check a service gets, none of the delivery.

    `artifact` builds the image and writes the GitOps pin and `dockerfile` gates that image, so a
    template reaching either would publish a placeholder service. Both key on `deployable`, which
    the resolver answers false for a template; evaluated here on every main-branch event, verified
    or not, with the deployable profile as the control that the same `if:` does run.
    """
    jobs = _workflow()["jobs"]
    for name in ("artifact", "dockerfile"):
        expect(gh_expr.job_runs(jobs[name], _ctx("push", "deployable", "false")),
               f"{name} must run for a deployable on a main push, or this test proves nothing")
        for event in ("push", "workflow_dispatch"):
            for verified in ("false", "true", ""):
                expect(not gh_expr.job_runs(jobs[name], _ctx(event, "template", verified)),
                       f"{name} must never run for a template ({event} to main, verified="
                       f"{verified!r}); if: {_cond(jobs[name])!r}")

    # The checks it is onboarded for do run, on the same push.
    for name in ("build-test", "codeql", "structure", "lanes", "vulnerabilities", "docs",
                 "source-invariants", "docker-tests", "events", "sqlc", "ci-passed"):
        expect(gh_expr.job_runs(jobs[name], _ctx("push", "template", "false")),
               f"{name} must run for a template; if: {_cond(jobs[name])!r}")

    # The structure gate holds a template to the deployable shape, not the lean library one: the
    # same tree passes as a template and fails once it loses the Dockerfile a service needs, while
    # a shared library without one still passes. An unnamed kind keeps failing loudly.
    with tempfile.TemporaryDirectory() as tmp:
        tree = _deployable_shaped_tree(Path(tmp))
        expect(_run_step("structure", STRUCTURE_STEP, tree, REPO_KIND="template") == 0,
               "a deployable-shaped template must pass the structure gate")
        expect(_run_step("lanes", LANES_STEP, tree, REPO_KIND="template", HAS_REST="false") == 0,
               "a template with ci.yaml alone must pass the lanes gate: it publishes nothing, so "
               "it owes no release.yaml")
        (tree / "Dockerfile").unlink()
        expect(_run_step("structure", STRUCTURE_STEP, tree, REPO_KIND="template") != 0,
               "a template without a Dockerfile must fail: every service cut from it needs one")
        expect(_run_step("structure", STRUCTURE_STEP, tree, REPO_KIND="shared-library") == 0,
               "control: the lean shared-library shape does not ask for a Dockerfile")
        for step_job, step_name in (("structure", STRUCTURE_STEP), ("lanes", LANES_STEP)):
            expect(_run_step(step_job, step_name, tree, REPO_KIND="templat", HAS_REST="false") != 0,
                   f"{step_job}: an unknown repo_kind must still fail in the *) arm")


def test_the_classifier_job() -> None:
    jobs = _workflow()["jobs"]
    job = jobs.get("tree-verified") or {}
    expect(bool(job), "service-ci.yaml must define a tree-verified job")
    expect(not _needs(job), "tree-verified needs nothing, so it adds nothing to the critical path")
    expect("if" not in job, "tree-verified must run on every event: a job skipped by its `if:` "
                            "skips every job that needs it")
    expect(job.get("permissions") == {"contents": "read", "actions": "read"},
           f"tree-verified needs exactly contents: read and actions: read: {job.get('permissions')}")
    expect((job.get("outputs") or {}).get("verified") == "${{ steps.classify.outputs.verified }}",
           "tree-verified must publish the classifier step's verified output")
    steps = job.get("steps") or []
    body = yaml.dump(job)
    expect("scripts/tree-verified.py" in body, "tree-verified must run the central classifier")
    expect(any((s.get("with") or {}).get("repository") == "coderaxis/ci-workflows"
               and (s.get("with") or {}).get("ref") == "v1" for s in steps),
           "the classifier must come from coderaxis/ci-workflows@v1, not the repository under test")
    gated = [s for s in steps if s.get("id") == "classify"]
    expect(len(gated) == 1, "tree-verified must have one step with id classify")
    if gated:
        cond = str(gated[0].get("if", ""))
        for event, ref, want in [("push", "refs/heads/main", True),
                                 ("push", "refs/heads/feature", False),
                                 ("pull_request", "refs/pull/12/merge", False),
                                 ("workflow_dispatch", "refs/heads/main", False)]:
            ctx = {"github": {"event_name": event, "ref": ref,
                              "event": {"repository": {"default_branch": "main"}}}}
            expect(gh_expr.truthy(gh_expr.evaluate(cond, ctx)) == want,
                   f"the classify step on {event} {ref}: want runs={want}")


def test_a_crash_in_the_classifier_fails_closed() -> None:
    jobs = _workflow()["jobs"]
    for name in ("artifact", "ci-passed", "notify"):
        expect("tree-verified" in _needs(jobs[name]),
               f"{name} must need tree-verified: a crash there skips every gate, and only a named "
               f"failure stops that from reading as a pass")
    expect("tree-verified" not in _cond(jobs["artifact"]),
           "artifact must not skip on a verified tree: the merge still needs its image")


def _ci_passed_steps() -> list[dict]:
    return _workflow()["jobs"]["ci-passed"].get("steps") or []


def test_the_record_is_written_by_ci_passed_after_its_verdict() -> None:
    steps = _ci_passed_steps()
    expect(steps and "<<'PY'" in str(steps[0].get("run", "")),
           "the verdict must stay ci-passed's first step")
    rec = [i for i, s in enumerate(steps) if s.get("id") == "record"]
    up = [i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
    expect(len(rec) == 1 and len(up) == 1 and 0 < rec[0] < up[0],
           "ci-passed must mint the record after the verdict, then upload it")
    if not (rec and up):
        return
    record, upload = steps[rec[0]], steps[up[0]]
    for s in (record, upload):
        expect(s.get("continue-on-error") is True,
               f"{s.get('name')!r} must continue on error: writing a record can never turn the "
               f"required check red")
    env = record.get("env") or {}
    expect(env.get("AUDIENCE") == tv.AUDIENCE, "the record's audience must be the classifier's")
    expect(env.get("RECORD_PREFIX") == tv.RECORD_PREFIX, "the record's name must be the classifier's")
    expect("tree-verified.jwt" in str((upload.get("with") or {}).get("path", "")) and
           tv.RECORD_FILE == "tree-verified.jwt", "the uploaded file must be the one the classifier reads")
    w = upload.get("with") or {}
    expect(w.get("name") == "${{ steps.record.outputs.name }}", "upload the record under its name")
    expect(int(w.get("retention-days", 0)) * 86400 == tv.MAX_AGE_SECONDS,
           "the record's retention must match the classifier's age limit")
    for event, head_repo, want in [("pull_request", REPO_ID, True),
                                   ("pull_request", FORK_ID, False),
                                   ("push", REPO_ID, False),
                                   ("workflow_dispatch", REPO_ID, False)]:
        ctx = {"github": {"event_name": event, "event": {
            "repository": {"id": REPO_ID}, "pull_request": {"head": {"repo": {"id": head_repo}}}}}}
        expect(gh_expr.truthy(gh_expr.evaluate(str(record.get("if", "")), ctx)) == want,
               f"the record on {event} from repository {head_repo}: want written={want}")


def test_no_job_asks_callers_for_a_new_permission() -> None:
    doc = _workflow()
    rank = {"none": 0, "read": 1, "write": 2}
    blocks = [doc.get("permissions")] + [j.get("permissions") for j in doc["jobs"].values()]
    for b in blocks:
        if isinstance(b, str):
            expect(False, f"a blanket `permissions: {b}` asks callers for everything")
            continue
        for scope, level in (b or {}).items():
            expect(rank.get(str(level), 3) <= rank.get(CALLER_GRANT.get(scope, "none"), 0),
                   f"service-ci.yaml asks for {scope}: {level}, which callers do not grant; every "
                   f"caller would fail at startup")
    ci_passed = doc["jobs"]["ci-passed"].get("permissions") or {}
    expect(ci_passed == {"contents": "read", "id-token": "write"},
           f"ci-passed needs contents: read and id-token: write to write the record: {ci_passed}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        try:
            t()
        except Exception as exc:  # noqa: BLE001 - a raising test is a failing test
            FAILURES.append(f"{t.__name__} raised {type(exc).__name__}: {exc}")
    if FAILURES:
        print(f"tree-verified fast path self-test: {len(FAILURES)} failure(s)")
        for f in FAILURES:
            print(f"::error::{f}")
        return 1
    print(f"tree-verified fast path self-test: OK ({len(tests)} test(s)) - a record from a passing "
          f"same-repository pull_request run is accepted; no record, API errors, forks, non-"
          f"pull_request or unpassed runs, expired records, forged or misattributed tokens and a "
          f"record naming a tree its run never checked out all run everything; and the wiring in "
          f"service-ci.yaml is evaluated job by job against the keep-list.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
