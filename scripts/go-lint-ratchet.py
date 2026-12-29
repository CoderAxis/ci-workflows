#!/usr/bin/env python3
"""Hold every Go repository to the golangci-lint findings its main already has (CT-14).

The linters are the ones the Go concurrency standard names (core-docs,
standards/reliability/concurrency-and-timeouts-standard.md); config/go-lint/golangci.yaml picks them.

THE FROZEN COUNT IS MAIN'S OWN. The commit a change goes into is linted first, then the change, and
a check whose count rises fails. So nothing is red on the day this lands, a fall holds from the
moment it merges, and nobody edits a baseline. It is also why the counts are not in a file here: a
file is stale from the next merge on, and a new golangci-lint or Go release moves every count in it
at once, which would turn repositories red for a change nobody made. Both commits are read by the
same linter with the same configuration, so only the change can differ.

The second run costs little: golangci-lint caches its analysis by package, so it re-reads only what
the change touched.

Exit codes:
  0  no check found more than main has
  1  a check did
  2  the linter could not run. Never to be read as "nothing found".
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diffrange import ensure_commit, git, is_ancestor, load_event  # noqa: E402

CONFIG = Path(__file__).resolve().parent.parent / "config" / "go-lint" / "golangci.yaml"
MAIN = "origin/main"

# These two linters run several rules under one name; each rule is a check of its own, so that one
# cannot pay for another.
RULE_IN_TEXT = {"gosec": re.compile(r"^(G\d+)\b"), "govet": re.compile(r"^(\w+):")}


class CannotRun(Exception):
    pass


class DoesNotBuild(CannotRun):
    pass


def check_of(issue: dict) -> str:
    linter = issue["FromLinter"]
    rule = RULE_IN_TEXT.get(linter)
    m = rule.match(issue["Text"]) if rule else None
    return f"{linter} {m.group(1)}" if m else linter


def count(issues: list[dict]) -> Counter:
    return Counter(check_of(i) for i in issues)


def fingerprint(issue: dict) -> tuple:
    """What makes a finding the same one after its line number moved."""
    source = " ".join(line.strip() for line in issue.get("SourceLines") or [])
    return check_of(issue), issue["Pos"]["Filename"], issue["Text"], source


def added(before: list[dict], after: list[dict]) -> list[dict]:
    """The findings in `after` that `before` does not have, each occurrence counted once."""
    left = Counter(fingerprint(i) for i in before)
    out = []
    for issue in after:
        key = fingerprint(issue)
        if left[key]:
            left[key] -= 1
        else:
            out.append(issue)
    return out


def base_commit(repo: Path, event_name: str, event: dict) -> str | None:
    """The commit this change goes into; None when the repository has no earlier one.

    A pull request is checked out as its merge commit, whose first parent is the tip it merges into.
    A branch push is held to where the branch left main, not to the branch's previous push: judged
    against that, a branch could raise a count in one push and pass on the next.
    """
    def rev(ref: str) -> str | None:
        rc, out = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        return out.strip() or None if rc == 0 else None

    if event_name == "pull_request":
        return rev("HEAD^1")
    head, main = rev("HEAD"), rev(MAIN)
    if main and head != main and not is_ancestor(repo, head, main):
        rc, out = git(repo, "merge-base", MAIN, "HEAD")
        if rc == 0 and out.strip():
            return out.strip()
    # On main: everything the push brought, or the last commit when nothing says what that was.
    before = str(event.get("before") or "")
    if event_name == "push" and before.strip("0") and ensure_commit(repo, before) \
            and is_ancestor(repo, before, "HEAD"):
        return before
    return rev("HEAD^1")


def has_go(repo: Path) -> bool:
    return bool(git(repo, "ls-files", "--", "*.go", ":!*_test.go")[1].strip())


def run(cmd: list[str], repo: Path) -> subprocess.CompletedProcess:
    # GOWORK=off: the module is read as CI builds it, never through a workspace above it.
    return subprocess.run(cmd, cwd=repo, env=dict(os.environ, GOWORK="off"),
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def lint(repo: Path, linter: str, config: Path, tags: str) -> list[dict]:
    """Every finding in the tree as it is checked out."""
    if not has_go(repo):
        return []
    # A separate step, so an unreachable module is not reported as a finding or as "no Go files".
    got = run(["go", "mod", "download"], repo)
    if got.returncode != 0:
        raise DoesNotBuild(f"go mod download failed:\n{got.stderr.strip()[-2000:]}")
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        cmd = [linter, "run", "--config", str(config), "--issues-exit-code=0",
               "--allow-parallel-runners", "--output.json.path", str(report)]
        if tags:
            cmd += ["--build-tags", tags]
        for last in (False, True):
            got = run([*cmd, "./..."], repo)
            if got.returncode == 0 and report.is_file():
                break
            # It says "0 issues" and exits 7 for code that does not compile, and for other things too,
            # so ask the compiler which it was.
            built = run(["go", "build", "-o", os.devnull, *(["-tags", tags] if tags else []), "./..."], repo)
            if built.returncode != 0:
                raise DoesNotBuild(f"it does not compile, so it was not linted:\n{built.stderr.strip()[-2000:]}")
            # On a machine out of memory it can find "no go files" in a module that has them. What it
            # reads is compiled now, so it gets one more try.
            if last:
                raise CannotRun(f"golangci-lint exited {got.returncode}:\n{got.stderr.strip()[-2000:]}")
        issues = json.loads(report.read_text(encoding="utf-8")).get("Issues") or []
    broken = [i for i in issues if i["FromLinter"] == "typecheck"]
    if broken:
        where = "\n".join(f"{i['Pos']['Filename']}:{i['Pos']['Line']}: {i['Text']}" for i in broken[:10])
        raise DoesNotBuild(f"it does not compile, so it was not linted:\n{where}")
    for issue in issues:
        issue["Pos"]["Filename"] = issue["Pos"]["Filename"].replace("\\", "/")
    return issues


def lint_commit(repo: Path, commit: str, *how) -> list[dict]:
    """The same directory for both commits: the linter's cache holds paths."""
    rc, back = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
    back = back.strip() if rc == 0 else git(repo, "rev-parse", "HEAD")[1].strip()
    if git(repo, "checkout", "--quiet", "--detach", commit)[0] != 0:
        raise CannotRun(f"cannot check out {commit[:12]}")
    try:
        return lint(repo, *how)
    finally:
        if git(repo, "checkout", "--quiet", back)[0] != 0:
            raise CannotRun(f"cannot return to {back[:12]}")


def summarize(lines: list[str]) -> None:
    print("\n".join(lines))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def judge(before: list[dict], after: list[dict]) -> int:
    was, now = count(before), count(after)
    rose = sorted(c for c in now if now[c] > was[c])
    lines = ["| Check | main | this change |", "| --- | --- | --- |"]
    lines += [f"| {c} | {was[c]} | {now[c]}{' (rose)' if c in rose else ''} |"
              for c in sorted(was.keys() | now.keys())]
    summarize(lines if len(lines) > 2 else ["golangci-lint: nothing found, on main or here."])
    if not rose:
        return 0
    for issue in added(before, after):
        if check_of(issue) in rose:
            pos = issue["Pos"]
            print(f"::error file={pos['Filename']},line={pos['Line']},"
                  f"title={check_of(issue)}::{issue['Text']}")
    print(f"::error title=New lint findings::{', '.join(f'{c}: {was[c]} on main, {now[c]} here' for c in rose)}. "
          "Fix the ones named above. When dropping an error is right, say why on the line: "
          "`//nolint:errcheck // <reason>`.")
    return 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo-root", default=".", type=Path)
    ap.add_argument("--linter", default="golangci-lint", help="the golangci-lint binary")
    ap.add_argument("--build-tags", default="", help="comma-separated, as the image is built")
    args = ap.parse_args()
    repo = args.repo_root.resolve()
    how = (args.linter, CONFIG, args.build_tags)

    base = base_commit(repo, os.environ.get("GITHUB_EVENT_NAME", ""),
                       load_event(os.environ.get("GITHUB_EVENT_PATH")))
    try:
        if base is None:
            print("No earlier commit: a new repository starts at zero.")
            before = []
        else:
            print(f"Held to {base[:12]}.")
            try:
                before = lint_commit(repo, base, *how)
            except DoesNotBuild as exc:
                # The change that repairs main must be able to merge.
                print(f"::warning title=main could not be linted::{base[:12]}: "
                      f"{str(exc).splitlines()[0]} Nothing to hold this change to.")
                before = None
        after = lint(repo, *how)
    except CannotRun as exc:
        print(f"::error title=The linter could not run::{str(exc).splitlines()[0]}")
        print(exc)
        return 2
    return judge(after if before is None else before, after)


if __name__ == "__main__":
    sys.exit(main())
