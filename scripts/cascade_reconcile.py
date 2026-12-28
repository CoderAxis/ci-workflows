#!/usr/bin/env python3
"""Plan the cascade reconcile: every consumer whose pins lag the newest platform release.

The release fan-out (module-release.yaml, content-fanout.yaml) is the FAST path: a release bumps
the consumers the artifact graph names, once. It cannot repair anything it did not do:

  - a bump job that failed (a build break fixed later, a runner reaped mid-job, a cancelled run)
    is never retried, so that consumer stays on the old version until the NEXT release;
  - an edge added to a go.mod after the graph was last generated is invisible to the fan-out, so
    that consumer is never bumped at all (2026-11-18: org-core had five deployables pinning it
    and the graph named one; the others sat six minors behind);
  - a bump that was withheld under an older tier rule stays withheld.

This is the SLOW path that makes the fast one safe to trust. It reads GROUND TRUTH, not the
graph's edges: every catalogued repository's go.mod on its default branch, the newest semver tag
of every platform module, and every `.frontend-core-ref`. Anything behind becomes one bump per
consumer, all of its lagging modules moved together (a core and its -postgres adapter only build
together), gated exactly like a release bump by bump-module-pin.

The graph is still used for what it is right about: which repositories exist (nodes), which are
modules, their release order, and which consumers sit in a dependency cycle. Direct requires the
graph has no edge for are reported as drift so the graph gets regenerated.

COALESCING (controls/release-cascade.yaml). Since 2026-12 this is also the ONLY path by which a
release of a module NOT on the immediate list reaches its consumers: module-release.yaml opens
bump PRs itself for immediate modules alone. Per consumer, the lagging modules split in two:

  - immediate modules: one row right away, moving only them (the release fan-out's PR, re-made
    when that one failed or never opened). The batch never carries them, so the two kinds of PR
    never close each other and a red batch cannot hold an immediate module back.
  - every other module: one batch row, moving ALL of them at their newest release, but only
    once the OLDEST pending release among them is `coalesce_window_hours` old. Until then the
    consumer is reported as held. Nothing has to be recorded for this to work: the module's own
    GitHub Release is the record of when a pin became pending, and the consumer's go.mod on its
    default branch is the record of what it already has.

A module is pending from the first release newer than what the consumer already has OR what an
open bump branch already carries (`chore/bump-*`, pushed within --fresh-hours). So while a batch
PR is open, the next release starts a new window of its own instead of re-opening the batch at
every pass, and a consumer whose every lagging module is already in a fresh bump branch is left
alone rather than re-pushed (re-running its CI). A branch older than --fresh-hours no longer
counts, so a batch stuck red or in conflict is rebuilt on current main once per --fresh-hours.

Release times that cannot be read never hold a consumer back: an unknown age is treated as due.

WRITTEN AT THE NEWEST RELEASE, NOT THE PLANNED ONE (`refresh`). The plan reads every module's
newest tag once, at its start, and the bump jobs run after it, `max_parallel` at a time, so a row
can be written most of an hour after it was planned. On 2026-12-25 inboxxhq-auth-service's batch
was planned at 07:38Z, when auth-core's newest release was v0.36.1, and written at 08:23Z, after
the service had merged auth-core v0.37.0 and v0.38.0: the PR moved auth-core v0.38.0 -> v0.36.1.
So each bump job re-plans its own row just before it writes (`cascade_reconcile.py refresh`): it
reads each module's newest tag again and the go.mod it has just checked out, moves every module to
its newest release, and drops a module the consumer already has at or past that (or no longer
requires directly). A row with nothing left opens nothing. Every row the planner makes carries
`sources` (module path -> owner/repo) for this; a row without it, a vulnerability fix moving to
the lowest fixed release on purpose, is written as planned. A newest tag that cannot be read keeps
the planned version. bump-module-pin's guard then refuses any move at or below the go.mod, for
every caller, so even a refresh that could not read anything never writes a lower version.

FRONTENDS ARE RE-ANNOUNCED ONLY WHEN THE TIP CARRIES THEIR PIN. An app's `.frontend-core-ref` that
differs from frontend-core's tip is not necessarily behind it: on 2026-12-24 inboxxhq-web-app pinned
the head of an open frontend-core pull request its own change needed, and every pass re-announced
a tip without it, so the app's bump workflow opened a revert each time (web-app #543 to #552). The
tip is re-announced only when it contains the pin, or the merge of the pull request that carried it
(scripts/frontend_core_pin.py); otherwise the app is listed as held, with the reason. The app's bump
workflow (frontend-core-bump.yaml) asks the same question before it writes, for every sender.
Finding that pull request needs frontend-core's pull requests, which the read scope cannot see, so
the question is asked with FRONTEND_CORE_TOKEN (the release bot narrowed to reading frontend-core);
without it a pin that is off main is held as "cannot tell", never announced.

Inputs: --graph (artifact-graph.generated.json), --tokens (JSON {owner: token}, read scope),
--policy (controls/release-cascade.yaml; without it every consumer is due at once, the cascade as
it was before coalescing). Writes to --out: bumps.json (matrix rows), frontends.json, summary.md.
Exit 0 unless the plan itself could not be made; lag is data, not an error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release_cascade_policy as rcp  # noqa: E402  (one reader of controls/release-cascade.yaml)
import frontend_core_pin as fcp  # noqa: E402  (whether a commit carries an app's pin)

API = "https://api.github.com"
SEMVER = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
# Same shape module-release and the graph builder accept: optional `require`, then path + version.
REQUIRE = re.compile(r"^\s*(?:require\s+)?(github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s+(v\S+)(.*)$")
PLATFORM = re.compile(r"^github\.com/coderaxis/", re.I)
FRONTEND_CORE = "frontend-core"


class Api:
    def __init__(self, tokens: dict[str, str]):
        self.tokens = {k.lower(): v for k, v in tokens.items()}

    def get(self, owner: str, path: str, raw: bool = False):
        token = self.tokens.get(owner.lower())
        if not token:
            raise RuntimeError(f"no token for owner {owner!r}; mint one with extra-owners")
        req = urllib.request.Request(f"{API}{path}")
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github.raw" if raw else "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    body = r.read()
                    return body.decode() if raw else json.loads(body)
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


def semver_key(v: str):
    m = SEMVER.match(v)
    return tuple(map(int, m.groups())) if m else None


def latest_tag(api: Api, owner: str, repo: str) -> str | None:
    refs = api.get(owner, f"/repos/{owner}/{repo}/git/matching-refs/tags/v") or []
    best = None
    for ref in refs:
        tag = ref["ref"].rsplit("/", 1)[-1]
        k = semver_key(tag)
        if k and (best is None or k > best[0]):
            best = (k, tag)
    return best[1] if best else None


def parse_time(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat((value or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def release_times(api: Api, owner: str, repo: str) -> list[tuple[tuple, str, datetime]]:
    """(semver key, tag, published) for the module's newest 100 GitHub Releases.

    module-release.yaml creates a Release for every version it tags, right after tagging, so the
    publish time is when consumers could first have moved. 100 releases cover far more than any
    window; an older pending version only makes the consumer due sooner, never later.
    """
    out = []
    for rel in api.get(owner, f"/repos/{owner}/{repo}/releases?per_page=100") or []:
        tag = rel.get("tag_name") or ""
        k, when = semver_key(tag), parse_time(rel.get("published_at") or rel.get("created_at"))
        if k and when:
            out.append((k, tag, when))
    return out


def pending_since(times: list[tuple[tuple, str, datetime]], after: str) -> tuple[datetime, str] | None:
    """When the first release newer than `after` was published, and its tag; None if unknown."""
    a = semver_key(after)
    newer = [(when, tag) for k, tag, when in times if a is not None and k > a]
    return min(newer) if newer else None


def inflight_pins(api: Api, owner: str, repo: str, now: datetime, fresh: timedelta) -> dict[str, tuple[str, str]]:
    """module path (lower-cased) -> (version, branch) carried by a fresh `chore/bump-*` branch.

    Read from branches, not pull requests: the planner's token is the read scope, which has
    contents but not pull requests (vuln_reconcile.open_bump, 2026-11-24). bump-module-pin
    deletes its branch when the PR merges or is superseded, so a live, recently pushed bump branch
    is an open bump. Only pins AHEAD of the default branch matter to the caller, so a merged
    branch that was never deleted carries nothing it compares as newer.
    """
    out: dict[str, tuple[str, str]] = {}
    for ref in api.get(owner, f"/repos/{owner}/{repo}/git/matching-refs/heads/chore/bump-") or []:
        branch = (ref.get("ref") or "").removeprefix("refs/heads/")
        sha = (ref.get("object") or {}).get("sha") or ""
        if not branch or not sha:
            continue
        tip = api.get(owner, f"/repos/{owner}/{repo}/commits/{sha}") or {}
        when = parse_time(((tip.get("commit") or {}).get("committer") or {}).get("date"))
        if when is None or now - when >= fresh:
            continue
        gomod = api.get(owner, f"/repos/{owner}/{repo}/contents/go.mod?ref={urllib.parse.quote(sha)}",
                        raw=True)
        for mp, v in direct_requires(gomod or "").items():
            k = semver_key(v)
            if k and (mp not in out or k > semver_key(out[mp][0])):
                out[mp] = (v, branch)
    return out


def direct_requires(gomod: str) -> dict[str, str]:
    """module path (lower-cased) -> pinned version, direct platform requires only."""
    out: dict[str, str] = {}
    own = re.search(r"^module\s+(\S+)", gomod, re.M)
    own_path = own.group(1).lower() if own else ""
    for line in gomod.splitlines():
        m = REQUIRE.match(line)
        if not m or "// indirect" in m.group(3):
            continue
        path = m.group(1).lower()
        if PLATFORM.match(path) and path != own_path:
            out[path] = m.group(2)
    return out


def plan(graph: dict, api: Api, only: set[str], policy: rcp.Policy | None = None,
         now: datetime | None = None, fresh: timedelta = timedelta(hours=24),
         flush: bool = False, core_api=None) -> dict:
    """core_api: what reads frontend-core's commits AND pull requests for the carry check; `api`
    when None (the read scope, which sees no pull requests: a pin off main is then held)."""
    policy = policy or rcp.LEGACY
    now = now or datetime.now(timezone.utc)
    window = timedelta(hours=policy.window_hours)
    nodes: dict = graph.get("nodes") or {}
    consumers_map: dict = graph.get("consumers") or {}
    unorderable = set(graph.get("unorderable") or [])
    level_of = {n: i for i, lvl in enumerate(graph.get("release_order") or []) for n in lvl}

    def repo_of(node: dict) -> tuple[str, str] | None:
        r = node.get("repository") or {}
        return (r["organization"], r["name"]) if r.get("organization") and r.get("name") else None

    # Every platform module with a published semver release.
    modules: dict[str, dict] = {}
    for name, node in nodes.items():
        mp = (node.get("module_path") or "").lower()
        ref = repo_of(node)
        if not mp or not ref:
            continue
        tag = latest_tag(api, *ref)
        if tag:
            modules[mp] = {"name": name, "short": mp.rsplit("/", 1)[-1], "latest": tag,
                           "path": node["module_path"], "level": level_of.get(name, 0), "ref": ref}

    times_cache: dict[str, list] = {}

    def times_of(mod: dict) -> list:
        if mod["path"] not in times_cache:
            times_cache[mod["path"]] = release_times(api, *mod["ref"])
        return times_cache[mod["path"]]

    def row(name: str, node: dict, ref: tuple[str, str], moves: list, requires: list[str],
            lane: str, note: str) -> dict:
        moves = sorted(moves, key=lambda m: (m[0], m[1]["path"]))
        _, primary, _ = moves[0]
        return {
            "repository": f"{ref[0]}/{ref[1]}",
            "name": name,
            "lane": lane,
            "kind": node.get("type", ""),
            "service": node.get("service", ""),
            "module": primary["path"],
            "version": primary["latest"],
            "short": primary["short"],
            "companions": " ".join(f"{m['path']}@{m['latest']}" for _, m, _ in moves[1:]),
            "requires": sorted(requires),
            "moves": [f"{m['short']} {p} -> {m['latest']}" for _, m, p in moves],
            "note": note,
            # Where each module's newest release is read again when the row is written (refresh).
            "sources": {m["path"]: f"{m['ref'][0]}/{m['ref'][1]}" for _, m, _ in moves},
        }

    bumps, drift, skipped, frontends, held, inflight_skipped = [], [], [], [], [], []
    frontends_held: list[dict] = []
    for name, node in sorted(nodes.items()):
        if only and name not in only:
            continue
        ref = repo_of(node)
        if not ref or node.get("type") == "content":
            continue
        gomod = api.get(ref[0], f"/repos/{ref[0]}/{ref[1]}/contents/go.mod", raw=True)
        if gomod is None:
            continue
        pins = direct_requires(gomod)
        moves, requires = [], []
        for mp, pinned in pins.items():
            mod = modules.get(mp)
            if not mod:
                continue
            requires.append(mod["path"])
            if name not in (consumers_map.get(mod["name"]) or []):
                drift.append(f"{name} requires {mod['name']} but the graph has no edge")
            have, want = semver_key(pinned), semver_key(mod["latest"])
            if have is None:
                skipped.append(f"{name}: {mod['name']} pinned at {pinned} (not a release tag)")
                continue
            if have < want:
                moves.append((mod["level"], mod, pinned))
        if not moves:
            continue
        if name in unorderable:
            skipped.append(f"{name}: sits in a dependency cycle; withheld like the release fan-out")
            continue

        inflight = inflight_pins(api, ref[0], ref[1], now, fresh)

        def carried(mod: dict) -> str | None:
            """The newer version a fresh bump branch already carries for this module, if any."""
            v = inflight.get(mod["path"].lower())
            return v[0] if v else None

        def covered(mod: dict) -> bool:
            v = carried(mod)
            return v is not None and semver_key(v) >= semver_key(mod["latest"])

        immediate = [m for m in moves if policy.is_immediate(m[1]["path"])]
        batch = [m for m in moves if not policy.is_immediate(m[1]["path"])]

        if immediate and not all(covered(m[1]) for m in immediate):
            bumps.append(row(name, node, ref, immediate, requires, "immediate",
                             "**Immediate module.** Listed under `immediate_modules` in "
                             "ci-workflows `controls/release-cascade.yaml`, so it is bumped as soon "
                             "as it is released and never waits for a batch."))

        pending = [m for m in batch if not covered(m[1])]
        if not pending:
            if batch:
                inflight_skipped.append(f"{name}: every lagging module is already in a fresh bump branch")
            continue
        if flush or window <= timedelta(0):
            oldest = None
        else:
            # Pending from the first release past what the consumer has OR what an open bump
            # branch already carries, whichever is newer.
            ages = []
            for _, mod, pinned in pending:
                after = carried(mod) or pinned
                ages.append((pending_since(times_of(mod), after), mod))
            if any(a is None for a, _ in ages):
                oldest = None  # an age that cannot be read never holds a consumer back
            else:
                (when, tag), mod = min(ages, key=lambda a: a[0])
                oldest = (when, tag, mod)
                if now - when < window:
                    held.append({"repository": f"{ref[0]}/{ref[1]}", "name": name,
                                 "moves": [f"{m['short']} {p} -> {m['latest']}" for _, m, p in pending],
                                 "oldest": f"{mod['short']} {tag}", "since": when.isoformat(),
                                 "due": (when + window).isoformat()})
                    continue
        note = ("**Coalesced bump.** Library releases reach this repository in at most one "
                f"pull request per {policy.window_hours:g} h (ci-workflows "
                "`controls/release-cascade.yaml`); this one carries every module released "
                "meanwhile, each at its newest version.")
        if oldest:
            when, tag, mod = oldest
            note += f" Oldest pending release: `{mod['short']}` {tag}, published {when.isoformat()}."
        bumps.append(row(name, node, ref, batch, requires, "batch", note))

    # Shared source consumed by checkout: compare each consumer's pinned commit with the tip, and
    # re-announce the tip only when it CARRIES that commit (scripts/frontend_core_pin.py). A pin
    # that differs from the tip is not necessarily behind it: an app may pin an open frontend-core
    # pull request its own change needs, and re-announcing the tip then opens a revert every pass.
    fc = nodes.get(FRONTEND_CORE)
    if fc and repo_of(fc) and (not only or only & set(consumers_map.get(FRONTEND_CORE) or [])):
        owner, repo = repo_of(fc)
        head = (api.get(owner, f"/repos/{owner}/{repo}/commits/HEAD") or {}).get("sha")
        for name in consumers_map.get(FRONTEND_CORE) or []:
            if only and name not in only:
                continue
            cref = repo_of(nodes.get(name) or {})
            if not cref or not head:
                continue
            # Nothing deploys a tool, and it has no workflow to hear this: the dispatch was accepted
            # and reached nobody, every hour. Whoever builds it moves its pin (content-fanout.yaml).
            if nodes[name].get("type") == "tool":
                skipped.append(f"{name}: a tool, which moves its own frontend-core pin")
                continue
            pin = api.get(cref[0], f"/repos/{cref[0]}/{cref[1]}/contents/.frontend-core-ref", raw=True) or ""
            m = re.search(r"^core_sha=([0-9a-f]{40})", pin, re.M)
            if not m:
                skipped.append(f"{name}: .frontend-core-ref has no core_sha= line")
            elif m.group(1) != head:
                try:
                    ok, why = fcp.verdict(core_api or api, f"{owner}/{repo}", m.group(1), head)
                except Exception as e:  # noqa: BLE001 - unreadable: hold, never announce blind
                    ok, why = False, f"cannot tell whether the tip carries the pin ({e})"
                if ok:
                    frontends.append({"repository": f"{cref[0]}/{cref[1]}", "name": name,
                                      "pinned": m.group(1), "sha": head})
                else:
                    frontends_held.append({"repository": f"{cref[0]}/{cref[1]}", "name": name,
                                           "pinned": m.group(1), "sha": head, "why": why})

    bumps.sort(key=lambda b: (min(level_of.get(b["name"], 0), 99), b["repository"],
                              b["lane"] != "immediate"))
    return {"bumps": bumps, "frontends": frontends, "frontends_held": frontends_held,
            "drift": sorted(set(drift)),
            "skipped": skipped, "modules": len(modules), "held": held,
            "inflight": inflight_skipped, "window_hours": policy.window_hours}


def refresh(row: dict, gomod: str, api: Api | None) -> tuple[dict | None, list[str]]:
    """Re-plan one bump row at the moment it is written: (the row to write or None, log lines).

    Every planned module moves to its newest release as of now (never below the planned version),
    and a module the consumer's go.mod already has at or past that, or no longer requires directly,
    is dropped. The first module left is the primary; the rest stay in their planned order. A row
    without `sources` (a vulnerability fix) is returned unchanged.
    """
    sources = row.get("sources") or {}
    if not sources:
        return row, []
    pins = direct_requires(gomod)
    planned = [(row["module"], row["version"])]
    planned += [tuple(c.rsplit("@", 1)) for c in (row.get("companions") or "").split()]
    kept, log = [], []
    for path, version in planned:
        target, short = version, path.rsplit("/", 1)[-1].lower()
        src = sources.get(path, "")
        owner, _, repo = src.partition("/")
        newest = None
        if api is not None and owner and repo:
            try:
                newest = latest_tag(api, owner, repo)
            except Exception as e:  # noqa: BLE001 - a read failure keeps the plan; the guard still holds
                log.append(f"::warning::cannot read the newest release of {path} ({e}); "
                           f"keeping the planned {version}")
        nk, vk = semver_key(newest or ""), semver_key(version)
        if nk is not None and (vk is None or nk > vk):
            log.append(f"::notice::{short}: {newest}, released after the plan chose {version}")
            target = newest
        have = pins.get(path.lower())
        if have is None:
            log.append(f"::notice::dropped {short}: the consumer no longer requires it directly")
            continue
        hk, tk = semver_key(have), semver_key(target)
        if hk is not None and tk is not None and hk >= tk:
            log.append(f"::notice::dropped {short}: the consumer already has {have} "
                       f"(planned {version}, newest {target})")
            continue
        kept.append((path, target, have, short))
    if not kept:
        log.append("::notice::every module of this row is already current; nothing to open")
        return None, log
    (path, target, _, short), rest = kept[0], kept[1:]
    out = dict(row, module=path, version=target, short=short,
               companions=" ".join(f"{p}@{v}" for p, v, _, _ in rest),
               moves=[f"{s} {h} -> {v}" for _, v, h, s in kept],
               sources={p: sources[p] for p, _, _, _ in kept if p in sources})
    return out, log


def refresh_main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="cascade_reconcile.py refresh",
                                 description="Re-plan one bump row just before it is written.")
    ap.add_argument("--row", required=True, help="the matrix row, as JSON")
    ap.add_argument("--gomod", type=Path, required=True, help="the consumer's go.mod, as checked out")
    ap.add_argument("--tokens", type=Path, default=None, help="JSON {owner: token}, read scope")
    args = ap.parse_args(argv)
    row = json.loads(args.row)
    api = None
    try:
        api = Api(json.loads(args.tokens.read_text())) if args.tokens else None
    except (OSError, ValueError) as e:
        print(f"::warning::cannot read the tokens file ({e}); every module keeps its planned version",
              file=sys.stderr)
    gomod = args.gomod.read_text(encoding="utf-8") if args.gomod.is_file() else ""
    out, log = refresh(row, gomod, api)
    for line in log:
        print(line, file=sys.stderr)
    if out is None:
        print("skip=true")
        return 0
    print("skip=false")
    for k in ("module", "version", "short", "companions"):
        print(f"{k}={out.get(k) or ''}")
    return 0


def summary(result: dict) -> str:
    held = result.get("held") or []
    lanes = [b.get("lane", "") for b in result["bumps"]]
    lines = ["## Cascade reconcile", "",
             f"Platform modules with a release: {result['modules']}. "
             f"Bumps to open now: {len(result['bumps'])} ({lanes.count('immediate')} immediate, "
             f"{lanes.count('batch')} batch). Held for coalescing: {len(held)}. "
             f"Frontends behind: {len(result['frontends'])} "
             f"({len(result.get('frontends_held') or [])} held: the tip does not carry their pin).", ""]
    if result["bumps"]:
        lines += ["| Consumer | Lane | Moves |", "| --- | --- | --- |"]
        lines += [f"| {b['repository']} | {b.get('lane', '')} | {'<br>'.join(b['moves'])} |"
                  for b in result["bumps"]]
        lines.append("")
    if held:
        lines += [f"### Held: the oldest pending release is younger than "
                  f"{result.get('window_hours', 0):g} h", "",
                  "| Consumer | Pending | Oldest | Opens after |", "| --- | --- | --- | --- |"]
        lines += [f"| {h['repository']} | {'<br>'.join(h['moves'])} | {h['oldest']} | {h['due']} |"
                  for h in held]
        lines.append("")
    if result.get("inflight"):
        lines += ["### Already in a fresh bump branch (left alone, so its CI is not restarted)", ""]
        lines += [f"- {i}" for i in result["inflight"]] + [""]
    if result["frontends"]:
        lines += ["| Frontend | Pinned | Tip |", "| --- | --- | --- |"]
        lines += [f"| {f['repository']} | {f['pinned'][:8]} | {f['sha'][:8]} |" for f in result["frontends"]]
        lines.append("")
    if result.get("frontends_held"):
        lines += ["### Frontends not re-announced: the tip does not carry their pin", "",
                  "| Frontend | Pinned | Tip | Why |", "| --- | --- | --- | --- |"]
        lines += [f"| {f['repository']} | {f['pinned'][:8]} | {f['sha'][:8]} | {f['why']} |"
                  for f in result["frontends_held"]]
        lines.append("")
    if result["drift"]:
        lines += ["### Graph drift (the release fan-out cannot see these edges)", "",
                  "Regenerate with `scripts/build_artifact_graph.py` in core-docs.", ""]
        lines += [f"- {d}" for d in result["drift"]] + [""]
    if result["skipped"]:
        lines += ["### Not bumped", ""] + [f"- {s}" for s in result["skipped"]] + [""]
    return "\n".join(lines)


def core_api_from_env(graph: dict):
    """The frontend-core reader from FRONTEND_CORE_TOKEN, keyed to the graph's frontend-core owner.

    None when either is missing: the carry check then runs on the read scope and holds every pin that
    is off main as "cannot tell", which is safe and says why."""
    token = os.environ.get("FRONTEND_CORE_TOKEN", "")
    owner = (((graph.get("nodes") or {}).get(FRONTEND_CORE) or {}).get("repository") or {}).get(
        "organization", "")
    if not token:
        print("::warning::FRONTEND_CORE_TOKEN is not set, so frontend-core's pull requests cannot be "
              "read: an app pinned off frontend-core's main is held, never re-announced")
        return None
    return fcp.Api({owner: token}) if owner else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--graph", type=Path, required=True)
    ap.add_argument("--tokens", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--only", default="", help="space-separated graph node names to limit the run to")
    ap.add_argument("--policy", type=Path, default=None,
                    help="controls/release-cascade.yaml; omitted, every consumer is due at once")
    ap.add_argument("--fresh-hours", type=float, default=24.0,
                    help="a bump branch pushed this recently counts as an open bump")
    ap.add_argument("--flush", action="store_true",
                    help="open every pending batch now, ignoring the coalescing window")
    args = ap.parse_args()

    policy = None
    if args.policy is not None:
        try:
            policy = rcp.load(args.policy)
        except Exception as e:  # noqa: BLE001 - fall back to the cascade as it was, loudly
            print(f"::warning::cannot read {args.policy} ({e}); every consumer behind is bumped "
                  "now, without coalescing")
    graph = json.loads(args.graph.read_text())
    api = Api(json.loads(args.tokens.read_text()))
    result = plan(graph, api, set(args.only.split()), policy=policy,
                  fresh=timedelta(hours=args.fresh_hours), flush=args.flush,
                  core_api=core_api_from_env(graph))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "bumps.json").write_text(json.dumps(result["bumps"], separators=(",", ":")))
    (args.out / "frontends.json").write_text(json.dumps(result["frontends"], separators=(",", ":")))
    (args.out / "summary.md").write_text(summary(result))
    # Annotations, not only the summary: the reconcile repairs the lag, but until the graph is
    # regenerated every release keeps missing these consumers and only this run catches them.
    for d in result["drift"]:
        print(f"::warning::artifact graph drift: {d}; regenerate it with core-docs "
              "scripts/build_artifact_graph.py")
    print(f"{len(result['bumps'])} bumps to open, {len(result['held'])} consumers held for coalescing, "
          f"{len(result['inflight'])} already in flight, {len(result['frontends'])} frontends behind "
          f"({len(result['frontends_held'])} held: the tip does not carry their pin), "
          f"{len(result['drift'])} graph drift, {len(result['skipped'])} skipped")
    return 0


if __name__ == "__main__":
    sys.exit(refresh_main(sys.argv[2:]) if sys.argv[1:2] == ["refresh"] else main())
