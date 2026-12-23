#!/usr/bin/env python3
"""Tests for auto_merge.py: the decision per PR, the script's calls to gh, the policy file and the
workflow's wiring. gh is replaced in-process, so what is asserted is the exact call made."""
from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import auto_merge as am  # noqa: E402

POLICY_FILE = ROOT / "controls" / "auto-merge.yaml"
FAILS = 0


def expect(cond: bool, msg: str) -> None:
    global FAILS
    print(f"  {'ok  ' if cond else 'FAIL'}  {msg}")
    FAILS += 0 if cond else 1


def pr(n: int = 1, **kw) -> dict:
    return {"number": n, "isDraft": False, "headRefOid": f"{n:040d}", "labels": [],
            "createdAt": "2027-01-02T00:00:00Z", "author": {"login": "someone", "is_bot": False},
            "isCrossRepository": False, "autoMergeRequest": None, "mergeable": "MERGEABLE", **kw}


policy = {"owner": "o", "since": am.when("2027-01-01T00:00:00Z"), "hold": {"hold"},
          "repositories": ["a", "b"]}

print("decide()")
expect(am.decide(pr(), policy)[0], "a person's new PR is set to merge")
expect(am.decide(pr(mergeable="UNKNOWN"), policy)[0], "an unknown merge state is GitHub's to judge")
for why, change in {
    "a draft": {"isDraft": True},
    "a fork's PR": {"isCrossRepository": True},
    "a held PR, whatever the label's case": {"labels": [{"name": "Hold"}]},
    "a bot's PR": {"author": {"login": "app/coderaxis-release-bot", "is_bot": True}},
    "a PR with no author": {"author": None},
    "a PR older than the policy": {"createdAt": "2026-12-31T23:59:59Z"},
    "a conflicting PR": {"mergeable": "CONFLICTING"},
    "a PR already set to merge": {"autoMergeRequest": {"enabledAt": "x"}},
}.items():
    expect(not am.decide(pr(**change), policy)[0], f"{why} is left alone")

CHECKS = [{"type": "required_status_checks",
           "parameters": {"required_status_checks": [{"context": "ci / CI passed"}]}}]


def run(prs: dict, rules: dict, merge=(0, ""), args=()) -> tuple[int, list[tuple], str]:
    calls: list[tuple] = []

    def fake(*argv: str) -> subprocess.CompletedProcess:
        calls.append(argv)
        if argv[:2] == ("pr", "list"):
            got = prs[argv[argv.index("--repo") + 1]]
            if got is None:
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 502")
            return subprocess.CompletedProcess(argv, 0, json.dumps(got), "")
        if argv[0] == "api":
            return subprocess.CompletedProcess(argv, 0, json.dumps(rules[argv[1].split("/")[2]]), "")
        return subprocess.CompletedProcess(argv, merge[0], "", merge[1])

    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "p.yaml"
        f.write_text(yaml.safe_dump({"hold_labels": ["hold"], "groups": [
            {"owner": "o", "opened_since": "2027-01-01T00:00:00Z", "repositories": ["a", "b"]},
            {"owner": "p", "opened_since": "2027-01-01T00:00:00Z", "repositories": ["c"]}]}), "utf-8")
        old, am.gh, argv0, sys.argv = am.gh, fake, sys.argv, ["x", "--policy", str(f), "--owner", "o", *args]
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = am.main()
        finally:
            am.gh, sys.argv = old, argv0
    return code, [c for c in calls if c[:2] == ("pr", "merge")], out.getvalue()


print("the script")
code, merges, _ = run({"o/a": [pr(7), pr(8, isDraft=True)], "o/b": []}, {"a": CHECKS})
expect(code == 0 and merges == [("pr", "merge", "7", "--repo", "o/a", "--squash", "--auto",
                                 "--match-head-commit", f"{7:040d}")],
       "only the ready PR is set to merge, waiting for checks and pinned to its head")
code, merges, out = run({"o/a": [pr(7)], "o/b": [pr(9)]}, {"a": [], "b": CHECKS})
expect(code == 1 and [m[2] for m in merges] == ["9"] and "requires no status check" in out,
       "a repository whose main requires no check is refused, and the others still run")
code, merges, _ = run({"o/a": None, "o/b": [pr(9)]}, {"b": CHECKS})
expect(code == 1 and len(merges) == 1, "a repository that cannot be read fails the run, not the others")
code, merges, _ = run({"o/a": [pr(7)], "o/b": []}, {"a": CHECKS}, args=("--dry-run",))
expect(code == 0 and merges == [], "a dry run changes nothing")
code, merges, _ = run({"o/a": [pr(7)], "o/b": [pr(9)]}, {"b": CHECKS}, args=("--only", "b"))
expect(code == 0 and [m[2] for m in merges] == ["9"], "--only limits the run")
expect(run({}, {}, args=("--only", "zzz"))[0] == 1, "--only refuses a repository not in the policy")
code, merges, out = run({}, {}, args=("--only", "c", "--list-repositories"))
expect(code == 0 and out.strip() == "", "--only naming another owner's repository leaves this one nothing")
expect(run({"o/a": [pr(7)], "o/b": []}, {"a": CHECKS}, (1, "Pull request is not mergeable"))[0] == 0,
       "a conflict found at merge time is the author's, not a failure")
expect(run({"o/a": [pr(7)], "o/b": []}, {"a": CHECKS}, (1, "HTTP 403: Resource not accessible"))[0] == 1,
       "any other refusal fails the run")

print("controls/auto-merge.yaml")
real = am.load_policy(str(POLICY_FILE))
listed = [n for g in real.values() for n in g["repositories"]]
expect("inboxxhq-infra" not in listed, "infra, and so production, is never listed")
expect("ai-core" not in listed, "ai-core, whose changes void paid AI test passes, is never listed")
expect(len(set(listed)) == len(listed) and all(g["repositories"] for g in real.values()),
       "no repository twice, no empty group")
expect(all("needs-manual-review" in g["hold"] for g in real.values()),
       "the label the bump jobs use holds a PR here too")

print("cascade-reconcile.yaml")
wf = yaml.safe_load((ROOT / ".github/workflows/cascade-reconcile.yaml").read_text("utf-8"))
jobs = wf["jobs"]
expect(jobs["auto-merge"]["if"] == "${{ inputs.auto_merge_only }}", "auto-merge runs only when asked")
expect(jobs["plan"]["if"] == "${{ !inputs.auto_merge_only }}", "and then nothing is bumped")
expect("!inputs.auto_merge_only" in jobs["report"]["if"], "nor reported as a failed bump")
expect("inputs.auto_merge_only" in wf["concurrency"]["group"], "and it never queues behind the bumps")
expect(set(jobs["auto-merge"]["strategy"]["matrix"]["owner"]) == set(real), "one job per group")
steps = jobs["auto-merge"]["steps"]
expect(all(s.get("if") == "steps.policy.outputs.repositories != ''" for s in steps[2:]),
       "no token is minted for an empty list, which would reach every repository")
mint = next(s for s in steps if "ci-app-token" in s.get("uses", ""))["with"]
expect(mint["scope"] == "publish" and "steps.policy.outputs.repositories" in mint["repositories"],
       "the release bot's token reaches the listed repositories and no others")

print(f"{FAILS} failure(s)")
sys.exit(1 if FAILS else 0)
