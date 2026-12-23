#!/usr/bin/env python3
"""Turn on auto-merge for people's pull requests, so a green CI is what merges them.

  GH_TOKEN=<release bot token> python3 scripts/auto_merge.py --policy controls/auto-merge.yaml \
    --owner InboxxHQ-CoderAxis
  python3 scripts/auto_merge.py --policy controls/auto-merge.yaml \
    --owner CoderAxis --list-repositories

GitHub does the waiting: a PR with auto-merge on merges when its required checks pass, and never
before. That holds only where the default branch requires a check, so a repository that requires
none is refused before any of its PRs is touched.

Left alone: drafts, held labels, PRs opened before the group's `opened_since`, forks, PRs into any
other branch, and PRs opened by a bot (the bump jobs decide those themselves, and withhold
auto-merge from a major bump or a failed gate on purpose).

The release bot does it, not GITHUB_TOKEN: a merge made with a run's own token starts no workflow,
so main would move and nothing would be built or deployed. Each merge is pinned to the head commit
read here.

Exit 1 when a repository could not be read or requires no check, or a PR was refused for a reason
other than a conflict or a newer push; the other repositories are still processed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import yaml

FIELDS = "number,isDraft,headRefOid,createdAt,author,labels,isCrossRepository,autoMergeRequest,mergeable"


def when(text: str) -> datetime:
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"{text!r} has no time zone")
    return t


def load_policy(path: str) -> dict[str, dict]:
    """owner -> its group. One group per owner, because a bot token is minted per owner."""
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    hold = {x.lower() for x in doc["hold_labels"]}
    groups = {g["owner"]: {"owner": g["owner"], "since": when(g["opened_since"]), "hold": hold,
                           "repositories": g["repositories"]} for g in doc["groups"]}
    if len(groups) != len(doc["groups"]):
        raise ValueError(f"{path}: an owner has two groups")
    return groups


def decide(pr: dict, policy: dict) -> tuple[bool, str]:
    """(turn auto-merge on?, reason) for one open PR."""
    author = pr.get("author") or {}
    if pr.get("autoMergeRequest"):
        return False, "auto-merge is already on"
    if pr.get("isDraft"):
        return False, "draft"
    if pr.get("isCrossRepository"):
        return False, "from a fork"
    if author.get("is_bot") or not author.get("login"):
        return False, "opened by a bot or an unknown author"
    held = sorted(x["name"] for x in pr.get("labels") or [] if x["name"].lower() in policy["hold"])
    if held:
        return False, f"held by label {', '.join(held)}"
    if when(pr["createdAt"]) < policy["since"]:
        return False, "opened before auto-merge was introduced"
    if pr.get("mergeable") == "CONFLICTING":
        return False, "conflicts with the base branch; a person must resolve it"
    return True, "ready"


def gh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")


def read(*args: str) -> object:
    p = gh(*args)
    if p.returncode != 0:
        raise RuntimeError((p.stderr.strip() or p.stdout.strip()).replace("\n", " "))
    return json.loads(p.stdout)


def requires_a_check(repo: str, base: str) -> bool:
    rules = read("api", f"repos/{repo}/rules/branches/{base}")
    return any(r.get("type") == "required_status_checks"
               and (r.get("parameters") or {}).get("required_status_checks") for r in rules)


def enable(repo: str, pr: dict) -> tuple[str, str]:
    """('on'|'waiting'|'failed', detail)."""
    p = gh("pr", "merge", str(pr["number"]), "--repo", repo, "--squash", "--auto",
           "--match-head-commit", pr["headRefOid"])
    if p.returncode == 0:
        return "on", "merges when its required checks pass"
    err = (p.stderr.strip() or p.stdout.strip()).replace("\n", " ")
    low = err.lower()
    # Facts about the PR, not faults here: it conflicts, or its author pushed since it was read.
    if "not mergeable" in low or "conflict" in low or "head branch was modified" in low \
            or "head sha" in low:
        return "waiting", err
    return "failed", err


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", required=True)
    ap.add_argument("--owner", required=True)
    ap.add_argument("--only", default="", help="space-separated repository names")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--list-repositories", action="store_true")
    a = ap.parse_args()
    groups = load_policy(a.policy)
    policy = groups[a.owner]
    names = policy["repositories"]
    only = a.only.split()
    unknown = sorted(set(only) - {n for g in groups.values() for n in g["repositories"]})
    if unknown:
        print(f"::error::not in {a.policy}: {', '.join(unknown)}")
        return 1
    if only:
        names = [n for n in names if n in only]
    if a.list_repositories:
        print(" ".join(names))
        return 0

    rows, failed = [], 0
    for name in names:
        repo = f"{policy['owner']}/{name}"
        try:
            prs = read("pr", "list", "--repo", repo, "--base", "main", "--state", "open",
                       "--limit", "200", "--json", FIELDS)
            ready = []
            for pr in prs:
                go, reason = decide(pr, policy)
                print(f"{name}#{pr['number']}: {reason}")
                if go:
                    ready.append(pr)
            if not ready:
                continue
            if not requires_a_check(repo, "main"):
                raise RuntimeError("main requires no status check, so a merge would not wait for CI")
        except RuntimeError as e:
            failed += 1
            print(f"::error title={name}::{e}")
            rows.append((name, "-", "failed", str(e)))
            continue
        for pr in ready:
            result, detail = ("would turn on", "dry run") if a.dry_run else enable(repo, pr)
            if result == "failed":
                failed += 1
                print(f"::error title={name}#{pr['number']} not set to merge::{detail}")
            else:
                print(f"{name}#{pr['number']}: {result}: {detail}")
            rows.append((name, f"#{pr['number']}", result, detail))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### Pull requests set to merge when green\n\n")
            if rows:
                f.write("| repository | PR | result | detail |\n| -- | -- | -- | -- |\n")
                f.writelines(f"| {n} | {p} | {r} | {d} |\n" for n, p, r, d in rows)
            else:
                f.write("None new.\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
