#!/usr/bin/env python3
"""What the shared workflows store, and that no check depends on storing it.

On 2026-12-27 GitHub refused every artifact of an organization ("Artifact storage quota has been
hit"), and up to five checks of a service went red in the step AFTER the one that had decided them: the tests had
passed, the policies held, and nothing could be merged or released. Most of those files were reports
nobody ever read; the log says the same.

So, in every workflow another repository calls:
  - what is stored is listed below, with who reads it and for how long it is needed;
  - storing it cannot fail the job;
  - and the check itself still can. For each check that used to store a report, this runs the
    workflow's own step, text and all, against an example that breaks its rule (it must fail) and
    one that keeps it (it must pass).

Run: python3 scripts/test_stored_artifacts.py   (needs PyYAML, git and Go)
"""
from __future__ import annotations

import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

# (workflow, step) -> (days, who reads it).
STORED = {
    ("service-ci.yaml", "Upload coverage"): (14, "the fleet's coverage survey: a person, from every repository's newest run"),
    ("service-ci.yaml", "Upload the verified-tree record"): (7, "the next run on main: scripts/tree-verified.py refuses an older one"),
    ("module-release.yaml", "Keep a copy of the SBOMs"): (90, "audit; the lasting copy is the release's own asset"),
    ("fleet-governance.yaml", "Upload the requirement-chain artifact this fleet yields"): (14, "whoever regenerates the committed copy: gh run download"),
}
# This repository's own lane, which no other repository calls.
OWN = {"ci.yaml", "release.yaml"}

failures: list[str] = []


def expect(condition: bool, message: str) -> None:
    if not condition:
        failures.append(message)


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def every_upload_is_listed_and_cannot_fail_the_job() -> None:
    seen = set()
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        if path.name in OWN:
            continue
        for job in (workflow(path.name).get("jobs") or {}).values():
            for step in job.get("steps") or []:
                if not str(step.get("uses", "")).startswith("actions/upload-artifact@"):
                    continue
                key = (path.name, step.get("name"))
                seen.add(key)
                if key not in STORED:
                    failures.append(f"{key} stores an artifact that is not in STORED: say who reads it, or print it in the log")
                    continue
                expect(step.get("continue-on-error") is True, f"{key}: storing it must not be able to fail the job")
                days = (step.get("with") or {}).get("retention-days")
                expect(days == STORED[key][0], f"{key}: retention-days is {days!r}, STORED says {STORED[key][0]}")
    expect(seen == set(STORED), f"in STORED and in no workflow: {sorted(set(STORED) - seen)}")


class Check:
    """One check's step, run as GitHub runs it, in a directory of its own."""

    def __init__(self, file: str, step: str, inputs: dict[str, str] | None = None, env: dict[str, str] | None = None, when: str | None = None):
        self.what = f"{file}: {step}"
        self.inputs, self.env = inputs or {}, env or {}
        found = [(j, s) for j in workflow(file)["jobs"].values() for s in j.get("steps") or [] if s.get("name") == step]
        assert len(found) == 1, f"{self.what}: {len(found)} steps of that name"
        job, self.step = found[0]
        for where, node in (("job", job), ("step", self.step)):
            expect(not node.get("continue-on-error"), f"{self.what}: the {where} is continue-on-error, so the check cannot fail")
        # A check that does not run cannot fail either. Its condition is part of it: written here, so
        # that narrowing it takes a change in this file too.
        expect(self.step.get("if") == when, f"{self.what}: it runs if {self.step.get('if')!r}, this test knows {when!r}")

    def run(self, directory: Path) -> subprocess.CompletedProcess:
        def value(m: re.Match) -> str:
            name = m.group(1).strip()
            assert name in self.inputs, f"{self.what}: no value for {name}"
            return self.inputs[name]
        fill = lambda text: re.sub(r"\$\{\{(.*?)\}\}", value, str(text))
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "GIT_"))}
        env.update({k: fill(v) for k, v in (self.step.get("env") or {}).items()})
        env.update(self.env)
        shell = ["bash", "--noprofile", "--norc", "-eo", "pipefail"] if self.step.get("shell") == "bash" else ["bash", "-e"]
        script = directory.parent / "step.sh"
        script.write_text(fill(self.step["run"]), encoding="utf-8")
        cwd = directory / self.step.get("working-directory", ".")
        return subprocess.run([*shell, str(script)], cwd=cwd, env=env, capture_output=True, text=True)

    def judge(self, directory: Path, passes: bool, says: str = "") -> None:
        p = self.run(directory)
        out = p.stdout + p.stderr
        expect((p.returncode == 0) is passes,
               f"{self.what}: exit {p.returncode} on an example that {'keeps' if passes else 'breaks'} its rule\n{out[-1500:]}")
        expect(says in out, f"{self.what}: the log does not say {says!r}, and there is no report to look it up in\n{out[-1500:]}")


def place(tmp: Path, name: str, source: Path | None, tools: str) -> Path:
    """A checkout: a copy of source with the central checkout beside it, as the job has them."""
    d = tmp / name / "work"
    if source is None:
        d.mkdir(parents=True)
    else:
        shutil.copytree(source, d)
    (d / tools).symlink_to(ROOT, target_is_directory=True)
    return d


def git(directory: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(directory), "-c", "user.name=t", "-c", "user.email=t@example.com", *args], check=True, capture_output=True)


def every_check_still_fails(tmp: Path) -> None:
    fixtures, data = ROOT / "fixtures", ROOT / "scripts" / "testdata"

    runner = tmp / "runner"
    runner.mkdir()
    c = Check("service-ci.yaml", "UUID version policy", env={"RUNNER_TEMP": str(runner)})
    c.judge(place(tmp, "uuid-bad", fixtures / "uuid-policy-violating", ".uuid-tools"), False, "[UUID-0001]")
    c.judge(place(tmp, "uuid-good", fixtures / "uuid-policy-conformant", ".uuid-tools"), True)

    c = Check("service-ci.yaml", "Gateways enforce the shared security baseline (RFC-0039)")
    c.judge(place(tmp, "gateway-bad", fixtures / "gateway-baseline-violating", ".gateway-tools"), False, "[GW-0001]")
    c.judge(place(tmp, "gateway-good", fixtures / "gateway-baseline-conformant", ".gateway-tools"), True)

    c = Check("dockerfile-standard.yaml", "Enforce Dockerfile standard (ADR-0073)", {
        "inputs.dockerfile": "Dockerfile", "inputs.capabilities": "http-api", "inputs.fail_on": "major", "github.repository": "o/inboxxhq-example-service"})
    template = (ROOT / "templates" / "Dockerfile.service").read_text(encoding="utf-8")
    for blank, filled in {"__SERVICE_NAME__": "example", "__REPO_NAME__": "inboxxhq-example-service",
                          "__CAPABILITY_LIST__": "http-api", "__SERVICE_PORT__": "4000"}.items():
        template = template.replace(blank, filled)
    good = place(tmp, "docker-good", None, ".dockerfile-standard-tools")
    (good / "Dockerfile").write_text(template, encoding="utf-8")
    c.judge(good, True)
    bad = place(tmp, "docker-bad", None, ".dockerfile-standard-tools")
    (bad / "Dockerfile").write_text("FROM node:latest\nRUN echo hi\n", encoding="utf-8")
    c.judge(bad, False, "DS-0004")

    c = Check("openapi-contract.yaml", "Enforce API-contract controls (ADR-0048, ADR-0067, RFC-0001)")
    bad = place(tmp, "api-bad", None, ".api-contract-tools")
    (bad / "docs").mkdir()
    (bad / "docs" / "openapi.json").write_text('{"openapi":"3.0.0","info":{"title":"x","version":"1"},"paths":{}}', encoding="utf-8")
    c.judge(bad, False, "::error")
    c.judge(place(tmp, "api-good", None, ".api-contract-tools"), True)

    c = Check("schema-compatibility.yaml", "Schema lint (DDL conventions)", {"github.base_ref": "main"}, when="github.event_name == 'pull_request'")
    for name, passes in (("schema-lint-violating", False), ("schema-lint-conformant", True)):
        d = place(tmp, name, None, ".coderaxis-ci")
        git(d, "init", "-q", "-b", "main")
        (d / "go.mod").write_text("module example.com/x\n\ngo 1.26\n", encoding="utf-8")
        git(d, "add", "go.mod")
        git(d, "commit", "-qm", "base")
        git(d, "update-ref", "refs/remotes/origin/main", "HEAD")
        shutil.copytree(fixtures / name / "schema", d / "schema")
        git(d, "add", "schema")
        git(d, "commit", "-qm", "migrations")
        c.judge(d, passes, "" if passes else "SCHEMA-0002")

    c = Check("terraform-ci-identity.yaml", "Enforce CI identity controls (ADR-0051, ADR-0110)", {"inputs.roots": "root", "inputs.fail_on": "major"})
    for name, passes in (("ci-identity-violation-fixture", False), ("ci-identity-fixture", True)):
        d = place(tmp, name, None, ".ci-identity-tools")
        shutil.copytree(data / name, d / "root")
        c.judge(d, passes, "" if passes else "[CID-0001]")

    c = Check("docs-governance.yaml", "Enforce documentation governance (ADR-0081)", {
        "inputs.docs_root": "docs", "inputs.fail_on": "major", "inputs.grace": "0", "inputs.source_roots": "", "inputs.peer_roots": ""})
    for name, passes in (("docs-good", True), ("docs-bad", False)):
        d = place(tmp, name, None, ".docs-governance-tools")
        shutil.copytree(data / "docs-governance-fixture", d / "docs")
        if not passes:
            adr = d / "docs" / "adrs" / "ADR-0001-example-decision.md"
            adr.write_text(re.sub(r"(?s)\A---.*?\n---\n", "", adr.read_text(encoding="utf-8")), encoding="utf-8")
        c.judge(d, passes, "" if passes else "DOC-")

    ports = runpy.run_path(str(ROOT / "scripts" / "test_service_ports.py"))
    for name, passes in (("ports-good", True), ("ports-bad", False)):
        d = place(tmp, name, None, "ci-workflows")
        tree = dict(ports["BASE_TREE"])
        if not passes:
            tree["infra/inboxxhq-infra/services/alpha-service/base/service.yaml"] = ports["service_yaml"]("alpha-service", 9999, 50051, 9464)
        for rel, text in tree.items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text(text, encoding="utf-8")
        c = Check("service-ports.yaml", "Service ports (RFC-0007 §10)", {"inputs.fail_on": "major"}, {"GITHUB_WORKSPACE": str(d)})
        c.judge(d, passes, "" if passes else "SP-")


def coverage(tmp: Path) -> None:
    """The gate reads the profile the tests wrote; the stored copy gives the same figures."""
    d = tmp / "coverage" / "work"
    d.mkdir(parents=True)
    runner = tmp / "coverage" / "runner"
    runner.mkdir()
    (runner / "ci-workflows-central").symlink_to(ROOT, target_is_directory=True)
    (d / "go.mod").write_text("module example.com/x\n\ngo 1.25\n", encoding="utf-8")
    (d / "x.go").write_text("package x\n\nfunc A(b bool) int {\n\tif b {\n\t\treturn 1\n\t}\n\treturn 2\n}\n\nfunc B() int {\n\treturn 3\n}\n", encoding="utf-8")
    # Two test binaries, each naming every block, as -coverpkg writes them: half of it is covered.
    blocks = ["x.go:3.20,4.7 1", "x.go:4.7,6.3 1", "x.go:7.2,7.10 1", "x.go:10.14,12.2 1"]
    lines = ["mode: atomic"] + [f"example.com/x/{b} {c}" for run in ((1, 0, 0, 0), (2, 5, 0, 0)) for b, c in zip(blocks, run)]
    (d / "coverage.out").write_text("\n".join(lines) + "\n", encoding="utf-8")

    for threshold, passes in (("80", False), ("50", True)):
        c = Check("service-ci.yaml", "Enforce the tier's coverage threshold",
                  {"needs.resolve.outputs.coverage_threshold": threshold, "needs.resolve.outputs.tier": "tier-1"},
                  {"RUNNER_TEMP": str(runner), "GOFLAGS": "", "GOWORK": "off"})
        c.judge(d, passes, "coverage 50.0%")

    steps = [s.get("name") for s in workflow("service-ci.yaml")["jobs"]["build-test"]["steps"]]
    expect(steps.index("Enforce the tier's coverage threshold") < steps.index("Compact the coverage profile for storage") < steps.index("Upload coverage"),
           "the gate must read the profile before it is compacted")
    compact = next(s for s in workflow("service-ci.yaml")["jobs"]["build-test"]["steps"] if s.get("name") == "Compact the coverage profile for storage")
    before = (d / "coverage.out").read_text(encoding="utf-8")
    subprocess.run(["bash", "-c", compact["run"]], cwd=d, env={**os.environ, "RUNNER_TEMP": str(runner)}, check=True, capture_output=True)
    stored = runner / "coverage-compact" / "coverage.out"
    expect((d / "coverage.out").read_text(encoding="utf-8") == before, "compacting must not touch the profile the gate read")
    expect(stored.read_text(encoding="utf-8").splitlines() == ["mode: atomic", *sorted(f"example.com/x/{b} {c}" for b, c in zip(blocks, (3, 5, 0, 0)))],
           f"one line per block, its counts added up:\n{stored.read_text(encoding='utf-8')}")
    figures = [subprocess.run(["go", "tool", "cover", f"-func={f}"], cwd=d, env={**os.environ, "GOWORK": "off"}, capture_output=True, text=True, check=True).stdout
               for f in (d / "coverage.out", stored)]
    expect(figures[0] == figures[1], f"go tool cover reads other figures from the stored copy:\n{figures[0]}\n{figures[1]}")
    bad = subprocess.run([sys.executable, str(ROOT / "scripts" / "compact-coverage.py"), str(d / "x.go")], capture_output=True, text=True)
    expect(bad.returncode != 0, "a file that is no profile must be refused, not stored empty")


def a_release_still_needs_its_sboms(tmp: Path) -> None:
    c = Check("module-release.yaml", "Both SBOMs were produced", when="steps.ver.outputs.releasable == 'true'")
    d = tmp / "sbom" / "work"
    d.mkdir(parents=True)
    c.judge(d, False, "sbom.spdx.json was not produced")
    (d / "sbom.spdx.json").write_text("{}", encoding="utf-8")
    (d / "sbom.cyclonedx.json").write_text("", encoding="utf-8")
    c.judge(d, False, "sbom.cyclonedx.json was not produced")
    (d / "sbom.cyclonedx.json").write_text("{}", encoding="utf-8")
    c.judge(d, True)
    steps = workflow("module-release.yaml")["jobs"]["release"]["steps"]
    sboms = [s for s in steps if str(s.get("uses", "")).startswith("anchore/sbom-action@")]
    expect(len(sboms) == 2, "module-release.yaml: two SBOMs, SPDX and CycloneDX")
    for s in sboms:
        expect(s["with"].get("upload-artifact") is False, f"{s['name']}: the action stores its own artifact, and a refusal fails the release after its tag")
        expect(not s.get("continue-on-error"), f"{s['name']}: the SBOM itself is required")


def main() -> int:
    every_upload_is_listed_and_cannot_fail_the_job()
    with tempfile.TemporaryDirectory() as t:
        every_check_still_fails(Path(t))
        coverage(Path(t))
        a_release_still_needs_its_sboms(Path(t))
    if failures:
        print("\n\n".join(f"FAIL {f}" for f in failures))
        return 1
    print("stored artifacts self-test: OK - four things are stored, each with a reader and none able to fail a job; the nine checks still run, and still fail on an example that breaks their rule; a release still needs its SBOMs; and the stored coverage gives the same figures.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
