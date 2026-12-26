#!/usr/bin/env python3
"""Does a frontend-core commit carry what an app already pins? The one answer every writer of
`.frontend-core-ref` asks before it moves a pin.

An app's `.frontend-core-ref` names ONE commit of frontend-core (`core_sha=`). Two writers move it:
cascade-reconcile.yaml re-announces frontend-core's tip to every app whose pin differs from it, and
the app's bump workflow (frontend-core-bump.yaml) writes whatever commit it was told. Neither asked
whether the new commit contains the old one. "Differs from the tip" is not "behind the tip":

  - a person may pin a commit that is not on main yet, because the app change needs it: on
    2026-12-24 inboxxhq-web-app #542 pinned 384a7846, the head of the open frontend-core #207. Every
    tip after that lacked it, so every bump the bot opened would have removed the core half of a
    merged app change. The bot opened web-app #543, #544, #546, #548, #549 and #552, each a revert,
    re-opened every time one was closed (the reconcile re-announces every pass);
  - two dispatches can run out of order, so a bump to an older tip is written after a newer one
    merged: inboxxhq-web-console #475 targets 3c4b476e while main already pins 6f9a8a26.

So a pin moves only to a commit that CARRIES it:

  - the target contains the pin (GitHub's compare says `ahead` or `identical`); or
  - the pin is a commit of a pull request that has since merged (squash or rebase give main new
    commits, so the pin itself is never an ancestor of main), and the target contains that merge.

Anything else holds the pin where it is and says why: the target is older (`behind`), the pin is a
commit of an open pull request (it moves once that merges), or the pin is on nothing main has. A
comparison that cannot be read holds too: a pin a day late is repaired by the next pass, a pin moved
backwards ships a revert to dev.

Subcommands (tokens from the environment: CORE_TOKEN reads frontend-core, CONSUMER_TOKEN reads and
writes the app's pull requests):

  check --core OWNER/REPO --pin SHA --target SHA
      prints carries=true|false and reason=... for $GITHUB_OUTPUT; exits 2 when it cannot tell.
  sweep --core OWNER/REPO --consumer OWNER/REPO --pin SHA [--keep BRANCH]
      closes every open chore/bump-frontend-core-* pull request whose target does not carry the
      pin main has now (merging it would move the pin backwards), with a comment saying so, and
      deletes its branch. The branch this run writes (--keep) is left alone.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

API = "https://api.github.com"
SHA = re.compile(r"^[0-9a-f]{40}$")
BUMP_BRANCH = "chore/bump-frontend-core-"
PIN_FILE = ".frontend-core-ref"


class Api:
    """Minimal GitHub REST client: one token per account, the same get() as cascade_reconcile.Api."""

    def __init__(self, tokens: dict[str, str]):
        self.tokens = {k.lower(): v for k, v in tokens.items() if v}

    def _call(self, owner: str, method: str, path: str, body: dict | None = None, raw: bool = False):
        token = self.tokens.get(owner.lower())
        if not token:
            raise RuntimeError(f"no token for account {owner!r}")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{API}{path}", data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github.raw" if raw else "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    out = r.read()
                    if raw:
                        return out.decode()
                    return json.loads(out) if out else {}
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if e.code in (403, 429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(2 ** attempt * 3)
                    continue
                raise
            except urllib.error.URLError:
                if attempt < 3:
                    time.sleep(2 ** attempt * 3)
                    continue
                raise
        return None

    def get(self, owner: str, path: str, raw: bool = False):
        return self._call(owner, "GET", path, raw=raw)

    def send(self, owner: str, method: str, path: str, body: dict | None = None):
        return self._call(owner, method, path, body)


def _contains(api, owner: str, repo: str, base: str, head: str) -> str | None:
    """GitHub's compare status of head against base ('ahead' = head contains base), None if unknown."""
    cmp = api.get(owner, f"/repos/{owner}/{repo}/compare/{base}...{head}?per_page=1")
    return (cmp or {}).get("status")


def verdict(api, core: str, pin: str, target: str) -> tuple[bool, str]:
    """(target carries pin, why). Raises when GitHub cannot be read: callers hold the pin then."""
    owner, repo = core.split("/", 1)
    if pin == target:
        return False, f"already pinned to {target[:9]}"
    status = _contains(api, owner, repo, pin, target)
    if status in ("ahead", "identical"):
        return True, f"{target[:9]} contains the pinned {pin[:9]}"
    if status == "behind":
        return False, (f"{target[:9]} is older than the pinned {pin[:9]}: moving there would take "
                       "commits back out of this app")
    if status is None:
        return False, (f"{pin[:9]} or {target[:9]} is not a commit of {core}; the pin stays until a "
                       "person re-pins it")
    # diverged: the pin has commits the target lacks. Landed through a pull request since?
    prs = api.get(owner, f"/repos/{owner}/{repo}/commits/{pin}/pulls") or []
    merged = [p for p in prs if p.get("merged_at") and p.get("merge_commit_sha")]
    for p in merged:
        if _contains(api, owner, repo, p["merge_commit_sha"], target) in ("ahead", "identical"):
            return True, (f"{target[:9]} contains {core}#{p['number']}, which landed the pinned "
                          f"{pin[:9]}")
    if merged:
        p = merged[0]
        return False, (f"the pinned {pin[:9]} landed in {core}#{p['number']} as "
                       f"{p['merge_commit_sha'][:9]}, which {target[:9]} does not contain yet")
    opened = [p for p in prs if p.get("state") == "open"]
    if opened:
        return False, (f"the pinned {pin[:9]} is a commit of the open {core}#{opened[0]['number']}, "
                       f"which {target[:9]} does not contain; the pin moves once it merges")
    return False, (f"the pinned {pin[:9]} is on no merged or open pull request and {target[:9]} does "
                   "not contain it; a person must choose the pin")


def pin_of(text: str) -> str | None:
    m = re.search(r"^core_sha=([0-9a-f]{40})\s*$", text or "", re.M)
    return m.group(1) if m else None


def sweep(api, core: str, consumer: str, pin: str, keep: str = "") -> list[str]:
    """Close every open frontend-core bump PR whose target does not carry `pin`. Returns log lines."""
    owner, repo = consumer.split("/", 1)
    log = []
    pulls = api.get(owner, f"/repos/{owner}/{repo}/pulls?state=open&per_page=100") or []
    for pr in pulls:
        head = pr.get("head") or {}
        branch = head.get("ref") or ""
        if not branch.startswith(BUMP_BRANCH) or branch == keep:
            continue
        if ((head.get("repo") or {}).get("full_name") or "").lower() != consumer.lower():
            continue  # a fork's branch is not the bot's
        n = pr["number"]
        target = pin_of(api.get(owner, f"/repos/{owner}/{repo}/contents/{PIN_FILE}?ref={head['sha']}",
                                raw=True) or "")
        if not target:
            log.append(f"#{n}: {PIN_FILE} on {branch} has no core_sha= line; left open")
            continue
        if target == pin:
            continue
        try:
            ok, why = verdict(api, core, pin, target)
        except Exception as e:  # noqa: BLE001 - unreadable: leave it, say so
            log.append(f"::warning::#{n}: cannot compare {target[:9]} with {pin[:9]} ({e}); left open")
            continue
        if ok:
            continue
        body = (f"Closed by frontend-core-bump: main pins `{pin[:9]}` now and this pull request "
                f"would move the pin to `{target[:9]}`, which does not carry it ({why}). Merging it "
                "would move `.frontend-core-ref` backwards. A bump to a commit that carries main's "
                "pin is opened on the next frontend-core update.")
        try:
            api.send(owner, "POST", f"/repos/{owner}/{repo}/issues/{n}/comments", {"body": body})
            api.send(owner, "PATCH", f"/repos/{owner}/{repo}/pulls/{n}", {"state": "closed"})
        except Exception as e:  # noqa: BLE001
            log.append(f"::warning::#{n}: could not close ({e})")
            continue
        try:
            api.send(owner, "DELETE", f"/repos/{owner}/{repo}/git/refs/heads/{branch}")
        except Exception as e:  # noqa: BLE001 - the closed PR is what matters
            log.append(f"::warning::#{n}: closed, but branch {branch} was not deleted ({e})")
        log.append(f"closed #{n} ({branch} -> {target[:9]}): {why}")
    return log


def _api_from_env(core: str, consumer: str = "") -> Api:
    tokens = {}
    if consumer:
        tokens[consumer.split("/", 1)[0]] = os.environ.get("CONSUMER_TOKEN", "")
    tokens[core.split("/", 1)[0]] = os.environ.get("CORE_TOKEN", "")
    return Api(tokens)


def _sha(v: str) -> str:
    if not SHA.match(v or ""):
        raise argparse.ArgumentTypeError(f"{v!r} is not a full 40-character commit SHA")
    return v


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--core", required=True)
    c.add_argument("--pin", type=_sha, required=True)
    c.add_argument("--target", type=_sha, required=True)
    s = sub.add_parser("sweep")
    s.add_argument("--core", required=True)
    s.add_argument("--consumer", required=True)
    s.add_argument("--pin", type=_sha, required=True)
    s.add_argument("--keep", default="")
    args = ap.parse_args(argv)

    if args.cmd == "check":
        try:
            ok, why = verdict(_api_from_env(args.core), args.core, args.pin, args.target)
        except Exception as e:  # noqa: BLE001
            print(f"::error::cannot tell whether {args.target[:9]} carries the pinned "
                  f"{args.pin[:9]} ({e}); the pin is left where it is", file=sys.stderr)
            return 2
        print(f"carries={'true' if ok else 'false'}")
        print(f"reason={why}")
        return 0
    for line in sweep(_api_from_env(args.core, args.consumer), args.core, args.consumer,
                      args.pin, args.keep):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
