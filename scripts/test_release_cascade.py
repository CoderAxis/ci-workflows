#!/usr/bin/env python3
"""Assert the release cascade derives the dependency DAG correctly in both directions.

WHY THIS EXISTS
---------------
The cascade replaced a fan-out matrix that was hand-copied into 65 core repositories and gated
by a per-repo variable. That arrangement failed silently in both directions at once: five
families had a core and its own adapter disagreeing on whether to notify anyone, and the pin
policy script named its modules literally, so a service pinning an unlisted core was never
checked while the gate still reported green.

Both failures were invisible because nothing asserted the shape of the graph. These tests do.
A derived fan-out that quietly returns an empty list is indistinguishable from a healthy one
in a green pipeline, so "notifies nobody" and "checks nothing" are the specific cases pinned
down here.

Run: python3 scripts/test_release_cascade.py
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).parent))
sys.path.insert(0, str(pathlib.Path(__file__).parent.parent / "bump-module-pin"))

from resolve_service_identity import Unresolved, resolve  # noqa: E402

HERE = pathlib.Path(__file__).parent
CATALOG = HERE / "testdata" / "release-cascade-catalog"
PINS = HERE / "testdata" / "module-pins"


def checker_module():
    """Import check_module_pins as a module, the way ci.yaml's inline unit test does."""
    spec = importlib.util.spec_from_file_location("pins", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
CHECKER = HERE / "check_module_pins.py"

CORE_ID, SCHEMA_ID, DEPLOYABLE_ID, SHARED_ID = 900000001, 900000002, 900000003, 900000004
ADAPTER_CORE_ID, ADAPTER_SCHEMA_ID = 900000005, 900000006
# 900000007 is the adapter family's deployable (fixture-adapter-service.yaml).
TEMPLATE_ID = 900000008
CORE_MOD = "github.com/coderaxis/fixture-core"
SCHEMA_MOD = "github.com/coderaxis/fixture-core-postgres"
SHARED_MOD = "github.com/coderaxis/fixture-shared"

failures: list[str] = []


def check(name: str, actual, expected) -> None:
    if actual == expected:
        print(f"  ok    {name}")
    else:
        print(f"  FAIL  {name}\n          expected: {expected!r}\n          actual:   {actual!r}")
        failures.append(name)


def facts(repo: str, repo_id: int) -> dict:
    return resolve(CATALOG, repo, repo_id)


def test_fan_out_downward() -> None:
    """Releasing a module must reach everything the artifact graph says depends on it."""
    print("\nfan-out (downward: who must be bumped)")

    core = facts("coderaxis/fixture-core", CORE_ID)
    check("core repo_kind", core["repo_kind"], "core")
    check("core module path", core["module_path"], CORE_MOD)
    # Both, because the deployable pins the core directly as well as through the adapter - the
    # "diamond". Reaching only the adapter would leave the service on an old core indefinitely.
    # Each consumer carries what IT pins, because the pin policy gate runs against the consumer.
    # Sending the releasing repo's module set instead would enforce the wrong policy on every
    # target, and would pass, because a set that names nothing has nothing to fail on.
    adapter_consumer = {
        "repository": "coderaxis/fixture-core-postgres", "kind": "schema",
        "name": "fixture-core-postgres", "level": 2,
        "requires": [CORE_MOD, SHARED_MOD],
    }
    deployable_consumer = {
        "repository": "InboxxHQ-CoderAxis/inboxxhq-fixture-service", "kind": "deployable",
        "name": "inboxxhq-fixture-service", "level": 3,
        "requires": [CORE_MOD, SCHEMA_MOD, SHARED_MOD],
    }
    check("core reaches adapter AND deployable",
          json.loads(core["consumers"]), [adapter_consumer, deployable_consumer])

    schema = facts("coderaxis/fixture-core-postgres", SCHEMA_ID)
    check("schema repo_kind", schema["repo_kind"], "schema")
    check("adapter reaches the deployable only",
          json.loads(schema["consumers"]), [deployable_consumer])

    # A deployable is an image pinned by digest, not a module anything can `go get`. If it ever
    # produced a module path, module-release.yaml would tag a repo no consumer can resolve.
    dep = facts("InboxxHQ-CoderAxis/inboxxhq-fixture-service", DEPLOYABLE_ID)
    check("deployable repo_kind", dep["repo_kind"], "deployable")
    check("deployable is not releasable as a module", dep["module_path"], "")
    check("deployable reaches nobody", json.loads(dep["consumers"]), [])


def test_shared_library_fan_out() -> None:
    """A library shared across families must cascade like any other artifact.

    This is the case the previous resolver could not express at all. It walked one service entry,
    so a module consumed by many families resolved to nothing and had to be propagated by a
    workflow hand-copied into each consumer - which is how platform-shared-go came to reach 67 of
    its 85 consumers and platform-contracts-go none of its 49.
    """
    print("\nfan-out (a shared library is not a special case)")

    shared = facts("coderaxis/fixture-shared", SHARED_ID)
    check("shared library resolves its own identity", shared["repo_kind"], "shared-library")
    check("shared library module path", shared["module_path"], SHARED_MOD)
    consumers = json.loads(shared["consumers"])
    check("reaches every consumer across families",
          [c["name"] for c in consumers],
          ["fixture-core", "fixture-core-postgres", "inboxxhq-fixture-service"])
    # Ordered, so a consumer is never asked to move to a version that does not exist yet.
    check("consumers are ordered by release level",
          [c["level"] for c in consumers], sorted(c["level"] for c in consumers))


def test_template_is_checked_and_never_delivered() -> None:
    """A template resolves to its own kind: checked in a deployable's shape, delivering nothing.

    client-skeleton-service is cut into every new deployable, so it must run central CI, but as
    a shared library its structure and lanes would be judged against the wrong shape, and as a
    service it would build, pin and deploy an image of a placeholder. `deployable` is
    the flag the Dockerfile, image and deploy jobs key on, and an empty module path is what
    module-release refuses, so those two values are the fences pinned here.
    """
    print("\ntemplate (checked in its template's shape, never delivered)")

    tpl = facts("coderaxis/fixture-template-service", TEMPLATE_ID)
    check("template resolves to its own kind", tpl["repo_kind"], "template")
    check("template is not deployable (no Dockerfile gate, image, pin or deploy)",
          tpl["deployable"], "false")
    # resolve_capabilities raises only for a deployable that has no matrix row; a template has
    # neither, so it resolves to an empty set rather than failing or borrowing a service's.
    check("template has no Dockerfile capabilities", tpl["capabilities"], "")
    check("template is not releasable as a module", tpl["module_path"], "")
    check("template reaches nobody", json.loads(tpl["consumers"]), [])
    check("template pins no family module", json.loads(tpl["required_modules"]), [])
    check("template has no upstream", tpl["upstream_module"], "")
    check("template has no tier, so the default coverage gate applies",
          tpl["coverage_threshold"], "50")
    check("template builds with the toolchain its entry declares", tpl["language"], "go")
    # The type that used to be every artifact's kind is untouched by the new branch.
    check("a shared library is still a shared library",
          facts("coderaxis/fixture-shared", SHARED_ID)["repo_kind"], "shared-library")

    # Only a deployable is templated. Anything else would be checked in a shape nobody chose, so
    # the template's own pipeline stops - and only its own: the catalog is read by every repo's
    # CI, and one bad entry must not stop the fleet.
    import yaml  # the release-cascade job installs PyYAML, as for bump_steps()

    for bad in ("core", "shared-library", None):
        root = pathlib.Path(tempfile.mkdtemp()) / "catalog-root"
        shutil.copytree(CATALOG, root)
        entry_path = root / "catalog" / "artifacts" / "fixture-template-service.yaml"
        entry = yaml.safe_load(entry_path.read_text(encoding="utf-8"))
        if bad is None:
            entry.pop("template_of")
        else:
            entry["template_of"] = bad
        entry_path.write_text(yaml.safe_dump(entry), encoding="utf-8")

        try:
            resolve(root, "coderaxis/fixture-template-service", TEMPLATE_ID)
            raised = ""
        except Unresolved as exc:
            raised = str(exc.code)
        check(f"template_of={bad!r} is refused by name",
              ("::error::" in raised, "template_of" in raised), (True, True))
        check(f"...and template_of={bad!r} stops no other repository",
              resolve(root, "coderaxis/fixture-shared", SHARED_ID)["repo_kind"], "shared-library")


def test_cycle_is_withheld() -> None:
    """Artifacts that require each other have no release order, so neither is bumped.

    Two real cycles exist on the platform today - compliance-core and notification-core each
    require their own postgres adapter, inverting the core <- adapter layering. Picking one to
    go first writes a version the other cannot satisfy, so the cascade must decline and say so
    rather than choose.
    """
    print("\ncycles (withheld, not guessed at)")

    shared = facts("coderaxis/fixture-shared", SHARED_ID)
    names = [c["name"] for c in json.loads(shared["consumers"])]
    check("a consumer inside a cycle is not bumped", "fixture-cycle-a" in names, False)
    check("and it is named rather than silently dropped",
          shared["unorderable_consumers"], "fixture-cycle-a")


def test_pins_upward() -> None:
    """Pin requirements must follow the same DAG read upward."""
    print("\npin requirements (upward: what must be pinned directly)")

    # The core sits at the bottom, so an empty list is the correct answer - not a lookup that
    # failed. The distinction matters: both produce a passing gate.
    check("core pins no platform module",
          json.loads(facts("coderaxis/fixture-core", CORE_ID)["required_modules"]), [])
    check("adapter pins the core",
          json.loads(facts("coderaxis/fixture-core-postgres", SCHEMA_ID)["required_modules"]),
          [CORE_MOD])
    check("deployable pins both sides of the diamond",
          json.loads(facts("InboxxHQ-CoderAxis/inboxxhq-fixture-service",
                           DEPLOYABLE_ID)["required_modules"]),
          [CORE_MOD, SCHEMA_MOD])

    # The release gate needs to know what it must not be published ahead of.
    check("adapter declares its upstream",
          facts("coderaxis/fixture-core-postgres", SCHEMA_ID)["upstream_module"], CORE_MOD)
    check("core has no upstream",
          facts("coderaxis/fixture-core", CORE_ID)["upstream_module"], "")

    # A family whose core was never adopted. The catalog names one, so the family shape says
    # there is an upstream, and the shape was what this used to answer from - which made the
    # release gate demand a pin that does not exist and reject every version the module could
    # ever publish. Three real families are shaped this way, and the first of them to attempt
    # a release found a payment fix held up by a module nothing imports.
    #
    # The graph is asked instead, because "pins directly" is a fact about the go.mod rather
    # than about how the catalog groups repositories.
    check("a schema module that does not pin its core declares no upstream",
          facts("coderaxis/fixture-adapter-core-postgres", ADAPTER_SCHEMA_ID)["upstream_module"],
          "")
    # ...and it is still recognised as a schema module, so this is the gate declining to apply
    # rather than the repository failing to resolve.
    check("...and is still resolved as a schema module",
          facts("coderaxis/fixture-adapter-core-postgres", ADAPTER_SCHEMA_ID)["repo_kind"],
          "schema")


def run_checker(fixture: str, mode: str) -> int:
    return subprocess.run(
        [sys.executable, str(CHECKER),
         "--go-mod", str(PINS / fixture / "go.mod"),
         "--modules", json.dumps([CORE_MOD, SCHEMA_MOD]),
         "--mode", mode],
        capture_output=True, text=True,
    ).returncode


def test_pin_policy() -> None:
    """A gate that only ever passes proves nothing, so assert each rule actually blocks."""
    print("\npin policy (mutation tests)")
    check("compliant pins pass on a release branch", run_checker("compliant", "prod"), 0)
    check("pseudo-version blocks on a release branch", run_checker("pseudo-version", "prod"), 1)
    check("replace directive blocks", run_checker("replace-directive", "prod"), 1)
    check("indirect-only pin blocks", run_checker("indirect-only", "prod"), 1)
    # Advisory off a release branch, matching the posture of the script this replaced: in-flight
    # work on a feature branch is allowed to point at an untagged commit.
    check("pseudo-version is advisory off a release branch",
          run_checker("pseudo-version", "dev"), 0)

    # The governed sweep is the only thing covering platform-shared-go, which appears in no
    # catalog entry. If it regresses, 86 repositories quietly stop being checked while the
    # required-module assertions above all keep passing - so this case must be pinned separately.
    print("\ngoverned sweep (modules no catalog entry names)")
    check("unlisted platform module with a pseudo-version blocks",
          run_checker("governed-pseudo", "prod"), 1)
    check("...but is advisory off a release branch",
          run_checker("governed-pseudo", "dev"), 0)
    check("disabling the sweep lets it through, proving the sweep is what caught it",
          subprocess.run(
              [sys.executable, str(CHECKER),
               "--go-mod", str(PINS / "governed-pseudo" / "go.mod"),
               "--modules", json.dumps([CORE_MOD, SCHEMA_MOD]),
               "--mode", "prod", "--governed-prefix", ""],
              capture_output=True, text=True).returncode, 0)

    test_scoped_floors()


def test_scoped_floors() -> None:
    """A floor scoped with applies_to binds its role and nothing else.

    The sweep looks at every pin under the platform prefix, which is what stops a consumer being
    missed. That breadth is about which pins are READ; it is not a claim that every repository has
    the same requirements. When the two were the same thing, the platform-shared-go floor - raised
    for GW-0003, whose definition reads applies_when: gateway - was enforced on 78 of the fleet's
    88 Go modules while all six gateways already met it, and every consumer bump PR a contracts
    release opened failed on it.

    Both directions are asserted. A scope that let everything through would be no floor at all,
    and would pass a test that only checked the first case.
    """
    print("\nscoped floors (applies_to)")
    check("a service below a gateway-scoped floor passes",
          run_checker("below-gateway-floor-service", "prod"), 0)
    check("...and the same pin in a gateway blocks",
          run_checker("below-gateway-floor-gateway", "prod"), 1)
    check("a gateway named only by its service contract blocks too",
          run_checker("below-gateway-floor-by-contract", "prod"), 1)
    # --role overrides detection, so the service fixture must block when told it is a gateway.
    # Without this, a detect_role that returned "service" unconditionally would pass every case
    # above and the scope would be enforcing nothing.
    check("the floor itself still bites when the role says gateway",
          subprocess.run(
              [sys.executable, str(CHECKER),
               "--go-mod", str(PINS / "below-gateway-floor-service" / "go.mod"),
               "--modules", json.dumps([CORE_MOD, SCHEMA_MOD]),
               "--mode", "prod", "--role", "gateway"],
              capture_output=True, text=True).returncode, 1)

    test_check_accepts_a_plain_floor_mapping()


def test_check_accepts_a_plain_floor_mapping() -> None:
    """check() is imported and called directly, not only through the CLI.

    ci.yaml's floor-comparison unit test builds {module: "vX.Y.Z"} itself rather than going
    through load_floors, which is the shape this function took before floors could be scoped.
    Adding the scope broke that caller and nothing here noticed, because every case above shells
    out to the CLI - so the library contract needs a case of its own.
    """
    print("\nfloors passed in as plain strings (the library calling convention)")
    module = "github.com/coderaxis/platform-shared-go"
    go_mod = pathlib.Path(tempfile.mkdtemp()) / "go.mod"
    go_mod.write_text(f"module x\n\ngo 1.24\n\nrequire {module} v1.21.0\n", encoding="utf-8")

    errors, _, _ = checker_module().check(
        go_mod, [], "prod", "github.com/coderaxis/", {module: "v1.22.0"})
    check("a bare version string is read as a fleet-wide floor and still blocks",
          bool(errors), True)


BUMP_ACTION = HERE.parent / "bump-module-pin" / "action.yaml"
REGEN_STEP = "Regenerate OpenAPI contract from the bumped module"


def bump_steps() -> list:
    import yaml  # the release-cascade job installs PyYAML; the pin checker needs it too

    return yaml.safe_load(BUMP_ACTION.read_text(encoding="utf-8"))["runs"]["steps"]


def run_regen_step(tree: pathlib.Path) -> subprocess.CompletedProcess:
    """Run the action's own regenerate script, exactly as written, inside a fixture consumer."""
    step = next(s for s in bump_steps() if s.get("name") == REGEN_STEP)
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(tree),
           "MODULE": "github.com/coderaxis/platform-shared-go", "VERSION": "v1.60.0",
           "GOWORK": "/somewhere/go.work"}
    return subprocess.run(["bash", "-c", step["run"]], cwd=tree, env=env,
                          capture_output=True, text=True)


def consumer(spec: bool, makefile: str | None) -> pathlib.Path:
    tree = pathlib.Path(tempfile.mkdtemp())
    if spec:
        (tree / "docs").mkdir()
        (tree / "docs" / "openapi.json").write_text('{"stale": true}\n', encoding="utf-8")
    if makefile is not None:
        (tree / "Makefile").write_text(makefile, encoding="utf-8")
    return tree


# Recipes are tab-indented. The target records the GOWORK it ran under, so the test can prove
# the regeneration resolved go.mod rather than a workspace.
GENERATING_MAKEFILE = (
    ".PHONY: openapi-contract openapi-contract-check\n"
    "openapi-contract: ## Regenerate docs/openapi.json\n"
    "\t@printf '%s' \"$$GOWORK\" > gowork.seen\n"
    "\t@printf '{\"regenerated\": true}\\n' > docs/openapi.json\n"
    "\n"
    "openapi-contract-check:\n"
    "\t@echo check\n"
)
CHECK_ONLY_MAKEFILE = (
    "openapi-contract-check:\n"
    "\t@printf '{\"wrong target\": true}\\n' > docs/openapi.json\n"
)
FAILING_MAKEFILE = "openapi-contract:\n\t@exit 3\n"


def test_bump_regenerates_openapi_contract() -> None:
    """The bump PR regenerates a spec-publishing consumer's docs/openapi.json.

    The step used to `go run ${MODULE}/adapters/inbound/http/openapi/cmd/openapi-contract`, a path
    platform-shared-go never had, so every shared-go fan-out opened pin-only PRs over stale specs
    while the step printed a notice and reported success. A step that silently does nothing is
    the failure this suite exists to catch, so each branch is exercised by running the action's
    own script rather than a copy of it.
    """
    print("\nbump-module-pin: OpenAPI regeneration runs the consumer's make target")
    names = [s.get("name") for s in bump_steps()]
    step = next(s for s in bump_steps() if s.get("name") == REGEN_STEP)
    check("regeneration still tolerates a broken generator (continue-on-error)",
          step.get("continue-on-error"), True)
    check("regeneration runs after the pin moves and before the tests judge the tree",
          names.index("Bump the pin") < names.index(REGEN_STEP) < names.index("Test against the new pin"),
          True)
    check("the non-existent in-module generator path is gone",
          "adapters/inbound/http/openapi/cmd/openapi-contract" in step["run"], False)

    tree = consumer(spec=True, makefile=GENERATING_MAKEFILE)
    proc = run_regen_step(tree)
    check("spec + openapi-contract target: step succeeds", proc.returncode, 0)
    check("spec + openapi-contract target: docs/openapi.json is regenerated",
          (tree / "docs" / "openapi.json").read_text(encoding="utf-8"), '{"regenerated": true}\n')
    seen = tree / "gowork.seen"
    check("spec + openapi-contract target: make runs with GOWORK=off",
          seen.read_text(encoding="utf-8") if seen.exists() else None, "off")
    check("spec + openapi-contract target: the log names module and version",
          "contract regenerated against github.com/coderaxis/platform-shared-go v1.60.0" in proc.stdout,
          True)

    tree = consumer(spec=True, makefile=CHECK_ONLY_MAKEFILE)
    proc = run_regen_step(tree)
    check("only openapi-contract-check: the prefix does not match, nothing runs",
          ((tree / "docs" / "openapi.json").read_text(encoding="utf-8"), proc.returncode),
          ('{"stale": true}\n', 0))
    check("only openapi-contract-check: a notice says the gate still applies",
          "::notice::" in proc.stdout, True)

    tree = consumer(spec=True, makefile=None)
    proc = run_regen_step(tree)
    check("spec without a Makefile: skipped with a notice",
          (proc.returncode, "::notice::" in proc.stdout), (0, True))

    tree = consumer(spec=False, makefile=GENERATING_MAKEFILE.replace("docs/openapi.json", "spec.out"))
    proc = run_regen_step(tree)
    check("target without docs/openapi.json (a library): make is not run",
          (proc.returncode, (tree / "gowork.seen").exists(), (tree / "spec.out").exists()),
          (0, False, False))

    tree = consumer(spec=True, makefile=FAILING_MAKEFILE)
    proc = run_regen_step(tree)
    check("a failing generator fails the step (continue-on-error keeps the bump going)",
          proc.returncode != 0, True)


# A stand-in for `go` that behaves like a consumer whose tests boot a router: it applies the rule
# platform-shared-go's envutil.IsDeployed() applies (KUBERNETES_SERVICE_HOST non-empty, or an
# ENVIRONMENT other than local/test) and fails the way ginmiddleware.ServiceAuthMiddleware does
# when there is no SERVICE_TOKEN_SECRET. `go list` prints one package so the unit step has work.
FAKE_GO = r"""#!/usr/bin/env bash
if [[ "$1" == "list" ]]; then echo "example.com/consumer/internal/app"; exit 0; fi
echo "$*" >> "${GO_CALLS}"
env_=$(printf '%s' "${ENVIRONMENT:-}" | tr '[:upper:]' '[:lower:]')
if [[ -n "${KUBERNETES_SERVICE_HOST:-}" ]] || [[ -n "${env_}" && "${env_}" != "local" && "${env_}" != "test" ]]; then
  if [[ -z "${SERVICE_TOKEN_SECRET:-}" ]]; then
    echo "ginmiddleware: consumer-service is deployed and has no SERVICE_TOKEN_SECRET; refusing to serve unauthenticated"
    exit 1
  fi
fi
exit 0
"""

# What an ARC runner pod's environment looks like to a step: the kubelet injects these into every
# container, including the runner's.
RUNNER_POD_ENV = {"KUBERNETES_SERVICE_HOST": "172.20.0.1", "KUBERNETES_SERVICE_PORT": "443",
                  "KUBERNETES_PORT": "tcp://172.20.0.1:443"}


def run_bump_step(name: str, tree: pathlib.Path, runner_env: dict, apply_step_env: bool = True):
    """Run a bump-module-pin step's script as the runner would: pod env, then the step's env on top.

    A step `env:` value replaces the inherited variable, and "" sets it to empty rather than
    leaving the pod's value, which is what makes the blanking work. Expression values cannot be
    evaluated here and are replaced by a placeholder; the variables this test cares about are
    literals.
    """
    step = next(s for s in bump_steps() if s.get("name") == name)
    bindir = tree / ".fakebin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "go"
    fake.write_text(FAKE_GO, encoding="utf-8")
    fake.chmod(0o755)
    env = {"PATH": f"{bindir}:/usr/bin:/bin:/usr/local/bin", "HOME": str(tree),
           "GO_CALLS": str(tree / "go.calls")}
    env.update(runner_env)
    if apply_step_env:
        for key, value in (step.get("env") or {}).items():
            env[key] = "placeholder" if "${{" in str(value) else str(value)
    return step, subprocess.run(["bash", "-c", step["run"]], cwd=tree, env=env,
                                capture_output=True, text=True)


def contract_consumer() -> pathlib.Path:
    tree = pathlib.Path(tempfile.mkdtemp())
    (tree / "tests" / "contracts").mkdir(parents=True)
    return tree


def test_bump_test_steps_are_not_a_deployment() -> None:
    """Every step that runs the consumer's Go tests blanks the pod's deployment signal.

    Only "Test against the new pin" carried KUBERNETES_SERVICE_HOST: "", so on the ARC pool every
    consumer with a contract router passed its unit tests and then failed the contract gate with
    "is deployed and has no SERVICE_TOKEN_SECRET" (platform-shared-go v1.60.0, run 35189576191).
    The assertion is over every `go test` step, so a gate added later inherits the requirement.
    """
    print("\nbump-module-pin: a runner pod is not a deployment for the tests it runs")

    test_steps = [s for s in bump_steps() if "go test" in (s.get("run") or "")]
    check("the unit and contract steps are the ones that run go test",
          sorted(s["name"] for s in test_steps), ["Contract gate", "Test against the new pin"])
    for step in test_steps:
        env = step.get("env") or {}
        check(f"{step['name']}: KUBERNETES_SERVICE_HOST is blanked in the step env",
              ("KUBERNETES_SERVICE_HOST" in env, env.get("KUBERNETES_SERVICE_HOST")), (True, ""))
        check(f"{step['name']}: ENVIRONMENT is not set to a deployed value by the step",
              str(env.get("ENVIRONMENT", "")).lower() in ("", "local", "test"), True)

    # The control: on pod env with the step env withheld, the fake consumer must fail, or the
    # passes below prove nothing about the blanking.
    tree = contract_consumer()
    _, proc = run_bump_step("Contract gate", tree, RUNNER_POD_ENV, apply_step_env=False)
    check("control: without the step env, a router test on a runner pod fails as deployed",
          (proc.returncode != 0, "is deployed and has no SERVICE_TOKEN_SECRET" in proc.stdout),
          (True, True))

    for name in ("Test against the new pin", "Contract gate"):
        tree = contract_consumer()
        _, proc = run_bump_step(name, tree, RUNNER_POD_ENV)
        calls = (tree / "go.calls").read_text(encoding="utf-8") if (tree / "go.calls").exists() else ""
        check(f"{name}: on a runner pod the consumer's tests run and pass",
              (proc.returncode, "test " in calls), (0, True))

    tree = contract_consumer()
    _, proc = run_bump_step("Contract gate", tree, RUNNER_POD_ENV)
    check("Contract gate: it runs the contract suite, not something else",
          "test ./tests/contracts/... -count=1" in (tree / "go.calls").read_text(encoding="utf-8"),
          True)

    # Hosted runners have no KUBERNETES_SERVICE_HOST at all; the step must behave the same.
    tree = contract_consumer()
    _, proc = run_bump_step("Contract gate", tree, {})
    check("Contract gate: off-cluster (hosted runner) it passes too", proc.returncode, 0)



# ── coalescing (controls/release-cascade.yaml) ───────────────────────────────────────────────
# A release of a module that is not on the immediate list opens no PR itself; the cascade
# reconcile opens ONE PR per consumer per window carrying every pin pending in it. These run the
# real planner (cascade_reconcile.plan) against a stubbed GitHub API and the real policy file.

POLICY_FILE = HERE.parent / "controls" / "release-cascade.yaml"
RELEASE_WF = HERE.parent / ".github" / "workflows" / "module-release.yaml"
RECONCILE_WF = HERE.parent / ".github" / "workflows" / "cascade-reconcile.yaml"
T0 = "2026-11-30T00:00:00+00:00"


def at(hours: float) -> "datetime":
    from datetime import datetime, timedelta
    return datetime.fromisoformat(T0) + timedelta(hours=hours)


def iso(hours: float) -> str:
    return at(hours).isoformat().replace("+00:00", "Z")


class CascadeApi:
    """Tags, GitHub Releases (tag -> hours after T0), go.mod per repo, and bump branches."""

    def __init__(self, releases: dict[str, dict[str, float]], gomods: dict[str, str],
                 branches: dict[str, dict[str, tuple[str, float]]] | None = None):
        self.releases, self.gomods, self.branches = releases, gomods, branches or {}

    def get(self, owner, path, raw=False):
        repo = path.split("/")[3]
        if "/git/matching-refs/tags/" in path:
            return [{"ref": f"refs/tags/{t}"} for t in self.releases.get(repo, {})]
        if "/releases?" in path:
            return [{"tag_name": t, "published_at": iso(h)} for t, h in self.releases.get(repo, {}).items()]
        if "/git/matching-refs/heads/chore/bump-" in path:
            return [{"ref": f"refs/heads/{b}", "object": {"sha": f"sha-{b}"}}
                    for b in self.branches.get(repo, {})]
        if "/commits/sha-" in path:
            branch = path.split("/commits/sha-", 1)[1]
            return {"commit": {"committer": {"date": iso(self.branches[repo][branch][1])}}}
        if path.endswith("/contents/go.mod"):
            return self.gomods.get(repo)
        if "/contents/go.mod?ref=sha-" in path:
            import urllib.parse
            branch = urllib.parse.unquote(path.split("?ref=sha-", 1)[1])
            return self.branches[repo][branch][0]
        return None


def cascade_graph() -> dict:
    def node(name, typ, module=None):
        n = {"name": name, "type": typ, "service": "svc",
             "repository": {"organization": "coderaxis" if module else "InboxxHQ-CoderAxis", "name": name}}
        if module:
            n["module_path"] = module
        return n
    return {
        "nodes": {
            "platform-contracts-go": node("platform-contracts-go", "shared-library",
                                          "github.com/coderaxis/platform-contracts-go"),
            "org-core": node("org-core", "core", "github.com/coderaxis/org-core"),
            "ai-core": node("ai-core", "core", "github.com/coderaxis/ai-core"),
            "svc": node("svc", "deployable"),
        },
        "consumers": {"platform-contracts-go": ["org-core", "svc"], "org-core": ["svc"], "ai-core": ["svc"]},
        "release_order": [["platform-contracts-go"], ["org-core", "ai-core"], ["svc"]],
        "unorderable": [],
    }


SVC_GOMOD = ("module github.com/InboxxHQ-CoderAxis/svc\n\nrequire (\n"
             "\tgithub.com/coderaxis/platform-contracts-go v0.10.0\n"
             "\tgithub.com/coderaxis/org-core v0.5.0\n"
             "\tgithub.com/coderaxis/ai-core v0.70.0\n)\n")


def coalesce_plan(releases: dict, hours: float, branches: dict | None = None, **kw) -> dict:
    import cascade_reconcile as cr
    import release_cascade_policy as rcp
    api = CascadeApi(releases, {"svc": SVC_GOMOD}, branches)
    return cr.plan(cascade_graph(), api, {"svc"}, policy=rcp.load(POLICY_FILE), now=at(hours), **kw)


def svc_rows(result: dict) -> dict[str, dict]:
    return {b["lane"]: b for b in result["bumps"] if b["name"] == "svc"}


def test_coalescing_policy_file() -> None:
    print("\ncoalescing: the policy file is the one config value both readers use")
    import release_cascade_policy as rcp
    pol = rcp.load(POLICY_FILE)
    check("the window is 4 h", pol.window_hours, 4.0)
    check("ai-core is immediate (agent fixes gated on dev ride on it)",
          pol.is_immediate("github.com/coderaxis/ai-core"), True)
    check("...compared case-insensitively", pol.is_immediate("github.com/CoderAxis/ai-core"), True)
    check("platform-contracts-go is coalesced", pol.is_immediate("github.com/coderaxis/platform-contracts-go"), False)
    check("ai-core-postgres is not ai-core", pol.is_immediate("github.com/coderaxis/ai-core-postgres"), False)

    bad = pathlib.Path(tempfile.mkdtemp()) / "p.yaml"
    for text, why in (("coalesce_window_hours: 0\nimmediate_modules: []\n", "a zero window"),
                      ("coalesce_window_hours: 4\n", "a missing immediate list"),
                      ("coalesce_window_hours: 4\nimmediate_modules: [ai-core]\n", "a short module name")):
        bad.write_text(text, encoding="utf-8")
        try:
            rcp.load(bad)
            check(f"load() refuses {why}", "accepted", "refused")
        except ValueError:
            check(f"load() refuses {why}", "refused", "refused")

    def cli(policy: pathlib.Path, module: str) -> str:
        return subprocess.run([sys.executable, str(HERE / "release_cascade_policy.py"),
                               "--policy", str(policy), "--module", module],
                              capture_output=True, text=True).stdout
    check("the CLI answers coalesced for a library",
          "cascade=coalesced" in cli(POLICY_FILE, "github.com/coderaxis/platform-contracts-go"), True)
    check("the CLI answers immediate for ai-core",
          "cascade=immediate" in cli(POLICY_FILE, "github.com/coderaxis/ai-core"), True)
    out = cli(bad.parent / "missing.yaml", "github.com/coderaxis/platform-contracts-go")
    check("an unreadable policy fans out at once, as before coalescing, and warns",
          ("cascade=immediate" in out, "::warning::" in out), (True, True))


def test_coalescing_window() -> None:
    print("\ncoalescing: one PR per consumer per window, carrying every pending pin")
    contracts = {"v0.10.0": -100, "v0.11.0": 0.0}
    org = {"v0.5.0": -100, "v0.6.0": 1.0}
    ai = {"v0.70.0": -100}
    rel = {"platform-contracts-go": contracts, "org-core": org, "ai-core": ai}

    r = coalesce_plan(rel, 3.0)
    check("two non-immediate releases inside 4 h: no PR yet", svc_rows(r), {})
    held = {h["name"]: h for h in r["held"]}.get("svc", {})
    check("...the consumer is reported as held, with both pins pending",
          sorted(m.split()[0] for m in held.get("moves", [])), ["org-core", "platform-contracts-go"])
    check("...and when it opens: 4 h after the OLDEST pending release",
          held.get("due"), at(4.0).isoformat())

    r = coalesce_plan(rel, 4.0)
    batch = svc_rows(r).get("batch", {})
    check("at 4 h the batch opens as ONE row", len(r["bumps"]), 1)
    check("...carrying both pins, most upstream first",
          batch.get("moves"), ["platform-contracts-go v0.10.0 -> v0.11.0", "org-core v0.5.0 -> v0.6.0"])
    check("...the primary names the branch, the other is a companion",
          (batch.get("module"), batch.get("version"), batch.get("companions")),
          ("github.com/coderaxis/platform-contracts-go", "v0.11.0", "github.com/coderaxis/org-core@v0.6.0"))
    check("...and its note says it is coalesced and since when",
          "Coalesced bump" in batch.get("note", "") and "platform-contracts-go` v0.11.0" in batch.get("note", ""),
          True)

    r = coalesce_plan(rel, 30.0)
    check("a pending batch older than 4 h opens", "batch" in svc_rows(r), True)

    # Superseded inside the window: v0.12.0 lands an hour after v0.11.0. The batch carries the
    # newest only, once, and the window still runs from v0.11.0, the first pending release.
    rel2 = {**rel, "platform-contracts-go": {**contracts, "v0.12.0": 1.5}}
    check("a newer release inside the window does not restart it",
          {h["name"]: h["due"] for h in coalesce_plan(rel2, 3.9)["held"]}.get("svc"), at(4.0).isoformat())
    batch = svc_rows(coalesce_plan(rel2, 4.0)).get("batch", {})
    check("a superseded version inside a batch is replaced, not duplicated",
          [m for m in batch.get("moves", []) if m.startswith("platform-contracts-go")],
          ["platform-contracts-go v0.10.0 -> v0.12.0"])

    check("flush opens a batch before its window", "batch" in svc_rows(coalesce_plan(rel, 0.5, flush=True)), True)


def test_coalescing_immediate() -> None:
    print("\ncoalescing: an immediate module opens at once, in a PR of its own")
    rel = {"platform-contracts-go": {"v0.10.0": -100, "v0.11.0": 0.0},
           "org-core": {"v0.5.0": -100},
           "ai-core": {"v0.70.0": -100, "v0.71.0": 0.5}}
    r = coalesce_plan(rel, 0.6)
    rows = svc_rows(r)
    check("ai-core released 6 minutes ago: its row is planned now", "immediate" in rows, True)
    check("...moving ai-core alone (the batch never rides on it, nor it on the batch)",
          rows.get("immediate", {}).get("moves"), ["ai-core v0.70.0 -> v0.71.0"])
    check("...while the pending library pin keeps waiting for its window",
          ("batch" in rows, [h["name"] for h in r["held"]]), (False, ["svc"]))
    rows = svc_rows(coalesce_plan(rel, 4.0))
    check("when the batch opens it carries no immediate module",
          [m.split()[0] for m in rows.get("batch", {}).get("moves", [])], ["platform-contracts-go"])

    # The release fan-out already opened ai-core's PR: a fresh branch carries it, so the planner
    # leaves it alone rather than re-pushing it and restarting its CI.
    fan_out = {"svc": {"chore/bump-ai-core-v0.71.0": (SVC_GOMOD.replace("ai-core v0.70.0", "ai-core v0.71.0"), 0.55)}}
    check("an immediate PR already open (fresh branch) is not re-made",
          "immediate" in svc_rows(coalesce_plan(rel, 0.6, branches=fan_out)), False)


def test_coalescing_inflight() -> None:
    print("\ncoalescing: an open batch is left alone, and the next release waits a window of its own")
    contracts = {"v0.10.0": -100, "v0.11.0": 0.0}
    rel = {"platform-contracts-go": contracts, "org-core": {"v0.5.0": -100}, "ai-core": {"v0.70.0": -100}}
    open_batch = {"svc": {"chore/bump-platform-contracts-go-v0.11.0":
                          (SVC_GOMOD.replace("contracts-go v0.10.0", "contracts-go v0.11.0"), 4.0)}}
    r = coalesce_plan(rel, 5.0, branches=open_batch)
    check("every lagging pin already in a fresh bump branch: nothing is re-pushed",
          (svc_rows(r), any(i.startswith("svc:") for i in r["inflight"])), ({}, True))

    rel2 = {**rel, "platform-contracts-go": {**contracts, "v0.12.0": 4.5}}
    r = coalesce_plan(rel2, 6.0, branches=open_batch)
    check("a release newer than the open batch starts its own window (no re-open every pass)",
          ({h["name"]: h["due"] for h in r["held"]}.get("svc"), svc_rows(r)), (at(8.5).isoformat(), {}))
    rows = svc_rows(coalesce_plan(rel2, 8.5, branches=open_batch))
    check("...and at its window the new batch carries it, superseding the open one",
          rows.get("batch", {}).get("version"), "v0.12.0")

    stale = {"svc": {"chore/bump-platform-contracts-go-v0.11.0":
                     (SVC_GOMOD.replace("contracts-go v0.10.0", "contracts-go v0.11.0"), -30.0)}}
    check("a bump branch older than --fresh-hours no longer counts: a stuck batch is rebuilt",
          "batch" in svc_rows(coalesce_plan(rel, 5.0, branches=stale)), True)

    import cascade_reconcile as cr
    import release_cascade_policy as rcp

    class NoReleaseTimes(CascadeApi):
        def get(self, owner, path, raw=False):
            return None if "/releases?" in path else super().get(owner, path, raw)

    r = cr.plan(cascade_graph(), NoReleaseTimes(rel, {"svc": SVC_GOMOD}), {"svc"},
                policy=rcp.load(POLICY_FILE), now=at(0.5))
    check("a release time that cannot be read never holds a consumer back",
          "batch" in svc_rows(r), True)
    check("(control) the same plan with release times holds it",
          "batch" in svc_rows(coalesce_plan(rel, 0.5)), False)


def test_coalescing_branch_prefix() -> None:
    print("\ncoalescing: bump PRs keep the chore/bump- prefix tooling finds them by")
    import supersede as sp  # bump-module-pin/supersede.py, on sys.path below
    rel = {"platform-contracts-go": {"v0.10.0": -100, "v0.11.0": 0.0, "v0.12.0": 1.0},
           "org-core": {"v0.5.0": -100, "v0.6.0": 1.0}, "ai-core": {"v0.70.0": -100}}
    batch = svc_rows(coalesce_plan(rel, 5.0)).get("batch", {})
    action = yaml_load(BUMP_ACTION)
    cpr = next(st for st in action["runs"]["steps"] if st.get("id") == "cpr")
    # The guard names the branch after the primary it keeps, which is the row's own primary
    # whenever the consumer is behind on it.
    branch = cpr["with"]["branch"].replace("${{ steps.guard.outputs.short }}", batch.get("short", "?")) \
                                  .replace("${{ steps.guard.outputs.version }}", batch.get("version", "?"))
    check("a batch's branch is chore/bump-<most upstream module>-<its version>",
          branch, "chore/bump-platform-contracts-go-v0.12.0")
    moves = [(batch["short"], batch["version"])] + [
        (c.split("@")[0].rsplit("/", 1)[-1], c.split("@")[1]) for c in batch["companions"].split()]
    out = sp.decide([{"number": 7, "headRefName": "chore/bump-platform-contracts-go-v0.11.0"},
                     {"number": 8, "headRefName": "chore/bump-org-core-v0.5.1"},
                     {"number": 9, "headRefName": "chore/bump-ai-core-v0.70.1"}], moves, branch)
    check("...so supersede closes the older batch and an older single bump of a companion, and "
          "never the immediate module's PR",
          out, ["close 7 platform-contracts-go v0.11.0", "close 8 org-core v0.5.1"])


def yaml_load(path: pathlib.Path):
    import yaml
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_coalescing_workflow_wiring() -> None:
    print("\ncoalescing: the workflows ask the policy, and only immediate releases fan out")
    wf = yaml_load(RELEASE_WF)
    jobs = wf["jobs"]
    check("resolve exposes the cascade decision",
          jobs["resolve"]["outputs"].get("cascade"), "${{ steps.cascade.outputs.cascade }}")
    step = next(st for st in jobs["resolve"]["steps"] if st.get("id") == "cascade")
    check("...read from the policy file through the one reader",
          ("release_cascade_policy.py" in step["run"], "controls/release-cascade.yaml" in step["run"]),
          (True, True))
    check("bump-consumers runs unless the release is coalesced (a missing answer fans out)",
          "needs.resolve.outputs.cascade != 'coalesced'" in jobs["bump-consumers"]["if"], True)
    report = jobs["fan-out-report"]["steps"][0]
    check("the fan-out report treats a coalesced release as handed over, not as failed",
          ('CASCADE: ${{ needs.resolve.outputs.cascade }}' in yaml_dump_env(report),
           '"${CASCADE}" == "coalesced"' in report["run"]), (True, True))
    check("no new permission on any module-release job (callers cap the token at load time)",
          {k: v.get("permissions") for k, v in jobs.items()},
          {"resolve": {"contents": "read", "id-token": "write"},
           "ci-gate": {"contents": "read", "actions": "read"},
           "release": {"contents": "write", "id-token": "write", "attestations": "write", "actions": "read"},
           "bump-consumers": {"contents": "read", "id-token": "write"},
           "fan-out-report": None})
    check("...nor at workflow level", wf["permissions"], {"contents": "read", "actions": "read"})

    rec = yaml_load(RECONCILE_WF)
    plan_steps = rec["jobs"]["plan"]["steps"]
    co = next(st for st in plan_steps if st.get("name") == "Check out the planner")
    check("the reconcile checks out controls/ for the policy", "controls" in co["with"]["sparse-checkout"], True)
    pl = next(st for st in plan_steps if st.get("id") == "plan")
    check("...and passes it to the planner", "--policy .reconcile-central/controls/release-cascade.yaml" in pl["run"], True)
    check("reconcile permissions are unchanged",
          (rec["permissions"], {k: v.get("permissions") for k, v in rec["jobs"].items()}),
          ({}, {"auto-merge": {"contents": "read", "id-token": "write"},
                "plan": {"contents": "read", "id-token": "write"},
                "bump": {"contents": "read", "id-token": "write"},
                "frontends": {"contents": "read", "id-token": "write"},
                "report": None}))


def yaml_dump_env(step: dict) -> str:
    return "\n".join(f"{k}: {v}" for k, v in (step.get("env") or {}).items())

def main() -> int:
    print("release cascade: dependency DAG derivation")
    test_fan_out_downward()
    test_shared_library_fan_out()
    test_template_is_checked_and_never_delivered()
    test_cycle_is_withheld()
    test_pins_upward()
    test_pin_policy()
    test_bump_regenerates_openapi_contract()
    test_bump_test_steps_are_not_a_deployment()
    test_coalescing_policy_file()
    test_coalescing_window()
    test_coalescing_immediate()
    test_coalescing_inflight()
    test_coalescing_branch_prefix()
    test_coalescing_workflow_wiring()

    print()
    if failures:
        print(f"::error::{len(failures)} assertion(s) failed: {', '.join(failures)}")
        return 1
    print("all assertions passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
