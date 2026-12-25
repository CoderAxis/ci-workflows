#!/usr/bin/env python3
"""Decide which moves a bump makes, and prove after the write that none went backwards.

    moves.py plan --gomod go.mod --short SHORT --move MODULE=VERSION [--move MODULE=VERSION ...]
    moves.py verify --before go.mod.before --after go.mod

`plan` takes every move of the change, the primary first, then each companion, and compares it
with what the target's go.mod already has. A move to a version the go.mod already pins, or to one
older than it, is DROPPED: a bump never writes a version lower than or equal to the one it finds.
Whatever is left is the change. When the primary is dropped, the first move left takes its place
(the branch and the title are named after it); when nothing is left, there is no change at all.
Prints GITHUB_OUTPUT lines on stdout and one ::notice:: per dropped move on stderr:

    skip=true|false     true when every move was dropped
    module= version= short= current=
                        the primary that is left, and what the go.mod pins for it now
    companions=         every other move left, as `module@version`, whitespace-separated
    title_suffix=       " and N more" when there are companions, else empty
    supersede=          every move left as SHORT=VERSION, for supersede.py's --move
    moves<<MOVES_EOF    one `module from to` line per move left, primary first

WHY. The guard compared the PRIMARY module with the go.mod and wrote every companion blind. The
cascade reconcile plans a consumer's batch once and writes it later: on 2026-12-25 it planned
inboxxhq-auth-service's batch at 07:38Z, when auth-core's newest release was v0.36.1, and wrote it
at 08:23Z, after the service had merged auth-core v0.37.0 and v0.38.0. platform-contracts-go (the
primary) passed the guard, and `go get ... auth-core@v0.36.1` downgraded auth-core v0.38.0 =>
v0.36.1 in a PR set to auto-merge. Two security releases would have been reverted by a green build.

`verify` is the same rule read off the result: it compares every requirement of the go.mod before
the write with the go.mod after `go get` and `go mod tidy`, and fails (so no PR is opened) when any
version, or the go line, is lower than it was. `plan` keeps a downgrade from being asked for; this
proves that none was made, whatever asked for it.

Versions are ordered as Go orders them (semantic versioning precedence, so a pseudo-version or a
pre-release sorts below its release, and v0.10.0 above v0.9.0). A version that does not parse is
never dropped: an order that cannot be established is not a reason to withhold a bump. The `go`
pseudo-module the vulnerability reconcile moves is compared with the go.mod's go line.

Standard library only: it runs inside the consumer's job on any runner.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

SEMVER = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
GO_VERSION = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?$")
GO_LINE = re.compile(r"^go\s+(\S+)\s*$", re.M)


def _ident_key(ident: str) -> tuple:
    # SemVer 11.4: numeric identifiers sort numerically and below alphanumeric ones.
    return (0, int(ident), "") if ident.isdigit() else (1, 0, ident)


def semver_key(version: str) -> tuple | None:
    """A sort key for a Go module version, None when it is not one."""
    m = SEMVER.match(version or "")
    if not m:
        return None
    core = (int(m[1]), int(m[2]), int(m[3]))
    pre = m[4]
    # A release sorts above every pre-release of the same core version (SemVer 11.3).
    return core + ((1,),) if pre is None else core + ((0,) + tuple(_ident_key(i) for i in pre.split(".")),)


def go_key(version: str) -> tuple | None:
    """A sort key for a go line ("1.25", "1.25.3"); "1.25" is the language version, below 1.25.0."""
    m = GO_VERSION.match((version or "").removeprefix("go"))
    return (int(m[1]), int(m[2]), int(m[3]) if m[3] is not None else -1) if m else None


def key(module: str, version: str) -> tuple | None:
    return go_key(version) if module == "go" else semver_key(version)


def requirements(gomod: str) -> dict[str, str]:
    """module path -> version for every require line, direct or indirect, both forms; `go` -> go line."""
    out: dict[str, str] = {}
    block = False
    for raw in gomod.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if block:
            if fields[0] == ")":
                block = False
            elif len(fields) >= 2:
                out.setdefault(fields[0], fields[1])
            continue
        if fields[0] == "require":
            if fields[1:2] == ["("]:
                block = True
            elif len(fields) >= 3:
                out.setdefault(fields[1], fields[2])
    go = GO_LINE.search(gomod)
    if go:
        out["go"] = go.group(1)
    return out


def short_of(module: str) -> str:
    return module.rsplit("/", 1)[-1]


def plan(gomod: str, moves: list[tuple[str, str]], primary_short: str) -> tuple[dict, list[str]]:
    """(outputs, notices). moves: [(module, version)], the primary first."""
    have = requirements(gomod)
    kept, notices = [], []
    for i, (module, version) in enumerate(moves):
        current = have.get(module, "")
        ck, tk = key(module, current), key(module, version)
        if ck is not None and tk is not None and tk <= ck:
            word = "already pins" if tk == ck else "pins the newer"
            notices.append(f"::notice::dropped {module} {version}: the go.mod {word} {current}, "
                           "and a bump never writes a version lower than or equal to the one it finds")
            continue
        kept.append((module, version, current, primary_short if i == 0 else short_of(module)))
    if not kept:
        return {"skip": "true", "module": "", "version": "", "short": "", "current": "",
                "companions": "", "title_suffix": "", "supersede": "", "moves": []}, notices
    module, version, current, short = kept[0]
    rest = kept[1:]
    return {
        "skip": "false",
        "module": module,
        "version": version,
        "short": short,
        "current": current,
        "companions": " ".join(f"{m}@{v}" for m, v, _, _ in rest),
        "title_suffix": f" and {len(rest)} more" if rest else "",
        "supersede": " ".join(f"{s}={v}" for _, v, _, s in kept),
        "moves": [f"{m} {c or 'none'} {v}" for m, v, c, _ in kept],
    }, notices


def downgrades(before: str, after: str) -> list[str]:
    """Every requirement (and the go line) whose version is lower after the write than before."""
    was, now = requirements(before), requirements(after)
    out = []
    for module, old in sorted(was.items()):
        new = now.get(module)
        if new is None:
            continue  # tidy may drop a requirement; that is not a lower version
        ok, nk = key(module, old), key(module, new)
        if ok is not None and nk is not None and nk < ok:
            out.append(f"{module} {old} => {new}")
    return out


def _outputs(out: dict) -> str:
    lines = [f"{k}={out[k]}" for k in ("skip", "module", "version", "short", "current",
                                        "companions", "title_suffix", "supersede")]
    lines += ["moves<<MOVES_EOF", *out["moves"], "MOVES_EOF"]
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan", help="drop every move the go.mod is already at or past")
    p.add_argument("--gomod", type=Path, required=True)
    p.add_argument("--short", required=True, help="the primary module's short name")
    p.add_argument("--move", action="append", default=[], metavar="MODULE=VERSION",
                   help="a module this change moves, primary first; repeatable")
    v = sub.add_parser("verify", help="fail when the write lowered any version")
    v.add_argument("--before", type=Path, required=True)
    v.add_argument("--after", type=Path, required=True)
    args = ap.parse_args(argv)

    if args.cmd == "verify":
        bad = downgrades(args.before.read_text(encoding="utf-8"), args.after.read_text(encoding="utf-8"))
        for b in bad:
            print(f"::error::the bump lowered {b}; a bump never writes a version lower than the one "
                  "it finds, so no pull request is opened")
        return 1 if bad else 0

    moves = []
    for m in args.move:
        module, sep, version = m.rpartition("=")
        if not sep or not module or not version:
            ap.error(f"--move wants MODULE=VERSION, got {m!r}")
        moves.append((module, version))
    if not moves:
        ap.error("at least one --move is required")
    gomod = args.gomod.read_text(encoding="utf-8") if args.gomod.exists() else ""
    out, notices = plan(gomod, moves, args.short)
    for n in notices:
        print(n, file=sys.stderr)
    if out["skip"] == "true":
        print("::notice::every module of this bump is already at or past its version; nothing to do",
              file=sys.stderr)
    sys.stdout.write(_outputs(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
