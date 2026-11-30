#!/usr/bin/env python3
"""Self-test for the image language level: one definition, checked on both sides.

Service images compile every package, shared libraries included, at a Go language level below
the toolchain those libraries test with. A library that uses a newer construct passes its own
CI and stops every consumer's image from building (product-core v0.43.0, `new(expr)`).

Three halves:

  THE LIBRARY BUILD, executed. The step is read out of service-ci.yaml and run as bash against
  throwaway modules: one that compiles at the level passes, one that needs a newer level fails
  and says which level, and a malformed level file fails instead of building at nothing.

  THE DOCKERFILE SIDE. DS-0019 passes the canonical template and refuses a Dockerfile that
  compiles at another level, written literally or through the ARG, or through an ARG with no
  default.

  ONE DEFINITION. scripts/go-image-language-level is the only place the level is written: the
  template's default equals it, and no workflow or script carries a `-lang=go1.N` of its own.

Run from the repository root:  python3 scripts/test_image_language_level.py
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "service-ci.yaml"
SCRIPT = REPO / "scripts" / "check-image-language-level.sh"
LEVEL_FILE = REPO / "scripts" / "go-image-language-level"
TEMPLATE = REPO / "templates" / "Dockerfile.service"
STEP = "Module compiles at the image language level"

spec = importlib.util.spec_from_file_location("dockerfile_standard_lang", REPO / "scripts" / "check-dockerfile-standard.py")
ds = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ds  # dataclasses resolve their module by name
spec.loader.exec_module(ds)  # type: ignore[union-attr]

FAILURES: list[str] = []


def expect(cond: bool, msg: str) -> None:
    if cond:
        print(f"  ok - {msg}")
    else:
        FAILURES.append(msg)


def level() -> str:
    return LEVEL_FILE.read_text(encoding="utf-8").strip()


def build_test_steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["build-test"]["steps"]


def the_step() -> dict:
    for s in build_test_steps():
        if s.get("name") == STEP:
            return s
    raise KeyError(f"service-ci.yaml build-test has no step named {STEP!r}")


def module(tmp: Path, name: str, go_directive: str, source: str) -> Path:
    d = tmp / name
    d.mkdir()
    (d / "go.mod").write_text(f"module example.com/{name}\n\ngo {go_directive}\n", encoding="utf-8")
    (d / "lib.go").write_text(source, encoding="utf-8")
    return d


def central(tmp: Path, name: str, level_text: str | None = None) -> Path:
    """A RUNNER_TEMP holding the central scripts where the workflow moves them."""
    runner_temp = tmp / name
    scripts = runner_temp / "ci-workflows-central" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(SCRIPT, scripts / SCRIPT.name)
    if level_text is None:
        shutil.copy(LEVEL_FILE, scripts / LEVEL_FILE.name)
    else:
        (scripts / LEVEL_FILE.name).write_text(level_text, encoding="utf-8")
    return runner_temp


def run_step(workdir: Path, runner_temp: Path) -> tuple[int, str]:
    env = dict(os.environ)
    env.update({"RUNNER_TEMP": str(runner_temp), "GOWORK": "off", "GOPROXY": "off", "GOTOOLCHAIN": "local",
                # Something a runner might carry: the script must not build under it.
                "GOFLAGS": "-gcflags=all=-lang=go1.99"})
    p = subprocess.run(["bash", "-c", the_step()["run"]], cwd=workdir, env=env,
                       capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


PLAIN = "package lib\n\nfunc Double(n int) int { return n * 2 }\n"
# Generics arrived in go1.18, so this compiles at the image level and not at go1.17: a module
# that is too new for a level, whatever the image level is today.
GENERIC = "package lib\n\nfunc First[T any](xs []T) T { return xs[0] }\n"


def test_the_step_runs_the_central_script_for_libraries_only() -> None:
    s = the_step()
    expect("ci-workflows-central/scripts/check-image-language-level.sh" in s["run"],
           "the step runs the central script from where the checkers were moved")
    expect(s.get("if") == "needs.resolve.outputs.repo_kind != 'deployable'",
           "the step runs for every repository that is not a deployable")
    names = [x.get("name") for x in build_test_steps()]
    expect(names.index("Move the central checkers out of the workspace") < names.index(STEP) < names.index("Tests with coverage"),
           "the step runs after the checkers are in place and before the tests")
    expect("continue-on-error" not in s, "the step is a gate, not advisory")


def test_a_module_at_the_level_passes(tmp: Path) -> None:
    rc, out = run_step(module(tmp, "plain", "1.24", GENERIC), central(tmp, "rt-plain"))
    expect(rc == 0 and f"go{level()}" in out, f"a module that compiles at the level passes ({out.strip()[-80:]!r})")


def test_a_module_newer_than_the_level_fails(tmp: Path) -> None:
    rc, out = run_step(module(tmp, "newer", "1.24", GENERIC), central(tmp, "rt-newer", "1.17\n"))
    expect(rc != 0 and "does not compile at Go language level 1.17" in out and "lib.go" in out,
           "a module using a construct newer than the level fails, naming the file and the level")
    rc, out = run_step(module(tmp, "older", "1.24", PLAIN), central(tmp, "rt-older", "1.17\n"))
    expect(rc == 0, "the same level passes a module that stays within it")


def test_a_malformed_level_fails(tmp: Path) -> None:
    for name, text in (("empty", ""), ("word", "latest\n"), ("flag", "1.25 -N\n")):
        rc, out = run_step(module(tmp, f"m-{name}", "1.24", PLAIN), central(tmp, f"rt-{name}", text))
        expect(rc != 0 and "must hold one Go language version" in out, f"a level file holding {text!r} fails")
    runner_temp = central(tmp, "rt-missing")
    (runner_temp / "ci-workflows-central" / "scripts" / LEVEL_FILE.name).unlink()
    rc, out = run_step(module(tmp, "m-missing", "1.24", PLAIN), runner_temp)
    expect(rc != 0 and "is missing" in out, "a missing level file fails")


def ds0019(text: str, tmp: Path) -> "ds.Finding":
    path = tmp / "Dockerfile.case"
    path.write_text(text, encoding="utf-8")
    return ds.go_language_level_pinned(ds.Dockerfile(path, tmp))


def test_the_dockerfile_standard_holds_images_to_the_same_level(tmp: Path) -> None:
    template = TEMPLATE.read_text(encoding="utf-8")
    f = ds0019(template, tmp)
    expect(f.ok and f"go{level()}" in f.evidence and "via" in f.evidence,
           f"the canonical template compiles at the central level ({f.evidence!r})")

    literal = f"FROM golang:1 AS builder\nENV GOFLAGS='-gcflags=all=-lang=go{level()}'\nFROM alpine:3\n"
    expect(ds0019(literal, tmp).ok, "the literal spelling of the central level passes")

    other = "1.1" if level() != "1.1" else "1.2"
    f = ds0019(literal.replace(f"go{level()}", f"go{other}"), tmp)
    expect(not f.ok and f"go{other}" in f.evidence, "a literal other level is refused")

    f = ds0019(re.sub(r"(?m)^ARG GO_LANG_VERSION=.*$", f"ARG GO_LANG_VERSION={other}", template), tmp)
    expect(not f.ok and f"go{other}" in f.evidence, "another level through the ARG default is refused")

    f = ds0019(re.sub(r"(?m)^ARG GO_LANG_VERSION=.*$", "ARG GO_LANG_VERSION", template), tmp)
    expect(not f.ok and "no default" in f.evidence, "an ARG with no default is refused")

    f = ds0019("FROM golang:1 AS builder\nRUN go build ./...\nFROM alpine:3\n", tmp)
    expect(f.ok and "no -lang flag" in f.evidence, "a Dockerfile with no -lang flag passes")

    catalog = yaml.safe_load((REPO / "controls" / "dockerfile-standard.yaml").read_text(encoding="utf-8"))
    bound = [c for c in catalog["controls"] if c.get("detector") == "go_language_level_pinned"]
    expect(len(bound) == 1 and bound[0]["status"] == "active" and bound[0]["severity"] in ("major", "critical"),
           "one active control at a failing severity binds the detector")


def test_the_level_is_written_in_one_place() -> None:
    expect(re.fullmatch(r"1\.\d+", level()) is not None, f"the level file holds one version ({level()!r})")
    m = re.search(r"(?m)^ARG GO_LANG_VERSION=(\S+)$", TEMPLATE.read_text(encoding="utf-8"))
    expect(m is not None and m.group(1) == level(), "the template's GO_LANG_VERSION default is the central level")
    literal = re.compile(r"-lang=go1\.\d")
    stray = []
    for root in (REPO / ".github" / "workflows", REPO / "scripts", REPO / "templates"):
        for path in sorted(root.rglob("*")):
            if not path.is_file() or "testdata" in path.parts or path.name == Path(__file__).name:
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                # Prose may name the flag; a line that is not a comment may not carry a level.
                if literal.search(line) and not line.lstrip().startswith("#"):
                    stray.append(f"{path.relative_to(REPO)}:{n}")
    expect(not stray, f"no workflow, script or template carries its own -lang=go1.N ({stray})")


def main() -> int:
    if shutil.which("go") is None:
        print("error: go is required", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        test_the_step_runs_the_central_script_for_libraries_only()
        test_a_module_at_the_level_passes(tmp)
        test_a_module_newer_than_the_level_fails(tmp)
        test_a_malformed_level_fails(tmp)
        test_the_dockerfile_standard_holds_images_to_the_same_level(tmp)
        test_the_level_is_written_in_one_place()
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED:", file=sys.stderr)
        for f in FAILURES:
            print(f"  - {f}", file=sys.stderr)
        return 1
    print("image language level: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
