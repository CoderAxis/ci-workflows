#!/usr/bin/env python3
"""Tests for openapi-bundle-sync: the script run as the workflow runs it, against real throwaway git
repositories and a fake `gh`, and the workflow's wiring.

    python3 scripts/test_openapi_bundle_sync.py

`open` is run against a bare "platform-contracts" remote and a registry checkout, so what reaches the
remote branch is read back from git, not inferred from the calls. `merge` is run with a recorded
pull_request event, because what it may merge is decided from that event plus GitHub's live answer.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "openapi_bundle_sync.py"
WORKFLOW = ROOT / ".github" / "workflows" / "openapi-bundle-sync.yaml"
sys.path.insert(0, str(SCRIPT.parent))
import openapi_bundle_sync as obs  # noqa: E402

FAILS = 0
BOT = "coderaxis-release-bot[bot]"
X = "openapi/services/alpha/inboxxhq-x-service/openapi.json"
Y = "openapi/services/beta/inboxxhq-y-service/openapi.json"
CORE = "openapi/services/alpha/alpha-core/openapi.json"


def expect(cond: bool, msg: str) -> None:
    global FAILS
    print(f"  {'ok  ' if cond else 'FAIL'}  {msg}")
    FAILS += 0 if cond else 1


# The fake gh answers from $GH_DIR/answers.json: a list of [argv-prefix, exit code, stdout] rows,
# first match wins; anything unmatched is an unexpected call and exits 3.
FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
with open(os.environ["GH_LOG"], "a") as fh:
    fh.write(json.dumps(argv) + "\n")
for prefix, code, out in json.load(open(os.path.join(os.environ["GH_DIR"], "answers.json"))):
    if argv[:len(prefix)] == prefix:
        (sys.stdout if code == 0 else sys.stderr).write(out)
        sys.exit(code)
sys.stderr.write("unexpected gh call: %s\n" % argv)
sys.exit(3)
"""


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


def git_env() -> dict:
    return {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


class World:
    """A bare contracts remote with main, a clone of it, and a registry checkout."""

    def __init__(self, d: Path):
        self.d = d
        os.environ.update({k: v for k, v in git_env().items() if k.startswith("GIT_")})
        self.remote = d / "remote.git"
        sh(d, "git", "init", "--quiet", "--bare", "--initial-branch=main", str(self.remote))
        seed = d / "seed"
        sh(d, "git", "init", "--quiet", "--initial-branch=main", str(seed))
        for path, text in ((X, "x-old"), (Y, "y-old"), (CORE, "core")):
            (seed / path).parent.mkdir(parents=True, exist_ok=True)
            (seed / path).write_text(text)
        sh(seed, "git", "add", ".")
        sh(seed, "git", "commit", "--quiet", "-m", "seed")
        sh(seed, "git", "push", "--quiet", str(self.remote), "main")
        self.registry = d / "registry"
        sh(d, "git", "init", "--quiet", "--initial-branch=main", str(self.registry))
        for svc, ver, sha in (("x-service", "v1.2.0", "a" * 40), ("y-service", "v3.0.1", "b" * 40)):
            (self.registry / svc).mkdir()
            (self.registry / svc / "VERSION").write_text(ver + "\n")
            (self.registry / svc / "provenance.json").write_text(json.dumps(
                {"version": ver, "source_repo": f"acme/{svc}", "source_sha": sha}))
        sh(self.registry, "git", "add", ".")
        sh(self.registry, "git", "commit", "--quiet", "-m", "publish")
        self.n = 0

    def clone(self, changes: dict[str, str]) -> Path:
        """A fresh checkout of main with the generator's rewrites applied."""
        self.n += 1
        c = self.d / f"clone{self.n}"
        sh(self.d, "git", "clone", "--quiet", "--depth=1", f"file://{self.remote}", str(c))
        for path, text in changes.items():
            (c / path).parent.mkdir(parents=True, exist_ok=True)
            (c / path).write_text(text)
        return c

    def branch_files(self, branch: str = obs.BRANCH) -> dict[str, str] | None:
        p = subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "--verify", "--quiet",
                            f"refs/heads/{branch}"], capture_output=True, text=True)
        if p.returncode != 0:
            return None
        return {path: sh(self.d, "git", "--git-dir", str(self.remote), "show", f"{branch}:{path}")
                for path in (X, Y, CORE)}


def run(args: list[str], answers: list, env_extra: dict | None = None, d: Path | None = None):
    """Runs the script against the fake gh; returns (exit code, gh calls, output)."""
    with tempfile.TemporaryDirectory() as g:
        gp = Path(g)
        (gp / "answers.json").write_text(json.dumps(answers))
        (gp / "bin").mkdir()
        fake = gp / "bin" / "gh"
        fake.write_text(FAKE_GH)
        fake.chmod(0o755)
        env = {**git_env(), "PATH": f"{gp / 'bin'}:{os.environ['PATH']}", "GH_LOG": str(gp / "gh.log"),
               "GH_DIR": g, "GH_TOKEN": "x", **(env_extra or {})}
        r = subprocess.run([sys.executable, str(SCRIPT), *args], env=env, text=True,
                           capture_output=True, cwd=d)
        calls = [json.loads(x) for x in (gp / "gh.log").read_text().splitlines()] \
            if (gp / "gh.log").exists() else []
        return r.returncode, calls, r.stdout + r.stderr


def open_args(w: World, clone: Path, *extra: str) -> list[str]:
    return ["open", "--contracts", str(clone), "--registry", str(w.registry), "--repo", "acme/contracts",
            *extra]


NO_PR = [["pr", "list"], 0, "[]"]
CREATED = [["pr", "create"], 0, "https://github.com/acme/contracts/pull/7\n"]


def has(calls: list, *prefix: str) -> list:
    return [c for c in calls if c[:len(prefix)] == list(prefix)]


print("openapi_bundle_sync.py title()")
rows = [{"service": "x-service", "version": "v1.2.0"}, {"service": "y-service", "version": "v3.0.1"}]
expect(obs.title(rows) == "chore(openapi): sync the bundle with the registry (x-service v1.2.0, y-service v3.0.1)",
       "a title names each service and the version it now copies")
expect(obs.title(rows * 2).endswith("(4 services)"), "past three services the title counts them")

with tempfile.TemporaryDirectory() as td:
    w = World(Path(td))

    print("open: a publication becomes one sync PR")
    c = w.clone({X: "x-new"})
    rc, calls, out = run(open_args(w, c), [NO_PR, CREATED])
    files = w.branch_files()
    expect(rc == 0, f"exit 0 ({rc}) {out[-300:]}")
    expect(files is not None and files[X] == "x-new" and files[Y] == "y-old",
           "the branch carries the rewritten entry and nothing else moved")
    log = sh(w.d, "git", "--git-dir", str(w.remote), "log", "-1", "--format=%an|%s", obs.BRANCH).strip()
    expect(log == f"{BOT}|chore(openapi): sync the bundle with the registry (x-service v1.2.0)",
           f"committed as the release bot with the PR's title: {log}")
    parent = sh(w.d, "git", "--git-dir", str(w.remote), "rev-parse", f"{obs.BRANCH}~1").strip()
    main = sh(w.d, "git", "--git-dir", str(w.remote), "rev-parse", "main").strip()
    expect(parent == main, "the sync commit sits directly on main")
    created = has(calls, "pr", "create")
    expect(len(created) == 1 and "--head" in created[0] and obs.BRANCH in created[0]
           and "acme/x-service@aaaaaaaaaaaa" in created[0][created[0].index("--body") + 1],
           "one PR is opened from the sync branch, its body naming the published source commit")

    print("open: a re-run for the same publication pushes nothing")
    head = sh(w.d, "git", "--git-dir", str(w.remote), "rev-parse", obs.BRANCH).strip()
    open_pr = [["pr", "list"], 0, json.dumps([{"number": 7, "url": "u7", "headRefOid": head}])]
    c = w.clone({X: "x-new"})
    rc, calls, out = run(open_args(w, c), [open_pr])
    after = sh(w.d, "git", "--git-dir", str(w.remote), "rev-parse", obs.BRANCH).strip()
    expect(rc == 0 and after == head and not has(calls, "pr", "create") and not has(calls, "api"),
           "the open PR already holds this tree: no push (so no CI restart), no edit")

    print("open: a newer publication refreshes the same PR")
    c = w.clone({X: "x-new", Y: "y-new"})
    rc, calls, out = run(open_args(w, c), [open_pr, [["api", "-X", "PATCH"], 0, "{}"]])
    files = w.branch_files()
    patch = has(calls, "api", "-X", "PATCH", "repos/acme/contracts/pulls/7")
    expect(rc == 0 and files[X] == "x-new" and files[Y] == "y-new", "the branch is replaced with both entries")
    expect(len(patch) == 1 and any(a.startswith("title=") and "y-service v3.0.1" in a for a in patch[0])
           and not has(calls, "pr", "create"), "the open PR is retitled, not duplicated")

    print("open: the branch moved underneath (another sync won)")
    c = w.clone({X: "x-other"})
    # Another sync moves the branch between the script reading it and pushing: a pre-push hook in
    # the checkout pushes a competing commit first, so the server sees a stale expected value.
    other = w.clone({X: "x-raced"})
    sh(other, "git", "checkout", "--quiet", "-b", "tmp")
    sh(other, "git", "commit", "--quiet", "-am", "raced")
    hook = Path(td) / "hooks"
    hook.mkdir(exist_ok=True)
    (hook / "pre-push").write_text(
        f"#!/bin/sh\ngit -C {other} push --quiet --force origin tmp:refs/heads/{obs.BRANCH} >/dev/null 2>&1\nexit 0\n")
    (hook / "pre-push").chmod(0o755)
    sh(c, "git", "config", "core.hooksPath", str(hook))
    rc, calls, out = run(open_args(w, c), [[["pr", "list"], 0, "[]"]])
    files = w.branch_files()
    expect(rc == 0 and "Branch moved" in out and files[X] == "x-raced",
           f"a lost lease is a notice and the newer branch is kept ({rc}) {out[-200:]}")

    print("open: nothing to copy closes the superseded PR and deletes its branch")
    c = w.clone({})
    rc, calls, out = run(open_args(w, c), [open_pr, [["api", "-X", "PATCH"], 0, "{}"]])
    close = has(calls, "api", "-X", "PATCH", "repos/acme/contracts/pulls/7")
    expect(rc == 0 and len(close) == 1 and "state=closed" in close[0], "the open sync PR is closed")
    expect(w.branch_files() is None, "and its branch is deleted")
    rc, calls, out = run(open_args(w, w.clone({})), [NO_PR])
    expect(rc == 0 and not has(calls, "api"), "no PR and no branch: nothing at all is done")

    print("open: refuses anything the generator should never produce")
    c = w.clone({X: "x-new"})
    (c / "openapi/services/alpha/inboxxhq-new-service").mkdir(parents=True)
    (c / "openapi/services/alpha/inboxxhq-new-service/openapi.json").write_text("{}")
    rc, calls, out = run(open_args(w, c), [NO_PR])
    expect(rc == 1 and "not existing bundle entries" in out and w.branch_files() is None
           and not has(calls, "pr", "create"), "a new file is refused, nothing pushed")
    c = w.clone({X: "x-new", "README.md": "edited"})
    rc, calls, out = run(open_args(w, c), [NO_PR])
    expect(rc == 1 and w.branch_files() is None, "a change outside the bundle is refused")

    print("open --dry-run reads only")
    c = w.clone({X: "x-new"})
    rc, calls, out = run(open_args(w, c, "--dry-run"), [])
    expect(rc == 0 and not calls and w.branch_files() is None and "Dry run" in out
           and "x-service v1.2.0" in out, "prints the sync commit, calls no gh and pushes nothing")


def event(d: Path, *, user: str = BOT, ref: str = obs.BRANCH, sha: str = "c" * 40) -> Path:
    p = d / "event.json"
    p.write_text(json.dumps({"pull_request": {"number": 9, "user": {"login": user},
                                              "head": {"ref": ref, "sha": sha}}}))
    return p


def live(sha: str = "c" * 40, state: str = "open", merged: bool = False, draft: bool = False) -> str:
    return json.dumps({"state": state, "draft": draft, "merged": merged, "title": "chore(openapi): sync",
                       "head": {"sha": sha}})


FILES_OK = [["api", "repos/acme/contracts/pulls/9/files?per_page=100"], 0,
            json.dumps([{"filename": X, "status": "modified"}, {"filename": Y, "status": "modified"}])]

print("merge: only the bot's sync PR, at the commit its checks passed on")
with tempfile.TemporaryDirectory() as td:
    d = Path(td)
    margs = ["merge", "--repo", "acme/contracts"]

    rc, calls, out = run(margs, [], {"GITHUB_EVENT_PATH": str(event(d, user="someone"))})
    expect(rc == 0 and not calls and "left to a person" in out, "a person's PR on the branch is not merged")
    rc, calls, out = run(margs, [], {"GITHUB_EVENT_PATH": str(event(d, ref="feature"))})
    expect(rc == 0 and not calls, "the bot's PR on another branch is not merged")

    rc, calls, out = run(margs, [[["api", "repos/acme/contracts/pulls/9"], 0, live(sha="d" * 40)]],
                         {"GITHUB_EVENT_PATH": str(event(d))})
    expect(rc == 0 and not has(calls, "pr", "merge") and "Newer push" in out,
           "a PR that moved past the checked commit is left to its newer run")

    rc, calls, out = run(margs, [[["api", "repos/acme/contracts/pulls/9"], 0, live(state="closed")]],
                         {"GITHUB_EVENT_PATH": str(event(d))})
    expect(rc == 0 and not has(calls, "pr", "merge"), "a closed PR is left alone")

    for bad, why in (([{"filename": X, "status": "modified"}, {"filename": "proto/a.proto", "status": "modified"}],
                      "a file outside the bundle"),
                     ([{"filename": X, "status": "added"}], "an added entry"),
                     ([{"filename": "openapi/services/alpha/inboxxhq-x-service/extra.json", "status": "modified"}],
                      "a non-entry file under the bundle"),
                     ([], "no files at all"),
                     ([{"filename": X, "status": "modified"}] * 100, "a full page")):
        rc, calls, out = run(margs, [[["api", "repos/acme/contracts/pulls/9/files?per_page=100"], 0, json.dumps(bad)],
                                     [["api", "repos/acme/contracts/pulls/9"], 0, live()]],
                             {"GITHUB_EVENT_PATH": str(event(d))})
        expect(rc == 1 and not has(calls, "pr", "merge"), f"{why} is refused, not merged")

    answers = [FILES_OK, [["pr", "merge"], 0, ""],
               [["api", "repos/acme/contracts/pulls/9"], 0, live()]]
    # The read-back after the merge must say merged: swap the PR answer once the merge was called.
    rc, calls, out = run(margs, [FILES_OK, [["pr", "merge"], 0, ""],
                                 [["api", "repos/acme/contracts/pulls/9"], 0, live(merged=True)]],
                         {"GITHUB_EVENT_PATH": str(event(d))})
    merge = has(calls, "pr", "merge")
    expect(rc == 0 and len(merge) == 1, f"the sync PR is merged ({rc}) {out[-200:]}")
    expect(merge and merge[0][merge[0].index("--match-head-commit") + 1] == "c" * 40
           and "--squash" in merge[0] and merge[0][merge[0].index("--subject") + 1] == "chore(openapi): sync (#9)",
           "squashed, pinned to the checked commit, with an explicit subject")

    rc, calls, out = run(margs, answers, {"GITHUB_EVENT_PATH": str(event(d))})
    expect(rc == 1 and "does not show it merged" in out, "a merge GitHub does not show as merged fails")

    rc, calls, out = run(margs, [FILES_OK, [["pr", "merge"], 1, "Pull request is not mergeable"],
                                 [["api", "repos/acme/contracts/pulls/9"], 0, live()]],
                         {"GITHUB_EVENT_PATH": str(event(d))})
    expect(rc == 0 and "not merged" in out, "a conflict is a notice: the next publication rebuilds the branch")
    rc, calls, out = run(margs, [FILES_OK, [["pr", "merge"], 1, "HTTP 403: Resource not accessible"],
                                 [["api", "repos/acme/contracts/pulls/9"], 0, live()]],
                         {"GITHUB_EVENT_PATH": str(event(d))})
    expect(rc == 1 and "::error" in out, "any other refusal fails the job")

print("openapi-bundle-sync.yaml wiring")
wf = yaml.safe_load(WORKFLOW.read_text())
on = wf.get("on", wf.get(True))
inputs = on["workflow_call"]["inputs"]
expect(inputs["mode"]["required"] is True, "the mode is required: no caller gets a default write")
expect(inputs["dry_run"]["default"] is False, "dry runs are opt-in")
expect(wf.get("permissions") == {}, "the workflow grants nothing by default")
jobs = wf["jobs"]
expect(jobs["open"]["if"] == "inputs.mode == 'open'", "open runs only in open mode")
expect("inputs.mode == 'merge'" in jobs["merge"]["if"] and "github.event_name == 'pull_request'" in jobs["merge"]["if"],
       "merge runs only in merge mode, on a pull_request run")
for name, job in jobs.items():
    expect(job["permissions"] == {"contents": "read", "id-token": "write"},
           f"{name}: contents read and id-token write, nothing else")
    mints = [s["with"] for s in job["steps"] if str(s.get("uses", "")).startswith("coderaxis/ci-workflows/ci-app-token@")]
    expect(all(str(s.get("uses")).endswith("@v1") for s in job["steps"] if "ci-app-token" in str(s.get("uses", ""))),
           f"{name}: tokens are minted with the action at v1")
    expect(any(m["scope"] == "publish" for m in mints), f"{name}: writes with the release bot")
    central = [s for s in job["steps"] if s.get("with", {}).get("repository") == "coderaxis/ci-workflows"]
    expect(len(central) == 1 and central[0]["with"]["ref"] == "v1", f"{name}: runs the script released at v1")
open_steps = {s.get("id"): s for s in jobs["open"]["steps"] if s.get("id")}
expect(open_steps["write_token"]["if"] == "${{ !inputs.dry_run }}" and open_steps["read_token"]["if"] == "${{ inputs.dry_run }}",
       "a dry run never mints the release bot")
checkout = [s for s in jobs["open"]["steps"] if s.get("with", {}).get("path") == "platform-contracts"][0]["with"]
expect(checkout.get("ref") == "${{ !inputs.dry_run && 'main' || '' }}",
       "a real sync checks out main, never the caller's event ref (a PR's tree)")
publish = [s for s in jobs["merge"]["steps"] if s.get("id") == "token"][0]["with"]
expect(publish["owner"] == "${{ github.repository_owner }}" and publish["repositories"] == "${{ github.event.repository.name }}",
       "merge mints for the calling repository alone")
expect(jobs["open"]["concurrency"]["cancel-in-progress"] is False, "open runs queue rather than cancel")

print()
if FAILS:
    print(f"{FAILS} check(s) failed")
    sys.exit(1)
print("all checks passed")
