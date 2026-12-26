#!/usr/bin/env python3
"""Keep platform-contracts' OpenAPI bundle a copy of the contract registry (openapi-bundle-sync.yaml).

  python3 scripts/openapi_bundle_sync.py open --contracts <checkout> --registry <checkout> \
    --repo coderaxis/platform-contracts [--dry-run]
  python3 scripts/openapi_bundle_sync.py merge --repo coderaxis/platform-contracts

WHY. openapi/services/<domain>/inboxxhq-<service>/openapi.json in platform-contracts is a copy of
<service>/latest.json in the registry (ADR-0047), and platform-contracts' `OpenAPI bundle drift`
job holds the two equal. Services publish to the registry on every merged spec change, but nothing
copied a publication into the bundle: every one turned that job red until someone ran the generator
by hand (platform-contracts #323, #324, #325, #327 and #330 on 2026-12-25 alone).

open    Called after a publication. The workflow has already run platform-contracts' own generator
        in --contracts, so the mapping from bundle entry to registry file is the one the drift job
        checks with; this script never maps anything itself. It commits what the generator changed
        onto BRANCH, on top of the default branch, and opens or refreshes the one sync PR. When the
        generator changed nothing, the bundle already matches the registry: an open sync PR is
        superseded, so it is closed and its branch deleted.

merge   Run as a job of the sync PR's own CI run, `needs:` that run's checks, so it starts only once
        they passed. platform-contracts' main requires no check, which is why GitHub's auto-merge is
        not used: with nothing required it merges at once, before CI (the trap order-core #122 hit).
        It merges only the release bot's PR on BRANCH, only at the commit the checks ran on, and
        only when every file it changes is an existing bundle entry.

Exit 1 when the generator left anything but bundle entries changed, or a GitHub call failed for a
reason other than a newer push or a conflict, which are facts about the PR rather than faults here.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ENTRY = re.compile(r"^openapi/services/[^/]+/(?P<wrapper>[^/]+)/openapi\.json$")
BRANCH = "chore/openapi-bundle-sync"
BOT = "coderaxis-release-bot[bot]"
BOT_EMAIL = "coderaxis-release-bot[bot]@users.noreply.github.com"
TITLE_SERVICES = 3
PAGE = 100
# What git says when the branch moved between reading it and pushing: the client-side lease check
# (stale info) or the server's compare-and-swap on the ref. A permission or protection refusal is
# none of these and fails the job.
RACED = re.compile(r"stale info|cannot lock ref|failed to update ref|incorrect old value")


class Refused(Exception):
    """A state this job must not act on. Exit 1 with the message."""


def git(repo: Path, *args: str, env: dict | None = None) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                       env={**os.environ, **env} if env else None)
    if p.returncode != 0:
        raise Refused(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()}")
    return p.stdout


def gh(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")


def gh_json(*args: str) -> object:
    p = gh(*args)
    if p.returncode != 0:
        raise Refused(f"gh {' '.join(args[:3])}: {(p.stderr or p.stdout).strip()}")
    return json.loads(p.stdout or "null")


def changed_entries(contracts: Path) -> list[str]:
    """Bundle entries the generator rewrote. Anything else changed is refused, not committed."""
    entries, other = [], []
    for line in git(contracts, "status", "--porcelain=v1", "--untracked-files=all").splitlines():
        status, path = line[:2], line[3:]
        if status == " M" and ENTRY.match(path):
            entries.append(path)
        else:
            other.append(line.strip())
    if other:
        raise Refused("the generator left changes that are not existing bundle entries, so this job "
                      f"will not commit them: {other}")
    return sorted(entries)


def describe(entry: str, registry: Path) -> dict:
    """Service, version and source commit of the registry file an entry now copies."""
    wrapper = ENTRY.match(entry)["wrapper"]
    service = wrapper.removeprefix("inboxxhq-")
    row = {"entry": entry, "service": service, "version": "", "source": ""}
    version = registry / service / "VERSION"
    if version.is_file():
        row["version"] = version.read_text(encoding="utf-8").strip()
    provenance = registry / service / "provenance.json"
    if provenance.is_file():
        try:
            doc = json.loads(provenance.read_text(encoding="utf-8"))
            row["version"] = row["version"] or str(doc.get("version", ""))
            if doc.get("source_repo") and doc.get("source_sha"):
                row["source"] = f"{doc['source_repo']}@{str(doc['source_sha'])[:12]}"
        except (ValueError, AttributeError):
            pass
    return row


def title(rows: list[dict]) -> str:
    names = [f"{r['service']} {r['version']}".strip() for r in rows]
    what = ", ".join(names) if len(names) <= TITLE_SERVICES else f"{len(names)} services"
    return f"chore(openapi): sync the bundle with the registry ({what})"


def body(rows: list[dict], registry_repo: str, registry_sha: str) -> str:
    lines = [
        f"The contract registry ({registry_repo} at `{registry_sha[:12]}`) published contracts that "
        "platform-contracts' OpenAPI bundle did not carry yet. This copies them with "
        "`tooling/generators/sync_openapi_bundle.py`, the generator the `OpenAPI bundle drift` check "
        "runs.",
        "",
        "| Bundle entry | Registry version | Published from |",
        "| --- | --- | --- |",
    ]
    lines += [f"| `{r['entry']}` | {r['version'] or '?'} | {r['source'] or '?'} |" for r in rows]
    lines += [
        "",
        "Opened by `openapi-bundle-sync.yaml` (coderaxis/ci-workflows) after a registry publication. "
        "This PR's own CI merges it once its checks pass, so it needs nothing from a person. A newer "
        "publication replaces this branch; the PR closes itself once main already matches the "
        "registry.",
    ]
    return "\n".join(lines)


def open_pr(repo: str, branch: str) -> dict | None:
    prs = gh_json("pr", "list", "--repo", repo, "--head", branch, "--state", "open",
                  "--json", "number,url,headRefOid")
    return prs[0] if prs else None


def remote_head(contracts: Path, branch: str) -> str:
    out = git(contracts, "ls-remote", "origin", f"refs/heads/{branch}").split()
    return out[0] if out else ""


def cmd_open(a: argparse.Namespace) -> int:
    contracts, registry = Path(a.contracts), Path(a.registry)
    entries = changed_entries(contracts)
    registry_sha = git(registry, "rev-parse", "HEAD").strip()
    current = None if a.dry_run else open_pr(a.repo, a.branch)

    if not entries:
        print("The bundle already matches the registry; nothing to sync.")
        if current:
            gh_json("api", "-X", "PATCH", f"repos/{a.repo}/pulls/{current['number']}",
                    "-f", "state=closed")
            print(f"::notice title=Sync PR closed::#{current['number']} is superseded: main already "
                  f"matches the registry at {registry_sha[:12]}.")
        if not a.dry_run and remote_head(contracts, a.branch):
            git(contracts, "push", "origin", "--delete", a.branch)
        return 0

    rows = [describe(e, registry) for e in entries]
    t, b = title(rows), body(rows, a.registry_repo, registry_sha)
    print(t)
    for r in rows:
        print(f"  ~ {r['entry']} -> {r['service']} {r['version']}")

    git(contracts, "checkout", "-B", a.branch)
    git(contracts, "add", "--", *entries)
    # Author and committer set outright, not through user.name: an inherited GIT_AUTHOR_* would win
    # over config, and the commit must read as the bot's whatever the runner's environment holds.
    git(contracts, "commit", "--quiet", "-m", t, "-m", b,
        env={"GIT_AUTHOR_NAME": BOT, "GIT_AUTHOR_EMAIL": BOT_EMAIL,
             "GIT_COMMITTER_NAME": BOT, "GIT_COMMITTER_EMAIL": BOT_EMAIL})
    if a.dry_run:
        print("::notice title=Dry run::would push the commit above to "
              f"{a.repo}:{a.branch} and open or refresh its PR.")
        print(git(contracts, "show", "--stat", "--format=%s", "HEAD"))
        return 0

    # Pushed only when the branch does not already hold this exact tree: a re-run after the same
    # publication would otherwise restart the PR's CI for nothing.
    lease = remote_head(contracts, a.branch)
    if lease and current:
        git(contracts, "fetch", "--quiet", "--depth=1", "origin", f"refs/heads/{a.branch}")
        if git(contracts, "rev-parse", "FETCH_HEAD^{tree}") == git(contracts, "rev-parse", "HEAD^{tree}"):
            print(f"#{current['number']} already carries this sync; nothing to push.")
            return 0
    p = subprocess.run(["git", "-C", str(contracts), "push", "--quiet",
                        f"--force-with-lease=refs/heads/{a.branch}:{lease}",
                        "origin", f"HEAD:refs/heads/{a.branch}"], capture_output=True, text=True)
    if p.returncode != 0:
        err = (p.stderr or p.stdout).strip()
        if RACED.search(err):
            # Another sync wrote the branch since it was read. It ran the same generator against a
            # registry at least as new, and the drift check judges whatever the branch now holds.
            print(f"::notice title=Branch moved::{a.branch} changed while this ran; leaving it to "
                  f"the newer sync. {err}")
            return 0
        raise Refused(f"push to {a.repo}:{a.branch}: {err}")

    if current:
        gh_json("api", "-X", "PATCH", f"repos/{a.repo}/pulls/{current['number']}",
                "-f", f"title={t}", "-f", f"body={b}")
        print(f"::notice title=Sync PR refreshed::{current['url']}")
    else:
        p = gh("pr", "create", "--repo", a.repo, "--base", a.base, "--head", a.branch,
               "--title", t, "--body", b)
        if p.returncode != 0:
            raise Refused(f"gh pr create: {(p.stderr or p.stdout).strip()}")
        print(f"::notice title=Sync PR opened::{p.stdout.strip()}")
    return 0


def cmd_merge(a: argparse.Namespace) -> int:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pr = event.get("pull_request") or {}
    if not pr:
        raise Refused("merge runs only on a pull_request event")
    number, head = pr["number"], pr["head"]["sha"]
    if pr["head"]["ref"] != a.branch or (pr.get("user") or {}).get("login") != a.bot:
        print(f"::notice title=Not the sync PR::#{number} is not {a.bot}'s PR on {a.branch}; "
              "left to a person.")
        return 0

    live = gh_json("api", f"repos/{a.repo}/pulls/{number}")
    if live.get("state") != "open" or live.get("draft"):
        print(f"#{number} is {live.get('state')}{' (draft)' if live.get('draft') else ''}; nothing to merge.")
        return 0
    if live["head"]["sha"] != head:
        print(f"::notice title=Newer push::#{number} moved past {head[:12]}, the commit these checks "
              "passed on; its newer run decides.")
        return 0

    # One page, and a full page refused: the bundle has a few dozen entries, so a sync PR changing
    # PAGE files is not one this job should be reading partially.
    files = gh_json("api", f"repos/{a.repo}/pulls/{number}/files?per_page={PAGE}")
    stray = [f"{f['filename']} ({f['status']})" for f in files
             if f["status"] != "modified" or not ENTRY.match(f["filename"])]
    if not files or stray or len(files) >= PAGE:
        raise Refused(f"#{number} changes more than existing bundle entries, so it is not merged "
                      f"without a person: {stray or f'{len(files)} files'}")

    p = gh("pr", "merge", str(number), "--repo", a.repo, "--squash",
           "--match-head-commit", head,
           "--subject", f"{live['title']} (#{number})",
           "--body", f"Copies {len(files)} bundle entr{'y' if len(files) == 1 else 'ies'} from the "
                     "contract registry. Merged by openapi-bundle-sync.yaml after this PR's checks passed.")
    if p.returncode != 0:
        err = (p.stderr or p.stdout).strip().replace("\n", " ")
        low = err.lower()
        if "not mergeable" in low or "conflict" in low or "head branch was modified" in low \
                or "head sha" in low:
            print(f"::notice title=#{number} not merged::{err}. The next publication rebuilds the "
                  "branch on the current main.")
            return 0
        raise Refused(f"gh pr merge {number}: {err}")
    # gh prints nothing on success, so the state is read back rather than assumed.
    if not gh_json("api", f"repos/{a.repo}/pulls/{number}").get("merged"):
        raise Refused(f"gh pr merge {number} reported success, but GitHub does not show it merged")
    print(f"::notice title=Sync PR merged::#{number} at {head[:12]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("open")
    o.add_argument("--contracts", required=True, help="platform-contracts checkout, generator already run")
    o.add_argument("--registry", required=True, help="registry checkout the generator read")
    o.add_argument("--repo", required=True, help="owner/name of the contracts repository")
    o.add_argument("--registry-repo", default="InboxxHQ-CoderAxis/inboxxhq-api-contracts")
    o.add_argument("--base", default="main")
    o.add_argument("--branch", default=BRANCH)
    o.add_argument("--dry-run", action="store_true")
    m = sub.add_parser("merge")
    m.add_argument("--repo", required=True)
    m.add_argument("--branch", default=BRANCH)
    m.add_argument("--bot", default=BOT)
    a = ap.parse_args(argv)
    try:
        return cmd_open(a) if a.cmd == "open" else cmd_merge(a)
    except Refused as e:
        print(f"::error title=OpenAPI bundle sync::{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
