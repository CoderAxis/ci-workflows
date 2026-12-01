#!/usr/bin/env python3
"""Refuse to pin dev to a commit older than the one dev already runs.

    GH_REPO_TOKEN=<token> python3 scripts/dev_pin_order.py \\
        --infra-root <infra clone> --service <service> --commit <sha> --repo <owner/name>

Exit 0: pin (the build is newer than dev's pin, the same commit, or the order cannot be told).
Exit 10: do not pin (dev already runs a commit that contains this one).

WHY. deploy-reusable.yaml pins the dev overlay to whatever its build produced, and two runs of one
service can finish out of order. On 2026-12-01 org-bff #400's main run failed in CodeBuild (the
syft installer could not be downloaded) and was rerun; #401 merged in between and pinned its
newer commit at 09:26Z; the rerun of the older run finished at 09:29Z and pinned the older commit
over it, and dev dropped #401 on the host's next pass. Nothing in the pipeline compared the two.
A rerun of an old run, a slow build overtaken by a fast one, and a re-triggered deploy are all the
same shape.

WHAT IT COMPARES. The commit behind dev's current pin is read from the infra repository: the
digest in the overlay's gitops-managed block, then the release record (releases/<service>-*.json,
written by scripts/write-release-metadata.sh in the same commit as the pin) whose image_ref names
that digest. The two commits are then ordered by the GitHub compare API on the service repository,
because the build job checks the service out at depth 1 and has no history to ask git.

WHICH WAY IT FAILS. Open. Every answer other than "this build is behind dev's pin" pins, as the
pipeline always did: no managed digest (first pin, or a tag pin), no release record for it, a
compare error, a diverged history. A guard that refused on a blip would leave a good build
unpinned, which is the failure the clone retry in the same step exists to prevent. Only a definite
"behind" holds the pin back, and then nothing is lost: dev already runs a commit that contains it.

Rolling dev back on purpose is not this path. That is scripts/rollback.sh in the infra
repository, which re-pins a digest that already ran and records why.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

PIN = 0
SKIP = 10

BEGIN_MARK = "# BEGIN gitops-managed image"
END_MARK = "# END gitops-managed image"

Compare = Callable[[str, str], str]


def overlay_path(infra_root: Path, service: str, env: str) -> Optional[Path]:
    """The overlay scripts/gitops-set-image.sh writes for service in env, or None."""
    for kind in ("services", "frontends"):
        path = infra_root / kind / service / "overlays" / env / "kustomization.yaml"
        if path.is_file():
            return path
    return None


def pinned_digest(infra_root: Path, service: str, env: str = "dev") -> Optional[str]:
    """The sha256 digest inside the overlay's gitops-managed block, or None."""
    path = overlay_path(infra_root, service, env)
    if path is None:
        return None
    inside = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith(BEGIN_MARK):
            inside = True
            continue
        if line.startswith(END_MARK):
            break
        if inside and line.startswith("digest:"):
            value = line.split(":", 1)[1].strip().strip("'\"")
            return value if value.startswith("sha256:") else None
    return None


def pinned_commit(infra_root: Path, service: str, digest: str) -> Optional[str]:
    """The source commit of the newest release record whose image is digest, or None.

    The glob also matches longer service names that share the prefix (org-bff-worker for org-bff),
    so the record's own service field decides.
    """
    best: Optional[tuple[str, str]] = None
    for path in sorted((infra_root / "releases").glob(f"{service}-*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("service") != service:
            continue
        if not str(record.get("image_ref", "")).endswith("@" + digest):
            continue
        commit = str(record.get("source_commit") or "").strip()
        if not commit:
            continue
        created = str(record.get("created_at") or "")
        if best is None or created > best[0]:
            best = (created, commit)
    return best[1] if best else None


def decide(current: Optional[str], new: str, compare: Compare) -> tuple[int, str, str]:
    """(exit code, annotation level, message) for pinning new over current."""
    short_new = new[:9]
    if not current:
        return PIN, "notice", f"no release record names dev's current pin; pinning {short_new}"
    short_cur = current[:9]
    if current == new:
        return PIN, "notice", f"dev's pin is already built from {short_new}; pinning the rebuild"
    try:
        status = compare(current, new)
    except Exception as exc:  # noqa: BLE001 - fail open on any error, see the module docstring
        return PIN, "warning", (
            f"could not order {short_new} against dev's {short_cur} ({exc}); pinning as before"
        )
    if status == "behind":
        return SKIP, "notice", (
            f"dev already runs {short_cur}, which contains this build's {short_new}; "
            "not pinning an older commit over it (scripts/rollback.sh in the infra repo rolls back on purpose)"
        )
    if status in ("ahead", "identical"):
        return PIN, "notice", f"{short_new} is newer than dev's {short_cur}; pinning"
    return PIN, "warning", (
        f"{short_new} and dev's {short_cur} compare as {status!r}, not ahead or behind; pinning as before"
    )


def github_compare(repo: str, token: str, api_url: str) -> Compare:
    """compare(base, head) -> the compare API's status: ahead, behind, identical or diverged."""

    def compare(base: str, head: str) -> str:
        url = f"{api_url.rstrip('/')}/repos/{repo}/compare/{base}...{head}?per_page=1"
        request = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        last: Exception = RuntimeError("no attempt made")
        for _ in range(2):
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return str(json.load(response).get("status", ""))
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                last = exc
        raise last

    return compare


def main(argv: Optional[list[str]] = None, compare: Optional[Compare] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--infra-root", required=True, type=Path)
    parser.add_argument("--service", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--repo", required=True, help="owner/name of the service repository")
    parser.add_argument("--env", default="dev")
    args = parser.parse_args(argv)

    # The same normalisation scripts/gitops-set-image.sh applies to the name it is given.
    service = args.service[len("inboxxhq-"):] if args.service.startswith("inboxxhq-") else args.service
    digest = pinned_digest(args.infra_root, service, args.env)
    current = pinned_commit(args.infra_root, service, digest) if digest else None
    if compare is None:
        compare = github_compare(
            args.repo,
            os.environ.get("GH_REPO_TOKEN", ""),
            os.environ.get("GITHUB_API_URL", "https://api.github.com"),
        )
    code, level, message = decide(current, args.commit, compare)
    print(f"::{level}::dev pin order: {message}")
    return code


if __name__ == "__main__":
    sys.exit(main())
