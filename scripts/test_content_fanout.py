#!/usr/bin/env python3
"""content-fanout.yaml: who is told that a shared artifact moved, and that a gap is never quiet.

From 2026-12-26 to 2026-12-28 every fan-out of frontend-core stopped at its first step: a tool had
joined the list of its consumers, the service catalog has no entry for a tool, and so two deployed
apps were not told either. The run was red each time and nobody knew. This runs the workflow's own
steps against small catalogs.

Run: python3 scripts/test_content_fanout.py   (needs PyYAML)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

JOBS = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github" / "workflows" / "content-fanout.yaml").read_text(encoding="utf-8"))["jobs"]
failures: list[str] = []


def expect(condition: bool, message: str) -> None:
    if not condition:
        failures.append(message)


def step(job: str, name: str) -> dict:
    return next(s for s in JOBS[job]["steps"] if s.get("name") == name)


def run(body: str, env: dict[str, str], cwd: str) -> tuple[int, str, dict[str, str]]:
    out = Path(cwd) / "out"
    out.write_text("")
    p = subprocess.run(["bash", "-e", "-c", body], cwd=cwd, capture_output=True, text=True, env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out), **env})
    return p.returncode, p.stdout + p.stderr, dict(l.split("=", 1) for l in out.read_text().splitlines() if "=" in l)


def resolve(consumers: list[str], services: list[str], tools: list[str] = ()) -> tuple[int, str, dict[str, str]]:
    with tempfile.TemporaryDirectory() as t:
        root = Path(t) / "catalog-checkout"
        (root / "catalog" / "services").mkdir(parents=True)
        (root / "generated" / "artifact-graph").mkdir(parents=True)
        graph = {"consumers": {"frontend-core": consumers}, "nodes": {n: {"type": "tool" if n in tools else "deployable"} for n in consumers}}
        (root / "generated" / "artifact-graph" / "artifact-graph.generated.json").write_text(json.dumps(graph))
        for s in services:
            (root / "catalog" / "services" / f"{s}.yaml").write_text(yaml.safe_dump({"name": s, "deployable_repository": {"organization": "apps", "name": s}}))
        return run(step("resolve", "Resolve the consumer list")["run"],
                   {"CATALOG_ROOT": str(root), "CATALOG_REPO": "o/catalog", "GITHUB_REPOSITORY": "o/frontend-core"}, t)


def told(out: dict[str, str]) -> list[str]:
    return [c["repository"] for c in json.loads(out.get("consumers", "[]"))]


def report(unresolved: str, result: str = "success") -> int:
    with tempfile.TemporaryDirectory() as t:
        return run(step("fan-out-report", "Fail if any consumer was not notified")["run"],
                   {"RESULT": result, "CONSUMERS": "[]", "COUNT": "2", "UNRESOLVED": unresolved, "ARTIFACT": "frontend-core", "SHA": "abc"}, t)[0]


def main() -> int:
    rc, log, out = resolve(["app", "console"], ["app", "console"])
    expect(rc == 0 and told(out) == ["apps/app", "apps/console"] and out["unresolved"] == "", f"every consumer placed: {rc} {out}")

    rc, log, out = resolve(["app", "console", "operator"], ["app", "console"], tools=["operator"])
    expect(rc == 0 and told(out) == ["apps/app", "apps/console"], f"a tool must not stop the apps from being told: {rc}\n{log}")
    expect(out.get("unresolved") == "" and "operator uses frontend-core and is not told" in log, "a tool is no gap in the catalog, and the log says it was not told")

    rc, log, out = resolve(["app", "lost"], ["app"])
    expect(rc == 0 and told(out) == ["apps/app"], f"a consumer nobody can place must not silence the others: {rc}\n{log}")
    expect(out.get("unresolved") == "lost" and "lost: not found in catalog/services" in log, f"and it is named: {out}\n{log}")
    expect(report("lost") != 0, "a consumer that was not told fails the run")
    expect(report("", "failure") != 0, "a notification that failed fails the run")
    expect(report("") == 0, "everybody told passes")

    for consumers, tools, why in ((["lost"], [], "nobody can be placed"), (["operator"], ["operator"], "only tools"), ([], [], "no consumer at all")):
        rc, log, _ = resolve(consumers, [], tools)
        expect(rc != 0 and "::error::" in log, f"{why}: a run that tells nobody must fail\n{log}")

    alert = JOBS["tell"]
    expect(set(alert["needs"]) == set(JOBS) - {"tell"}, "the alert must watch every other job")
    expect(alert["if"] == "always() && contains(needs.*.result, 'failure')", f"the alert must run after a failure: {alert['if']}")
    expect(any("ci-slack-notify@" in str(s.get("uses", "")) for s in alert["steps"]), "the alert must reach a person")

    if failures:
        print("\n".join(f"FAIL {f}" for f in failures))
        return 1
    print("content fan-out self-test: OK - whoever can be placed is told, a tool is named and not a gap, a consumer nobody can place fails the run after the others were told, and a failure is posted.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
