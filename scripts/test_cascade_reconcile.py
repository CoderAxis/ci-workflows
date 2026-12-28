#!/usr/bin/env python3
"""Tests for scripts/cascade_reconcile.py against a stubbed GitHub API (no network)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cascade_reconcile as cr  # noqa: E402
from test_frontend_core_pin import FakeCore  # noqa: E402  (frontend-core as a commit graph)

FAILS = 0


def expect(cond: bool, msg: str) -> None:
    global FAILS
    print(f"  {'ok  ' if cond else 'FAIL'}  {msg}")
    FAILS += 0 if cond else 1


class StubApi:
    def __init__(self, files: dict[str, str], tags: dict[str, list[str]], heads: dict[str, str],
                 core: FakeCore | None = None):
        self.files, self.tags, self.heads, self.core = files, tags, heads, core or FakeCore(CORE_DAG)

    def get(self, owner, path, raw=False):
        if "/compare/" in path or ("/commits/" in path and path.endswith("/pulls")):
            return self.core.get(owner, path, raw)
        parts = path.split("/")
        repo = parts[3]
        if "/git/matching-refs/tags/" in path:
            return [{"ref": f"refs/tags/{t}"} for t in self.tags.get(repo, [])]
        if path.endswith("/commits/HEAD"):
            return {"sha": self.heads[repo]} if repo in self.heads else None
        if "/contents/" in path:
            return self.files.get(f"{repo}/{path.split('/contents/', 1)[1]}")
        return None


def node(name, org, typ, module=None, service=""):
    n = {"name": name, "type": typ, "service": service,
         "repository": {"organization": org, "name": name}}
    if module:
        n["module_path"] = module
    return n


GRAPH = {
    "nodes": {
        "contracts-go": node("contracts-go", "coderaxis", "shared-library", "github.com/coderaxis/contracts-go"),
        "org-core": node("org-core", "coderaxis", "core", "github.com/coderaxis/org-core", "org"),
        "org-core-postgres": node("org-core-postgres", "coderaxis", "schema", "github.com/coderaxis/org-core-postgres", "org"),
        "org-service": node("org-service", "InboxxHQ-CoderAxis", "deployable", service="org"),
        "org-bff": node("org-bff", "InboxxHQ-CoderAxis", "deployable", service="org-bff"),
        "cyclic": node("cyclic", "InboxxHQ-CoderAxis", "deployable"),
        "frontend-core": node("frontend-core", "coderaxis", "shared-library"),
        "web-app": node("web-app", "InboxxHQ-CoderAxis", "deployable"),
        "web-console": node("web-console", "InboxxHQ-CoderAxis", "deployable"),
    },
    "consumers": {
        "contracts-go": ["org-core", "org-service", "org-bff", "cyclic"],
        "org-core": ["org-core-postgres", "org-service"],  # org-bff edge missing on purpose
        "org-core-postgres": ["org-service"],
        "frontend-core": ["web-app", "web-console"],
    },
    "release_order": [["contracts-go", "frontend-core"], ["org-core"], ["org-core-postgres"],
                      ["org-service", "org-bff", "web-app", "web-console"]],
    "unorderable": ["cyclic"],
}

FILES = {
    "org-core/go.mod": "module github.com/coderaxis/org-core\n\nrequire github.com/coderaxis/contracts-go v0.146.0\n",
    "org-core-postgres/go.mod": ("module github.com/coderaxis/org-core-postgres\n\nrequire (\n"
                                 "\tgithub.com/coderaxis/org-core v0.40.0\n"
                                 "\tgithub.com/coderaxis/contracts-go v0.83.0 // indirect\n)\n"),
    "org-service/go.mod": ("module github.com/InboxxHQ-CoderAxis/org-service\n\nrequire (\n"
                           "\tgithub.com/coderaxis/contracts-go v0.83.0\n"
                           "\tgithub.com/coderaxis/org-core v0.44.0\n"
                           "\tgithub.com/coderaxis/org-core-postgres v1.32.0\n)\n"),
    "org-bff/go.mod": ("module github.com/InboxxHQ-CoderAxis/org-bff\n\nrequire (\n"
                       "\tgithub.com/coderaxis/org-core v0.40.0\n"
                       "\tgithub.com/coderaxis/contracts-go v0.0.0-20260101000000-abcdefabcdef\n)\n"),
    "cyclic/go.mod": "module x/cyclic\n\nrequire github.com/coderaxis/contracts-go v0.1.0\n",
    "web-app/.frontend-core-ref": "core_repo=coderaxis/frontend-core\ncore_sha=" + "a" * 40 + "\n",
    "web-console/.frontend-core-ref": "core_repo=coderaxis/frontend-core\ncore_sha=" + "b" * 40 + "\n",
}
TAGS = {"contracts-go": ["v0.83.0", "v0.146.0", "v0.9.0", "not-a-tag"],
        "org-core": ["v0.40.0", "v0.46.0"], "org-core-postgres": ["v1.31.0", "v1.32.0"]}
HEADS = {"frontend-core": "b" * 40}
# frontend-core: a <- b (the tip). c is the head of an open pull request, branched from a.
CORE_DAG = {"a" * 40: [], "b" * 40: ["a" * 40], "c" * 40: ["a" * 40]}


def main() -> int:
    r = cr.plan(GRAPH, StubApi(FILES, TAGS, HEADS), set())
    by = {b["name"]: b for b in r["bumps"]}

    print("\ncascade reconcile: lag from ground truth")
    expect("org-core" not in by, "a consumer already on every newest release is not bumped")
    expect("org-core-postgres" in by and by["org-core-postgres"]["module"].endswith("/org-core"),
           "an indirect require is ignored; the direct one that lags is bumped")
    svc = by.get("org-service", {})
    expect(svc.get("module", "").endswith("/contracts-go") and svc.get("version") == "v0.146.0",
           "primary is the most upstream lagging module, at its newest semver tag (not lexical)")
    expect(svc.get("companions") == "github.com/coderaxis/org-core@v0.46.0",
           "every other lagging module moves in the same change; one already current does not")
    expect(svc.get("requires") == sorted(["github.com/coderaxis/contracts-go", "github.com/coderaxis/org-core",
                                          "github.com/coderaxis/org-core-postgres"]),
           "requires lists every direct platform pin for the pin policy gate")

    print("\ncascade reconcile: what the release fan-out cannot see")
    expect("org-bff requires org-core but the graph has no edge" in r["drift"],
           "a direct require with no graph edge is reported as drift")
    expect(by.get("org-bff", {}).get("module", "").endswith("/org-core"),
           "and the consumer behind that missing edge is still bumped")
    expect(any("pseudo" in s or "not a release tag" in s for s in r["skipped"]),
           "a pseudo-version pin is reported, not guessed at")
    expect("cyclic" not in by and any(s.startswith("cyclic:") for s in r["skipped"]),
           "a consumer in a dependency cycle is withheld, as the release fan-out withholds it")

    print("\ncascade reconcile: shared source pinned by commit")
    names = {f["name"] for f in r["frontends"]}
    expect(names == {"web-app"}, "only the frontend whose core_sha differs from the tip is re-announced")

    expect(not r["frontends_held"], "a pin the tip contains is not held")

    # A tool uses frontend-core and has no workflow to hear of it: re-announcing reached nobody, hourly.
    graph = json.loads(json.dumps(GRAPH))
    graph["nodes"]["operator"] = {**graph["nodes"]["web-app"], "name": "operator", "type": "tool",
                                  "repository": {**graph["nodes"]["web-app"]["repository"], "name": "operator"}}
    graph["consumers"]["frontend-core"].append("operator")
    tool = cr.plan(graph, StubApi(dict(FILES, **{"operator/.frontend-core-ref": FILES["web-app/.frontend-core-ref"]}), TAGS, HEADS), set())
    expect({f["name"] for f in tool["frontends"]} == {"web-app"} and any(s.startswith("operator: a tool") for s in tool["skipped"]),
           f"a tool is not re-announced to, and the report says so: {tool['frontends']}")

    # 2026-12-24: inboxxhq-web-app pinned the head of the open frontend-core #207; every pass
    # re-announced a tip without it and the app's bump opened a revert (web-app #543 to #552).
    prs = {"c" * 40: [{"number": 207, "state": "open", "merged_at": None, "merge_commit_sha": None}]}
    files = dict(FILES, **{"web-app/.frontend-core-ref": "core_repo=coderaxis/frontend-core\ncore_sha=" + "c" * 40 + "\n"})
    held = cr.plan(GRAPH, StubApi(files, TAGS, HEADS, FakeCore(CORE_DAG, prs)), set())
    expect(not held["frontends"], f"a tip that lacks the pinned open pull request is not re-announced: {held['frontends']}")
    h = (held["frontends_held"] or [{}])[0]
    expect(h.get("name") == "web-app" and "#207" in h.get("why", "") and h.get("pinned") == "c" * 40,
           f"...it is held, with the reason: {h}")
    md = cr.summary(held)
    expect("Frontends not re-announced" in md and "#207" in md and "1 held" in md,
           "...and the run summary lists it")
    broken = cr.plan(GRAPH, StubApi(FILES, TAGS, HEADS, FakeCore(CORE_DAG, fail_on="/compare/")), set())
    expect(not broken["frontends"] and "cannot tell" in (broken["frontends_held"] or [{}])[0].get("why", ""),
           "a comparison that cannot be read holds the frontend instead of re-announcing blind")

    # 2026-12-26, the first live run: the read scope (coderaxis-module-reader) can compare commits
    # but has no pull-request permission, so finding #207 got 403 and every off-main pin was held
    # as "cannot tell", including one whose pull request had merged. The pull request is read with
    # core_api, the release bot narrowed to reading frontend-core.
    read_scope = StubApi(files, TAGS, HEADS, FakeCore(CORE_DAG, prs, fail_on="/pulls"))
    blind = cr.plan(GRAPH, read_scope, set())
    expect(not blind["frontends"] and "cannot tell" in (blind["frontends_held"] or [{}])[0].get("why", ""),
           "with the read scope alone, an off-main pin is held as 'cannot tell'")
    seen = cr.plan(GRAPH, read_scope, set(), core_api=FakeCore(CORE_DAG, prs))
    expect("#207" in (seen["frontends_held"] or [{}])[0].get("why", "") and not seen["frontends"],
           "with core_api, the same pin is held because #207 is open")
    landed = {"c" * 40: [{"number": 207, "state": "closed", "merged_at": "2026-12-27T00:00:00Z",
                          "merge_commit_sha": "b" * 40}]}
    moved = cr.plan(GRAPH, read_scope, set(), core_api=FakeCore(CORE_DAG, landed))
    expect([f["name"] for f in moved["frontends"]] == ["web-app"] and not moved["frontends_held"],
           f"once #207 squash-merges, the tip that contains its merge is re-announced: {moved['frontends']}")

    import os
    saved = os.environ.pop("FRONTEND_CORE_TOKEN", None)
    try:
        expect(cr.core_api_from_env(GRAPH) is None, "no FRONTEND_CORE_TOKEN: no reader, the read scope holds")
        os.environ["FRONTEND_CORE_TOKEN"] = "t0ken"
        capi = cr.core_api_from_env(GRAPH)
        expect(capi is not None and capi.tokens == {"coderaxis": "t0ken"},
               "the token is keyed to the graph's frontend-core owner")
        expect(cr.core_api_from_env({"nodes": {}}) is None, "a graph with no frontend-core needs no reader")
    finally:
        os.environ.pop("FRONTEND_CORE_TOKEN", None)
        if saved is not None:
            os.environ["FRONTEND_CORE_TOKEN"] = saved

    only = cr.plan(GRAPH, StubApi(FILES, TAGS, HEADS), {"org-bff"})
    expect([b["name"] for b in only["bumps"]] == ["org-bff"] and not only["frontends"],
           "--only limits the run to the named consumers")

    print("\ncascade reconcile: go.mod parsing")
    reqs = cr.direct_requires("module github.com/coderaxis/self\n\nrequire (\n"
                              "\tgithub.com/coderaxis/self v1.0.0\n"
                              "\tgithub.com/CoderAxis/Mixed v0.2.0\n"
                              "\tgithub.com/other/lib v1.0.0\n)\n"
                              "require github.com/coderaxis/single v0.3.1\n")
    expect(reqs == {"github.com/coderaxis/mixed": "v0.2.0", "github.com/coderaxis/single": "v0.3.1"},
           "both require forms, case-insensitive owner, own module and non-platform modules excluded")

    refresh_tests(svc)
    workflow_tests()

    print(f"\n{'FAILED' if FAILS else 'passed'}: {FAILS} failure(s)")
    return 1 if FAILS else 0


class FailingTags(StubApi):
    def get(self, owner, path, raw=False):
        if "/git/matching-refs/tags/" in path and "/auth-core/" in path:
            raise RuntimeError("HTTP 502")
        return super().get(owner, path, raw)


def refresh_tests(svc: dict) -> None:
    print("\ncascade reconcile: a row is written at the newest release, never below the go.mod")
    expect(svc.get("sources") == {"github.com/coderaxis/contracts-go": "coderaxis/contracts-go",
                                  "github.com/coderaxis/org-core": "coderaxis/org-core"},
           f"a planned row says where each module's newest release is read again: {svc.get('sources')}")

    # 2026-12-25, inboxxhq-auth-service: planned at 07:38Z (auth-core's newest then: v0.36.1),
    # written at 08:23Z after the service had merged v0.37.0 and v0.38.0.
    pc, psg, ac = ("github.com/coderaxis/platform-contracts-go", "github.com/coderaxis/platform-shared-go",
                   "github.com/coderaxis/auth-core")
    row = {"repository": "InboxxHQ-CoderAxis/inboxxhq-auth-service", "name": "inboxxhq-auth-service",
           "lane": "batch", "module": pc, "version": "v0.266.0", "short": "platform-contracts-go",
           "companions": f"{psg}@v1.95.0 {ac}@v0.36.1", "note": "n", "requires": [pc, psg, ac],
           "sources": {pc: "CoderAxis/platform-contracts-go", psg: "CoderAxis/platform-shared-go",
                       ac: "CoderAxis/auth-core"}}
    gomod = (f"module github.com/InboxxHQ-CoderAxis/inboxxhq-auth-service\n\nrequire (\n"
             f"\t{ac} v0.38.0\n\t{pc} v0.265.0\n\t{psg} v1.92.0\n)\n")
    tags = {"platform-contracts-go": ["v0.265.0", "v0.266.0", "v0.267.0"],
            "platform-shared-go": ["v1.92.0", "v1.95.0"],
            "auth-core": ["v0.36.1", "v0.37.0", "v0.38.0", "v0.38.1"]}
    out, log = cr.refresh(row, gomod, StubApi({}, tags, {}))
    expect(out is not None and out["module"] == pc and out["version"] == "v0.267.0",
           f"the primary moves to the release made after the plan: {out and (out['module'], out['version'])}")
    expect(out is not None and out["companions"] == f"{psg}@v1.95.0 {ac}@v0.38.1",
           f"#376 replayed: auth-core goes to its newest, v0.38.1, not the planned v0.36.1: {out and out['companions']}")
    expect(any("v0.38.1" in ln and "v0.36.1" in ln for ln in log), f"...and the log says why: {log}")

    out, log = cr.refresh(row, gomod.replace("v0.38.0", "v0.38.1"), StubApi({}, tags, {}))
    expect(out is not None and out["companions"] == f"{psg}@v1.95.0"
           and any(ln.startswith("::notice::dropped auth-core") for ln in log),
           f"a module the consumer already has at its newest is dropped: {out and out['companions']} {log}")

    cur = gomod.replace("v0.265.0", "v0.267.0").replace("v0.38.0", "v0.38.1")
    out, _ = cr.refresh(row, cur, StubApi({}, tags, {}))
    expect(out is not None and (out["module"], out["version"], out["short"], out["companions"])
           == (psg, "v1.95.0", "platform-shared-go", ""),
           f"the primary dropped, the first module left is the primary: {out}")
    expect(out is not None and out["sources"] == {psg: "CoderAxis/platform-shared-go"}
           and out["moves"] == ["platform-shared-go v1.92.0 -> v1.95.0"], f"...and carries only itself: {out}")

    out, log = cr.refresh(row, cur.replace("v1.92.0", "v1.95.0"), StubApi({}, tags, {}))
    expect(out is None and any("nothing to open" in ln for ln in log), "every module current: nothing to open")

    out, log = cr.refresh(row, gomod, FailingTags({}, tags, {}))
    expect(out is not None and f"{ac}@" not in out["companions"]
           and any(ln.startswith("::warning::cannot read the newest release of " + ac) for ln in log),
           f"a tag read that fails keeps the planned version, and the go.mod still drops it: {out and out['companions']}")
    out, _ = cr.refresh(row, gomod, None)
    expect(out is not None and out["version"] == "v0.266.0" and f"{ac}@" not in out["companions"],
           "no API at all: planned versions, still never at or below the go.mod")

    out, log = cr.refresh(row, gomod.replace(f"\t{psg} v1.92.0\n", ""), StubApi({}, tags, {}))
    expect(out is not None and psg not in out["companions"]
           and any("no longer requires it directly" in ln for ln in log),
           f"a module the consumer no longer requires directly is not added back: {out and out['companions']}")

    vuln = {"repository": "x/y", "name": "y", "module": "golang.org/x/net", "version": "v0.38.0",
            "short": "net", "companions": "go@1.25.3"}
    out, log = cr.refresh(vuln, "module x\n\ngo 1.24\n", StubApi({}, tags, {}))
    expect(out == vuln and not log, "a vulnerability fix (no sources) is written exactly as planned")

    import json
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        gm = Path(d) / "go.mod"
        gm.write_text(gomod)
        r = subprocess.run([sys.executable, str(Path(cr.__file__)), "refresh", "--row", json.dumps(row),
                            "--gomod", str(gm)], capture_output=True, text=True)
        expect(r.returncode == 0 and r.stdout.splitlines() == [
            "skip=false", f"module={pc}", "version=v0.266.0", "short=platform-contracts-go",
            f"companions={psg}@v1.95.0"], f"the CLI prints the step outputs: {r.stdout!r} {r.stderr[-200:]!r}")
        gm.write_text(cur.replace("v1.92.0", "v1.95.0").replace("v0.267.0", "v0.266.0"))
        r = subprocess.run([sys.executable, str(Path(cr.__file__)), "refresh", "--row", json.dumps(row),
                            "--gomod", str(gm)], capture_output=True, text=True)
        expect(r.returncode == 0 and r.stdout == "skip=true\n", f"...and skip=true when nothing is left: {r.stdout!r}")


def workflow_tests() -> None:
    import yaml
    print("\ncascade reconcile workflow: the bump job writes the refreshed row")
    wf = yaml.safe_load((Path(cr.__file__).resolve().parent.parent / ".github/workflows/cascade-reconcile.yaml")
                        .read_text())
    steps = wf["jobs"]["bump"]["steps"]
    names = [st.get("name") for st in steps]
    fresh = next(st for st in steps if st.get("id") == "fresh")
    bump = next(st for st in steps if str(st.get("uses", "")).startswith("coderaxis/ci-workflows/bump-module-pin@"))
    expect(names.index("Check out the consumer") < names.index(fresh["name"]) < names.index(bump["name"]),
           "the row is refreshed after the consumer is checked out and before the bump")
    expect("cascade_reconcile.py refresh" in fresh["run"] and "--gomod consumer/go.mod" in fresh["run"]
           and fresh["env"].get("ROW") == "${{ toJSON(matrix) }}", "...from the matrix row and that go.mod")
    expect(all(bump["with"].get(k) == f"${{{{ steps.fresh.outputs.{k} }}}}" for k in ("module", "version", "short", "companions")),
           f"the bump writes the refreshed moves, not the planned ones: {bump['with']}")
    expect(bump.get("if") == "steps.fresh.outputs.skip != 'true'", "a row with nothing left opens nothing")
    expect(wf["jobs"]["bump"]["permissions"] == {"contents": "read", "id-token": "write"},
           "the bump job's permissions are unchanged")

    print("\ncascade reconcile workflow: the planner reads frontend-core's pull requests")
    psteps = wf["jobs"]["plan"]["steps"]
    pnames = [st.get("name") for st in psteps]
    reader = next(st for st in psteps if st.get("id") == "corereader")
    run = next(st for st in psteps if st.get("id") == "plan")
    expect(reader.get("uses") == "coderaxis/ci-workflows/ci-app-token@v1"
           and reader["with"].get("scope") == "publish"
           and reader["with"].get("owner") == "coderaxis" and reader["with"].get("repositories") == "frontend-core",
           f"the release bot, for frontend-core alone (the read App has no pull-request permission): {reader['with']}")
    expect(reader["with"].get("permissions") == "contents:read pull_requests:read",
           "narrowed to reading: the token can write nothing")
    expect(reader.get("continue-on-error") is True,
           "a failed mint never stops the plan; the planner holds off-main pins instead")
    expect(run["env"].get("FRONTEND_CORE_TOKEN") == "${{ steps.corereader.outputs.token }}"
           and pnames.index(reader["name"]) < pnames.index(run["name"]),
           "minted before the plan and handed to it")


if __name__ == "__main__":
    sys.exit(main())
