#!/usr/bin/env python3
"""Self-test for scripts/contract-test-report.sh and its step in service-ci.yaml.

The report tells a persistence adapter (`<domain>-core-postgres`) that its test run contains no
port contract test. It runs in Build and test for every Go repository in the fleet, so the two
properties that matter are tested separately:

  THE COUNT. Each case builds a small module on disk (the paired core is a local `replace`, so
  nothing here needs the network) and asserts what is counted under which build tags, and which
  cases are reported.

  IT CANNOT FAIL A RUN. Every case asserts exit 0, including a directory that is no module, a
  machine with no Go, and a job summary that cannot be written. The step's own run block is read
  out of service-ci.yaml and executed, with and without the script in the central checkout.

Run from the repository root:  python3 scripts/test_contract_test_report.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "service-ci.yaml"
SCRIPT = REPO / "scripts" / "contract-test-report.sh"
STEP = "Persistence contract tests are present (report only)"
WARNING = "::warning title=Persistence contract suite runs zero tests::"

FAILURES: list[str] = []


def expect(cond: bool, msg: str) -> None:
    if not cond:
        FAILURES.append(msg)


CORE = "example.test/thing-core"
ADAPTER = "example.test/thing-core-postgres"

SUITE = """package repocontracts

import "testing"

type Suite struct{}

func (s Suite) Run(t *testing.T) { t.Run("create then find", func(t *testing.T) {}) }
"""

TAGGED_CONTRACT = """//go:build integration

package adapter

import (
	"testing"

	"example.test/thing-core/contracttest/repocontracts"
)

func TestContract_Repo(t *testing.T) { repocontracts.Suite{}.Run(t) }

func TestContract_Other(t *testing.T) { repocontracts.Suite{}.Run(t) }
"""

OTHER_NAME = """//go:build integration

package adapter

import (
	"testing"

	suite "example.test/thing-core/contracttest/repocontracts"
)

func TestStoreSatisfiesThePort(t *testing.T) { suite.Suite{}.Run(t) }
"""

UNIT_ONLY = """package adapter

import "testing"

// func TestContract_Commented(t *testing.T) {}
func TestSomethingElse(t *testing.T) { _ = "func TestContract_InAString(" }
"""

# A helper named like a test in a file go test does not treat as one.
NOT_A_TEST_FILE = """package adapter

import "testing"

func TestContract_Helper(t *testing.T) {}
"""


def module(root: Path, path: str, files: dict[str, str], core: dict[str, str] | None = None,
           require_core: bool = True) -> Path:
    """A module at root/repo; with `core`, the paired core beside it as a local replace."""
    work = root / "repo"
    work.mkdir(parents=True)
    gomod = f"module {path}\n\ngo 1.22\n"
    if core is not None and require_core:
        gomod += f"\nrequire {CORE} v0.0.0\n\nreplace {CORE} => ../core\n"
    (work / "go.mod").write_text(gomod, encoding="utf-8")
    (work / "adapter.go").write_text("package adapter\n", encoding="utf-8")
    for rel, body in files.items():
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    if core is not None:
        coredir = root / "core"
        coredir.mkdir()
        (coredir / "go.mod").write_text(f"module {CORE}\n\ngo 1.22\n", encoding="utf-8")
        (coredir / "core.go").write_text("package core\n", encoding="utf-8")
        for rel, body in core.items():
            target = coredir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
    return work


def go_env(**extra: str) -> dict:
    env = dict(os.environ)
    env.update({"GOWORK": "off", "GOFLAGS": "-mod=mod", "GOPROXY": "off"})
    env.pop("GITHUB_STEP_SUMMARY", None)
    env.update(extra)
    return env


def report(work: Path, tags: str, **env: str) -> tuple[int, str, str]:
    summary = work.parent / "summary.md"
    env.setdefault("GITHUB_STEP_SUMMARY", str(summary))
    proc = subprocess.run(["bash", str(SCRIPT), tags], cwd=work, env=go_env(**env),
                          capture_output=True, text=True)
    text = summary.read_text(encoding="utf-8") if summary.is_file() else ""
    return proc.returncode, proc.stdout + proc.stderr, text


SUITE_CORE = {"contracttest/repocontracts/suite.go": SUITE}


# ---------------------------------------------------------------------------
# The count
# ---------------------------------------------------------------------------

def test_an_adapter_running_its_suite_is_counted_and_not_reported() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = module(Path(tmp), ADAPTER, {"core_contracts_test.go": TAGGED_CONTRACT}, SUITE_CORE)
        code, out, summary = report(work, "integration")
    expect(code == 0, f"exit {code}\n{out}")
    expect("TestContract functions=2" in out, f"two tagged TestContract functions; got\n{out}")
    expect(f"suites published by {CORE}=1" in out, f"the core publishes one suite; got\n{out}")
    expect(WARNING not in out, f"an adapter that runs its suite must not be reported\n{out}")
    expect("2 `TestContract` function(s)" in summary, f"the summary states the count; got {summary!r}")


def test_a_contract_test_the_tags_do_not_select_is_zero() -> None:
    # The regression the standard names: the file is there, the run does not compile it.
    with tempfile.TemporaryDirectory() as tmp:
        work = module(Path(tmp), ADAPTER, {"core_contracts_test.go": TAGGED_CONTRACT}, SUITE_CORE)
        code, out, summary = report(work, "")
    expect(code == 0, f"exit {code}\n{out}")
    expect("TestContract functions=0" in out, f"without the tag nothing is selected; got\n{out}")
    expect(WARNING in out, f"zero contract tests in the run must be reported\n{out}")
    expect("publishes 1 contracttest suite(s) and this adapter runs none" in out,
           f"a published suite that is not run is named as a wiring gap\n{out}")
    expect("zero" in summary and ADAPTER in summary, f"the summary names the adapter; got {summary!r}")


def test_an_adapter_with_no_suite_upstream_is_reported_as_backlog() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = module(Path(tmp), ADAPTER, {"unit_test.go": UNIT_ONLY}, {})
        code, out, _ = report(work, "integration")
    expect(code == 0, f"exit {code}\n{out}")
    expect("TestContract functions=0" in out,
           f"a commented-out function and a string are not tests; got\n{out}")
    expect(WARNING in out, f"an adapter with no contract test must be reported\n{out}")
    expect("publishes no contracttest suite yet" in out, f"no suite upstream is said so\n{out}")


def test_a_suite_run_under_another_test_name_is_not_reported() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = module(Path(tmp), ADAPTER, {"integration_test.go": OTHER_NAME}, SUITE_CORE)
        code, out, summary = report(work, "integration")
    expect(code == 0, f"exit {code}\n{out}")
    expect("TestContract functions=0" in out and "importing a contracttest suite=1" in out,
           f"the importer is counted, the function is not; got\n{out}")
    expect(WARNING not in out, f"a suite that runs under another name is not zero\n{out}")
    expect("none from a function named" in summary, f"the summary says how it runs; got {summary!r}")


def test_only_test_files_count() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = module(Path(tmp), ADAPTER, {"helpers.go": NOT_A_TEST_FILE}, {})
        code, out, _ = report(work, "integration")
    expect(code == 0, f"exit {code}\n{out}")
    expect("TestContract functions=0" in out and WARNING in out,
           f"a function in a non-test file never runs and must not count; got\n{out}")


def test_an_adapter_without_its_core_is_still_reported() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = module(Path(tmp), ADAPTER, {"unit_test.go": UNIT_ONLY})
        code, out, _ = report(work, "integration")
    expect(code == 0, f"exit {code}\n{out}")
    expect(f"suites published by {CORE}=unknown" in out, f"no paired core is unknown; got\n{out}")
    expect(WARNING in out and "could not be read" in out, f"reported, with the reason\n{out}")


def test_a_module_that_is_not_an_adapter_is_left_alone() -> None:
    for path in ("example.test/thing-core", "example.test/thing-service",
                 "example.test/thing-core-postgres-tools"):
        with tempfile.TemporaryDirectory() as tmp:
            work = module(Path(tmp), path, {"unit_test.go": UNIT_ONLY})
            code, out, summary = report(work, "integration")
        expect(code == 0, f"{path}: exit {code}\n{out}")
        expect("is not a persistence adapter" in out, f"{path}: must be left alone; got\n{out}")
        expect("::warning" not in out and summary == "",
               f"{path}: no annotation and no summary line; got\n{out}\n{summary!r}")


# ---------------------------------------------------------------------------
# It cannot fail a run
# ---------------------------------------------------------------------------

def test_no_module_no_go_and_no_summary_all_exit_zero() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        code, out, _ = report(Path(tmp), "integration")
        expect(code == 0 and "::warning" not in out and "::error" not in out,
               f"a directory that is no module: exit {code}\n{out}")

    with tempfile.TemporaryDirectory() as tmp:
        work = module(Path(tmp), ADAPTER, {"unit_test.go": UNIT_ONLY}, {})
        # A PATH with bash's own tools and no go.
        bindir = Path(tmp) / "bin"
        bindir.mkdir()
        for tool in ("bash", "grep", "sed", "sort", "head"):
            found = shutil.which(tool)
            if found:
                (bindir / tool).symlink_to(found)
        code, out, _ = report(work, "integration", PATH=str(bindir))
        expect(code == 0 and "::error" not in out, f"no go on PATH: exit {code}\n{out}")

        code, out, _ = report(work, "integration",
                              GITHUB_STEP_SUMMARY=str(Path(tmp) / "no" / "such" / "dir" / "s.md"))
        expect(code == 0, f"an unwritable job summary: exit {code}\n{out}")
        expect(WARNING in out, f"the annotation does not depend on the summary\n{out}")


def test_the_script_has_no_failing_exit() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    lines = [ln.strip() for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    expect(not any(ln.startswith("set ") and ("errexit" in ln or "-e" in ln.split()[1]) for ln in lines),
           "contract-test-report.sh must not run under errexit: a report cannot fail a run")
    exits = [ln for ln in lines if ln.startswith("exit ") or " exit " in f" {ln} "]
    expect(exits == ["exit 0"], f"the only exit is `exit 0`; found {exits}")
    expect("::error" not in text, "a report writes no ::error annotation")


def build_test_steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["build-test"]["steps"]


def test_the_step_is_wired_as_a_report() -> None:
    steps = build_test_steps()
    names = [s.get("name") for s in steps]
    expect(STEP in names, f"build-test has no step named {STEP!r}")
    if STEP not in names:
        return
    step = steps[names.index(STEP)]
    expect(step.get("continue-on-error") is True, "the report step must be continue-on-error")
    expect("if" not in step, "the report step carries no condition of its own")
    expect(names.index(STEP) > names.index("Tests with coverage"),
           "the report runs after the tests it describes")
    expect(names.index(STEP) > names.index("Move the central checkers out of the workspace"),
           "the report needs the central checkout")
    expect(step["env"].get("GO_TAGS") == "${{ inputs.go_build_tags }}",
           "the report reads the tags the tests ran with, through env")
    expect("${{" not in step["run"], "no expression is interpolated into the run block")
    expect("contract-test-report.sh" in step["run"], "the step runs the central script")


def run_step(work: Path, runner_temp: Path, tags: str) -> tuple[int, str]:
    names = [s.get("name") for s in build_test_steps()]
    block = build_test_steps()[names.index(STEP)]["run"]
    script = work.parent / "step.sh"
    script.write_text(block, encoding="utf-8")
    # As GitHub runs `shell: bash`: errexit and pipefail on.
    proc = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
                          cwd=work, capture_output=True, text=True,
                          env=go_env(RUNNER_TEMP=str(runner_temp), GO_TAGS=tags,
                                     GITHUB_STEP_SUMMARY=str(work.parent / "summary.md")))
    return proc.returncode, proc.stdout + proc.stderr


def test_the_step_executed_never_fails() -> None:
    if STEP not in [s.get("name") for s in build_test_steps()]:
        return
    with tempfile.TemporaryDirectory() as tmp:
        work = module(Path(tmp), ADAPTER, {"core_contracts_test.go": TAGGED_CONTRACT}, SUITE_CORE)
        central = Path(tmp) / "runner_temp" / "ci-workflows-central" / "scripts"
        central.mkdir(parents=True)

        code, out = run_step(work, Path(tmp) / "runner_temp", "integration")
        expect(code == 0 and "nothing reported" in out,
               f"a central checkout without the script is a log line: exit {code}\n{out}")

        shutil.copy(SCRIPT, central / SCRIPT.name)
        code, out = run_step(work, Path(tmp) / "runner_temp", "integration")
        expect(code == 0 and "TestContract functions=2" in out and WARNING not in out,
               f"the step counts what the tagged run holds: exit {code}\n{out}")

        code, out = run_step(work, Path(tmp) / "runner_temp", "")
        expect(code == 0 and WARNING in out,
               f"zero is reported and the step still passes: exit {code}\n{out}")

        (central / SCRIPT.name).write_text("#!/usr/bin/env bash\nexit 7\n", encoding="utf-8")
        code, out = run_step(work, Path(tmp) / "runner_temp", "integration")
        expect(code == 0, f"even a script that exits non-zero cannot fail the step: exit {code}\n{out}")


def main() -> int:
    if shutil.which("go") is None:
        print("contract-test-report self-test: go is required")
        return 1
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        test()
    if FAILURES:
        print(f"contract-test-report self-test: {len(FAILURES)} failure(s)")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print(f"contract-test-report self-test: OK ({len(tests)} test(s)) - an adapter whose tagged run "
          "holds no contract test is reported, one that runs its suite under any test name is not, "
          "no other module is touched, and neither the script nor its step can fail a run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
