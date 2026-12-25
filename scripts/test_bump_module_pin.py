#!/usr/bin/env python3
"""Tests for bump-module-pin: the downgrade guard (bump-module-pin/moves.py and the guard and bump
steps that act on it), the supersede rule (bump-module-pin/supersede.py and the guard and
supersede steps that act on it), where the bump is tested (the verify step reads the target's
required checks), what a failed gate does (the PR still opens, auto-merge withheld, nothing older
closed, the job red), and the auto-merge step, run as the action runs them (bash, a fake `gh`).

The steps are the layer that closes PRs and opens nothing, so they are executed, not only the
script: a script that decides right is no use if a step ignores its `newer` line.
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
ACTION = ROOT / "bump-module-pin" / "action.yaml"
SUPERSEDE = ROOT / "bump-module-pin" / "supersede.py"
MOVES = ROOT / "bump-module-pin" / "moves.py"
sys.path.insert(0, str(SUPERSEDE.parent))
import moves as mv  # noqa: E402
import supersede as sp  # noqa: E402

FAILS = 0


def expect(cond: bool, msg: str) -> None:
    global FAILS
    print(f"  {'ok  ' if cond else 'FAIL'}  {msg}")
    FAILS += 0 if cond else 1


def prs(*heads: tuple[int, str]) -> list[dict]:
    return [{"number": n, "headRefName": h} for n, h in heads]


print("supersede.py decide()")
# 2026-11-20: a cascade reconcile planned at v0.70.0 closed the open v0.70.1 bump.
out = sp.decide(prs((758, "chore/bump-ai-core-v0.70.1")), [("ai-core", "v0.70.0")],
                "chore/bump-ai-core-v0.70.0")
expect(out == ["newer 758 ai-core v0.70.1"], f"a newer open bump supersedes this one: {out}")
out = sp.decide(prs((757, "chore/bump-ai-core-v0.69.5")), [("ai-core", "v0.70.0")],
                "chore/bump-ai-core-v0.70.0")
expect(out == ["close 757 ai-core v0.69.5"], f"an older open bump is closed: {out}")
out = sp.decide(prs((9, "chore/bump-ai-core-v0.70.9")), [("ai-core", "v0.70.10")],
                "chore/bump-ai-core-v0.70.10")
expect(out == ["close 9 ai-core v0.70.9"], f"versions compare as numbers, not text: {out}")
out = sp.decide(prs((10, "chore/bump-ai-core-v0.70.10")), [("ai-core", "v0.70.9")],
                "chore/bump-ai-core-v0.70.9")
expect(out == ["newer 10 ai-core v0.70.10"], f"v0.70.10 is newer than v0.70.9: {out}")
out = sp.decide(prs((5, "chore/bump-ai-core-postgres-v0.40.0"), (6, "chore/bump-ai-core-v0.70.0")),
                [("ai-core", "v0.70.0")], "chore/bump-ai-core-v0.70.0")
expect(out == [], f"another module sharing the prefix and the bump's own branch are ignored: {out}")
out = sp.decide(prs((7, "chore/bump-order-core-postgres-v0.21.3"), (8, "chore/bump-order-core-postgres-v0.21.2")),
                [("order-core", "v0.33.2"), ("order-core-postgres", "v0.21.2")],
                "chore/bump-order-core-v0.33.2")
expect(out == ["newer 7 order-core-postgres v0.21.3", "close 8 order-core-postgres v0.21.2"],
       f"a companion is compared at its own version, an equal one is closed: {out}")
out = sp.decide(prs((11, "chore/bump-ai-core-vnext")), [("ai-core", "v0.70.0")],
                "chore/bump-ai-core-v0.70.0")
expect(out == ["unknown 11 chore/bump-ai-core-vnext"], f"an unordered head is left alone: {out}")
out = sp.decide(prs((12, "chore/bump-ai-core-v0.69.0")), [("ai-core", "main")],
                "chore/bump-ai-core-main")
expect(out == [], f"a bump whose own version does not parse compares nothing: {out}")


def step(step_id: str) -> dict:
    steps = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
    return next(s for s in steps if s.get("id") == step_id)


def run_step(step_id: str, *, pin: str, version: str, open_prs: list[dict],
             companions: str = "", short: str = "ai-core",
             module: str = "github.com/coderaxis/ai-core", gh_body: str | None = None,
             extra: dict | None = None, outputs: dict | None = None,
             gomod: str | None = None) -> tuple[str, list[str], str]:
    """Runs one action step's `run:` under bash; returns (last skip value, gh calls, stdout).

    `gomod` replaces the default go.mod (`module` pinned at `pin`); `outputs` receives every
    single-line output and, under "moves", the lines of the multi-line one."""
    s = step(step_id)
    env_keys = set(s.get("env", {}))
    with tempfile.TemporaryDirectory() as d:
        dp = Path(d)
        (dp / "go.mod").write_text(gomod if gomod is not None else
                                   f"module example.com/x\n\ngo 1.26\n\nrequire (\n\t{module} {pin}\n)\n")
        (dp / "prs.json").write_text(json.dumps(open_prs))
        (dp / "bin").mkdir()
        gh = dp / "bin" / "gh"
        gh.write_text('#!/usr/bin/env bash\necho "$*" >> "$GH_LOG"\n' + (gh_body or
                      'if [[ "$1 $2" == "pr list" ]]; then cat "$GH_PRS"; fi\n'))
        gh.chmod(0o755)
        provided = {
            "MODULE": module, "VERSION": version, "COMPANIONS": companions, "SHORT": short,
            "GH_TOKEN": "x", "TARGET": "acme/consumer",
            "NEW_BRANCH": f"chore/bump-{short}-{version}", "SUPERSEDE": str(SUPERSEDE),
            "MOVES_PY": str(MOVES),
            "GATES_FAILED": "", "BASE": "main",
            **(extra or {}),
        }
        missing = {k for k in env_keys if k not in provided}
        expect(not missing, f"{step_id}: the test provides every env the step declares {missing or ''}")
        env = {k: v for k, v in provided.items() if k in env_keys}
        env.update(PATH=f"{dp / 'bin'}:{os.environ['PATH']}", GITHUB_OUTPUT=str(dp / "out"),
                   GH_LOG=str(dp / "gh.log"), GH_PRS=str(dp / "prs.json"), HOME=d,
                   GITHUB_STEP_SUMMARY=str(dp / "summary.md"))
        (dp / "out").touch()
        r = subprocess.run(["bash", "-e", "-c", s["run"]], cwd=d, env=env, text=True,
                           capture_output=True)
        expect(r.returncode == 0, f"{step_id}: step exits 0 (rc={r.returncode} {r.stderr.strip()[:200]})")
        skips = [ln.split("=", 1)[1] for ln in (dp / "out").read_text().splitlines()
                 if ln.startswith("skip=")]
        if outputs is not None:
            text = (dp / "out").read_text()
            head, _, tail = text.partition("moves<<MOVES_EOF\n")
            block, _, rest = tail.partition("MOVES_EOF\n")
            outputs.update(ln.split("=", 1) for ln in (head + rest).splitlines() if "=" in ln)
            if tail:
                outputs["moves"] = block.splitlines()
        calls = (dp / "gh.log").read_text().splitlines() if (dp / "gh.log").exists() else []
        summary = (dp / "summary.md").read_text() if (dp / "summary.md").exists() else ""
        return (skips[-1] if skips else ""), calls, r.stdout + "\nSUMMARY:" + summary


print("action.yaml guard step")
skip, calls, _ = run_step("guard", pin="v0.69.5", version="v0.70.0",
                          open_prs=prs((758, "chore/bump-ai-core-v0.70.1")))
expect(skip == "true", "guard skips a bump an open newer bump already passes (the 11-20 race)")
expect(not any(c.startswith("pr close") for c in calls), "guard closes nothing")
skip, _, _ = run_step("guard", pin="v0.69.5", version="v0.70.1",
                      open_prs=prs((759, "chore/bump-ai-core-v0.70.0")))
expect(skip == "false", "guard proceeds when the open bump is older")
skip, calls, _ = run_step("guard", pin="v0.70.1", version="v0.70.0", open_prs=[])
expect(skip == "true", "guard still refuses to downgrade the pin on main")
skip, _, _ = run_step("guard", pin="v0.33.1", version="v0.33.2", short="order-core",
                      module="github.com/coderaxis/order-core",
                      companions="github.com/coderaxis/order-core-postgres@v0.21.2",
                      open_prs=prs((7, "chore/bump-order-core-postgres-v0.21.3")))
expect(skip == "true", "guard skips when an open bump moves a companion further")

print("action.yaml supersede step")
skip, calls, _ = run_step("supersede", pin="v0.69.5", version="v0.70.1",
                          open_prs=prs((759, "chore/bump-ai-core-v0.70.0"),
                                       (761, "chore/bump-ai-core-v0.70.1"),
                                       (5, "chore/bump-ai-core-postgres-v0.40.0")))
closed = [c.split()[2] for c in calls if c.startswith("pr close")]
expect(skip == "false" and closed == ["759"], f"only the older bump is closed: {closed}")
skip, calls, out = run_step("supersede", pin="v0.69.5", version="v0.70.0",
                            open_prs=prs((757, "chore/bump-ai-core-v0.69.9"),
                                         (758, "chore/bump-ai-core-v0.70.1")))
closed = [c.split()[2] for c in calls if c.startswith("pr close")]
expect(skip == "true" and closed == [], f"a newer bump opened mid-run: nothing closed, nothing opened: {closed}")
skip, calls, _ = run_step("supersede", pin="v0.69.5", version="v0.70.0", open_prs=[])
expect(skip == "false" and not any(c.startswith("pr close") for c in calls), "no open bumps: proceeds")

skip, calls, _ = run_step("supersede", pin="v0.69.5", version="v0.70.1",
                          open_prs=prs((759, "chore/bump-ai-core-v0.70.0")),
                          extra={"GATES_FAILED": "unit-tests"})
expect(skip == "false" and not any(c.startswith("pr close") for c in calls),
       "a bump whose gates failed closes nothing older: the older PR may still be the one that merges")

print("action.yaml guard step: title of a batch")
o: dict = {}
run_step("guard", pin="v0.33.1", version="v0.33.2", short="order-core",
         module="github.com/coderaxis/order-core", open_prs=[], outputs=o,
         companions="github.com/coderaxis/order-core-postgres@v0.21.2 github.com/coderaxis/x@v1.0.1")
expect(o.get("title_suffix") == " and 2 more", f"a batch's title counts its companions: {o.get('title_suffix')!r}")
o = {}
run_step("guard", pin="v0.33.1", version="v0.33.2", open_prs=[], outputs=o)
expect(o.get("title_suffix") == "", "a single-module bump's title is unchanged")

print("moves.py: versions ordered as Go orders them")
k = mv.semver_key
expect(k("v0.10.0") > k("v0.9.0"), "v0.10.0 is newer than v0.9.0 (numbers, not text)")
expect(k("v0.37.0-rc.1") < k("v0.37.0"), "a pre-release sorts below its release")
expect(k("v0.36.1") < k("v0.36.2-0.20261225000000-abcdefabcdef") < k("v0.36.2"),
       "a pseudo-version sorts after the tag it is based on and below the next release")
expect(k("v1.0.0-alpha") < k("v1.0.0-alpha.1") < k("v1.0.0-beta") < k("v1.0.0-beta.2") < k("v1.0.0-beta.11"),
       "pre-release identifiers follow SemVer precedence")
expect(k("v2.0.0+incompatible") == k("v2.0.0") and k("main") is None and k("1.2.3") is None,
       "build metadata is ignored; a branch name or a bare number is not a module version")
expect(mv.go_key("1.25") < mv.go_key("1.25.0") < mv.go_key("1.25.3") < mv.go_key("1.26"),
       "go lines: the language version 1.25 sorts below 1.25.0")
reqs = mv.requirements("module example.com/x\n\ngo 1.25.3\n\ntoolchain go1.25.5\n\nrequire (\n"
                       "\tgithub.com/coderaxis/a v0.1.0\n\tgithub.com/coderaxis/b v0.2.0 // indirect\n)\n"
                       "require github.com/coderaxis/c v0.3.0\n\nreplace (\n"
                       "\tgithub.com/coderaxis/a v0.1.0 => ../a\n)\n")
expect(reqs == {"github.com/coderaxis/a": "v0.1.0", "github.com/coderaxis/b": "v0.2.0",
                "github.com/coderaxis/c": "v0.3.0", "go": "1.25.3"},
       f"go.mod: both require forms, indirect ones too, and the go line; replace is not a require: {reqs}")

# 2026-12-25, inboxxhq-auth-service #376: the reconcile planned this batch when auth-core's newest
# release was v0.36.1 and wrote it after the service had merged v0.38.0.
PC, PSG, AC = ("github.com/coderaxis/platform-contracts-go", "github.com/coderaxis/platform-shared-go",
               "github.com/coderaxis/auth-core")
AUTH_GOMOD = (f"module github.com/InboxxHQ-CoderAxis/inboxxhq-auth-service\n\ngo 1.27\n\nrequire (\n"
              f"\t{AC} v0.38.0\n\t{PC} v0.265.0\n\t{PSG} v1.92.0\n)\n")
out, notices = mv.plan(AUTH_GOMOD, [(PC, "v0.266.0"), (PSG, "v1.95.0"), (AC, "v0.36.1")],
                       "platform-contracts-go")
expect(out["skip"] == "false" and out["module"] == PC and out["companions"] == f"{PSG}@v1.95.0",
       f"#376 replayed: auth-core v0.38.0 -> v0.36.1 is dropped, the two upgrades stay: {out}")
expect(out["moves"] == [f"{PC} v0.265.0 v0.266.0", f"{PSG} v1.92.0 v1.95.0"]
       and out["title_suffix"] == " and 1 more",
       f"...and the PR body and title count only what is moved: {out['moves']} {out['title_suffix']!r}")
expect(len(notices) == 1 and AC in notices[0] and "v0.38.0" in notices[0] and notices[0].startswith("::notice::"),
       f"...and the drop is named in the log: {notices}")

print("action.yaml guard step: a bump never writes a version lower than or equal to the go.mod's")
o = {}
skip, calls, _ = run_step("guard", pin="", version="v0.266.0", short="platform-contracts-go", module=PC,
                          companions=f"{PSG}@v1.95.0 {AC}@v0.36.1", gomod=AUTH_GOMOD, open_prs=[],
                          outputs=o)
expect(skip == "false" and o.get("companions") == f"{PSG}@v1.95.0" and AC not in "".join(o.get("moves", [])),
       f"#376 replayed through the step: auth-core is not moved, the rest is: {o}")
expect(o.get("module") == PC and o.get("version") == "v0.266.0" and o.get("current") == "v0.265.0"
       and o.get("title_suffix") == " and 1 more", f"...the primary stays and the title counts one more: {o}")
o = {}
skip, calls, _ = run_step("guard", pin="", version="v0.266.0", short="platform-contracts-go", module=PC,
                          companions=f"{PSG}@v1.95.0 {AC}@v0.38.0", outputs=o,
                          gomod=AUTH_GOMOD.replace("v0.265.0", "v0.266.0"),
                          open_prs=prs((40, "chore/bump-platform-contracts-go-v0.265.0")))
expect(skip == "false" and o.get("module") == PSG and o.get("short") == "platform-shared-go"
       and o.get("version") == "v1.95.0" and o.get("companions") == "" and o.get("title_suffix") == "",
       f"a primary already at its version and a companion equal to the go.mod are dropped; the "
       f"module left is the primary: {o}")
expect(any(c.startswith("pr list") for c in calls), "...and the open-PR check still runs for it")
skip, calls, _ = run_step("guard", pin="", version="v0.266.0", short="platform-contracts-go", module=PC,
                          companions=f"{PSG}@v1.95.0", gomod=AUTH_GOMOD.replace("v0.265.0", "v0.266.0"),
                          open_prs=prs((41, "chore/bump-platform-shared-go-v1.96.0")))
expect(skip == "true", "the promoted primary is what the open-PR check compares: a newer open bump of it skips")
o = {}
skip, calls, _ = run_step("guard", pin="", version="v0.265.0", short="platform-contracts-go", module=PC,
                          companions=f"{PSG}@v1.90.0 {AC}@v0.36.1", gomod=AUTH_GOMOD, open_prs=[],
                          outputs=o)
expect(skip == "true" and not calls and o.get("moves") == [],
       f"every move at or below the go.mod: nothing is left, nothing is asked of GitHub, no PR: {o} {calls}")
o = {}
skip, _, _ = run_step("guard", pin="", version="v0.266.0", short="platform-contracts-go", module=PC,
                      companions="github.com/coderaxis/org-core@v0.9.0", gomod=AUTH_GOMOD, open_prs=[],
                      outputs=o)
expect(skip == "false" and o.get("companions") == "github.com/coderaxis/org-core@v0.9.0"
       and "github.com/coderaxis/org-core none v0.9.0" in o.get("moves", []),
       f"a companion the go.mod does not pin yet is added, as before: {o}")
o = {}
skip, _, _ = run_step("guard", pin="v0.0.0-20261201000000-abcdefabcdef", version="v0.1.0", open_prs=[],
                      outputs=o)
expect(skip == "false" and o.get("version") == "v0.1.0",
       f"a pseudo-version pin is older than the first release: the bump proceeds: {o}")
skip, _, _ = run_step("guard", pin="v0.10.0", version="v0.9.0", open_prs=[])
expect(skip == "true", "v0.9.0 is a downgrade from v0.10.0 (a text sort would say otherwise)")
o = {}
skip, _, _ = run_step("guard", pin="", version="1.25.3", short="go", module="go", open_prs=[], outputs=o,
                      gomod="module x\n\ngo 1.25.3\n")
expect(skip == "true", f"the vulnerability reconcile's go move is compared with the go line: {o}")

print("moves.py verify: the write itself never lowers a version")
with tempfile.TemporaryDirectory() as d:
    before, after = Path(d) / "before.mod", Path(d) / "after.mod"
    before.write_text(AUTH_GOMOD)
    after.write_text(AUTH_GOMOD.replace("v0.38.0", "v0.36.1").replace("v0.265.0", "v0.266.0"))
    r = subprocess.run([sys.executable, str(MOVES), "verify", "--before", str(before), "--after", str(after)],
                       capture_output=True, text=True)
    expect(r.returncode == 1 and f"::error::the bump lowered {AC} v0.38.0 => v0.36.1" in r.stdout,
           f"a lowered requirement fails the step, by name: rc={r.returncode} {r.stdout.strip()}")
    after.write_text(AUTH_GOMOD.replace("v0.265.0", "v0.266.0").replace("go 1.27", "go 1.27.1")
                     .replace(f"\t{PSG} v1.92.0\n", ""))
    r = subprocess.run([sys.executable, str(MOVES), "verify", "--before", str(before), "--after", str(after)],
                       capture_output=True, text=True)
    expect(r.returncode == 0 and not r.stdout, f"upgrades, a raised go line and a requirement tidy dropped pass: "
                                               f"rc={r.returncode} {r.stdout.strip()}")
    after.write_text(AUTH_GOMOD.replace("go 1.27", "go 1.26"))
    r = subprocess.run([sys.executable, str(MOVES), "verify", "--before", str(before), "--after", str(after)],
                       capture_output=True, text=True)
    expect(r.returncode == 1 and "go 1.27 => 1.26" in r.stdout, f"a lowered go line fails too: {r.stdout.strip()}")

print("action.yaml verify step (who tests the bump)")
RULES = ('if [[ "$1 $2" == "api repos/acme/consumer/rules/branches/main" ]]; then '
         'echo "ci / CI passed"; exit 0; fi\nexit 1\n')
o = {}
run_step("verify", pin="v0.70.1", version="v0.70.2", open_prs=[], gh_body=RULES, outputs=o)
expect(o.get("in_job") == "false" and o.get("checks") == "ci / CI passed",
       f"main requires a check: the PR's CI tests the bump, nothing runs here: {o}")
o = {}
run_step("verify", pin="v0.70.1", version="v0.70.2", open_prs=[], gh_body="exit 0\n", outputs=o)
expect(o.get("in_job") == "true", f"main requires nothing: auto-merge would not wait, so test here: {o}")
o = {}
run_step("verify", pin="v0.70.1", version="v0.70.2", open_prs=[], outputs=o,
         gh_body='echo "HTTP 403: Resource not accessible by integration" >&2; exit 1\n')
expect(o.get("in_job") == "true", f"a rules read that fails counts as no required checks: {o}")
o = {}
run_step("verify", pin="v0.70.1", version="v0.70.2", open_prs=[], outputs=o,
         gh_body='if [[ "$2" == */protection/required_status_checks ]]; then echo "build"; exit 0; fi\n'
                 'exit 0\n')
expect(o.get("in_job") == "false", f"classic branch protection counts too: {o}")

print("action.yaml gates step")
GATE_ENV = {"IN_JOB": "true", "CHECKS": "", "BUILD": "success", "UNIT": "success",
            "CONTRACT": "success", "POLICY": "success"}
o = {}
run_step("gates", pin="v0.70.1", version="v0.70.2", open_prs=[], extra=GATE_ENV, outputs=o)
expect(o.get("failed") == "" and "ran the unit and contract suites" in o.get("verdict", ""),
       f"in-job gates passed: nothing failed, the body says what ran here: {o}")
o = {}
run_step("gates", pin="v0.70.1", version="v0.70.2", open_prs=[], outputs=o,
         extra={**GATE_ENV, "IN_JOB": "false", "CHECKS": "ci / CI passed", "BUILD": "skipped",
                "UNIT": "skipped", "CONTRACT": "skipped"})
expect(o.get("failed") == "" and "required checks (ci / CI passed)" in o.get("verdict", ""),
       f"skipped suites are not failures, and the body names the checks that test it: {o}")
o = {}
run_step("gates", pin="v0.70.1", version="v0.70.2", open_prs=[], outputs=o,
         extra={**GATE_ENV, "UNIT": "failure", "POLICY": "failure"})
expect(o.get("failed") == "unit-tests pin-policy" and "bump-gates-failed" in o.get("verdict", ""),
       f"failed gates are named, and the body says auto-merge is withheld: {o}")

print("action.yaml wiring")
steps = yaml.safe_load(ACTION.read_text())["runs"]["steps"]
gated = {s.get("id") or s.get("name"): s.get("if", "") for s in steps}
for sid in ("paths", "cpr"):
    expect("steps.supersede.outputs.skip != 'true'" in gated.get(sid, ""),
           f"step {sid} opens nothing when the supersede step skipped")
am = next(s for s in steps if s.get("name", "").startswith("Auto-merge"))
expect("steps.supersede.outputs.skip != 'true'" in am.get("if", ""), "auto-merge honours the supersede skip")
by_name = {s.get("name"): s for s in steps}
for name in ("Build against the new pin", "Test against the new pin", "Contract gate"):
    st = by_name.get(name, {})
    expect("steps.verify.outputs.in_job == 'true'" in st.get("if", "") and st.get("continue-on-error") is True,
           f"{name}: runs only where main requires no checks, and a failure still opens the PR")
expect(by_name.get("Platform module pin policy", {}).get("continue-on-error") is True,
       "pin policy: a failure still opens the PR")
bump_run = by_name.get("Bump the pin", {}).get("run", "")
expect("go get" in bump_run and "go build" not in bump_run,
       "Bump the pin only resolves the pins: a failure there is the one that opens nothing")
bump_env = by_name.get("Bump the pin", {}).get("env", {})
expect(all(bump_env.get(k) == f"${{{{ steps.guard.outputs.{k.lower()} }}}}" for k in ("MODULE", "VERSION", "COMPANIONS")),
       f"Bump the pin writes the moves the guard kept, not the inputs: {bump_env}")
expect(bump_run.index("go mod tidy") < bump_run.index("verify --before"),
       "Bump the pin proves, after go get and tidy, that no version went down")
after_guard = [st for st in steps if st.get("id") != "guard"]
leaks = [st.get("name") for st in after_guard
         if any(f"inputs.{i}" in yaml.safe_dump(st) for i in ("module ", "module}", "version", "short", "companions"))]
expect(not leaks, f"no step after the guard reads the module, version, short or companions inputs: {leaks}")
names = [s.get("name") for s in steps]
expect(names.index("Decide whether this job or the PR's required checks test the bump")
       < names.index("Build against the new pin") < names.index("Collect the gate results")
       < names.index("Close superseded bump PRs for this module"),
       "verify, then the gates, then their verdict, before anything is closed or opened")
last = steps[-1]
expect(last.get("name") == "Fail the job when a gate failed"
       and "steps.gates.outputs.failed != ''" in last.get("if", "")
       and "steps.supersede.outputs.skip != 'true'" in last.get("if", ""),
       "the job fails on a failed gate only after the PR is open, and not when a newer PR made it moot")
cpr = next(s for s in steps if s.get("id") == "cpr")
expect(cpr["with"]["branch"].startswith("chore/bump-") and cpr["with"]["title"].startswith("chore(deps): bump "),
       "branch keeps the chore/bump- prefix, title keeps 'chore(deps): bump' (tooling finds bump PRs by them)")
expect(cpr["with"]["branch"] == "chore/bump-${{ steps.guard.outputs.short }}-${{ steps.guard.outputs.version }}"
       and "${{ steps.guard.outputs.short }} to ${{ steps.guard.outputs.version }}" in cpr["with"]["title"],
       "branch and title name the primary the guard kept")
expect("steps.gates.outputs.verdict" in cpr["with"]["body"] and "steps.guard.outputs.moves" in cpr["with"]["body"],
       "the body lists every module moved and says where it was tested")
outv = yaml.safe_load(ACTION.read_text())["outputs"]["skipped"]["value"]
expect("steps.supersede.outputs.skip" in outv and "steps.guard.outputs.skip" in outv,
       "the skipped output reports either skip")

print("action.yaml auto-merge step")
AM_ID = next(s.get("id") for s in yaml.safe_load(ACTION.read_text())["runs"]["steps"]
             if s.get("name", "").startswith("Auto-merge"))
AM_ENV = {"PR": "42", "MOVES": "github.com/coderaxis/ai-core v0.70.1 v0.70.2"}
# GitHub's answer when the repository setting is off (enablePullRequestAutoMerge).
OFF = ('if [[ "$1 $2" == "pr merge" ]]; then echo "GraphQL: Auto merge is not allowed for this '
       'repository (enablePullRequestAutoMerge)" >&2; exit 1; fi\n'
       'if [[ "$1" == "api" ]]; then echo false; fi\n')
_, calls, out = run_step(AM_ID, pin="v0.70.1", version="v0.70.2", open_prs=[], gh_body=OFF, extra=AM_ENV)
warn = [ln for ln in out.splitlines() if ln.startswith("::warning")]
expect(any('"Allow auto-merge" OFF' in w and "allow_auto_merge=true" in w for w in warn),
       f"setting off: a warning names the setting and the fix: {warn}")
expect('"Allow auto-merge" OFF' in out.split("SUMMARY:", 1)[1], "setting off: the run summary says so too")
_, calls, out = run_step(AM_ID, pin="v0.70.1", version="v0.70.2", open_prs=[], extra=AM_ENV,
                         gh_body='if [[ "$1 $2" == "pr merge" ]]; then exit 0; fi\n')
expect(not any(ln.startswith("::warning") for ln in out.splitlines()) and
       any(c.startswith("pr merge 42") and "--auto" in c for c in calls),
       "auto-merge enabled: no warning")
_, calls, out = run_step(AM_ID, pin="v0.70.1", version="v0.70.2", open_prs=[], extra=AM_ENV,
                         gh_body='if [[ "$1 $2" == "pr merge" ]]; then echo "HTTP 502" >&2; exit 1; fi\n'
                                 'if [[ "$1" == "api" ]]; then echo true; fi\n')
warn = [ln for ln in out.splitlines() if ln.startswith("::warning")]
expect(any("HTTP 502" in w and "allow_auto_merge=true)" in w for w in warn),
       f"another failure: the warning carries GitHub's error, not the setting: {warn}")
_, calls, out = run_step(AM_ID, pin="v0.70.1", version="v0.70.2", open_prs=[],
                         extra={**AM_ENV, "GATES_FAILED": "unit-tests"},
                         gh_body='if [[ "$1 $2" == "pr merge" ]]; then exit 0; fi\n')
expect(not any(c.startswith("pr merge") for c in calls)
       and any(c.startswith("pr edit 42") and "bump-gates-failed" in c and "needs-manual-review" in c
               for c in calls)
       and any(ln.startswith("::warning") and "unit-tests" in ln for ln in out.splitlines()),
       f"a failed gate: labelled, warned, and auto-merge never enabled: {calls}")

print(f"\n{'FAILED' if FAILS else 'passed'}: {FAILS} failure(s)")
sys.exit(1 if FAILS else 0)
