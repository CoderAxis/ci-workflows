#!/usr/bin/env python3
"""Self-test for the dev pin-order guard (scripts/dev_pin_order.py).

    python3 scripts/test_dev_pin_order.py

Two halves, as for the other fast-path and gate guards.

THE GUARD, against a real infra layout in a temporary directory and a fake compare API. The case it
exists for is org-bff on 2026-12-01: a rerun of an older main run pinned its commit over a newer
one already on dev. The bias is one-directional. A wrong "skip" leaves a good build off dev, so
only a definite "behind" may skip; every unknown pins, as the pipeline always did.

THE WIRING, against deploy-reusable.yaml itself. A guard nothing calls is the failure this
repository keeps rediscovering, so the pin step must check the guard out, call it inside the push
retry loop after the reset to the freshest main and before the overlay is written, and treat its
exit 10 as "do not pin".
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import dev_pin_order as guard  # noqa: E402

OLD = "d54040408299545ac7f2df7cbe1998567edb9cc7"
NEW = "867426a4376cd85107e9dae89e0788aa63baa5e7"
DIGEST_OLD = "sha256:" + "86" * 32
DIGEST_NEW = "sha256:" + "90" * 32

OVERLAY = """\
resources:
  - ../../base
# BEGIN gitops-managed image (set by CI/backfill — RFC-0018; do not hand-edit)
images:
  - name: inboxxhq/{service}
    newName: 063088900996.dkr.ecr.us-east-1.amazonaws.com/inboxxhq/{service}
    digest: {digest}
# END gitops-managed image
"""


def write_infra(root: Path, service: str, digest: str | None, releases: list[dict], kind: str = "services") -> None:
    overlay = root / kind / service / "overlays" / "dev"
    overlay.mkdir(parents=True)
    if digest is None:
        text = "resources:\n  - ../../base\n"
    else:
        text = OVERLAY.format(service=service, digest=digest)
    (overlay / "kustomization.yaml").write_text(text, encoding="utf-8")
    (root / "releases").mkdir(exist_ok=True)
    for record in releases:
        name = f"{record['service']}-{record['source_commit'][:8]}.json"
        (root / "releases" / name).write_text(json.dumps(record), encoding="utf-8")


def release(service: str, commit: str, digest: str, created: str = "2026-12-01T09:26:20Z") -> dict:
    return {
        "release_id": f"{service}-{commit[:8]}",
        "service": service,
        "source_commit": commit,
        "image_ref": f"063088900996.dkr.ecr.us-east-1.amazonaws.com/inboxxhq/{service}@{digest}",
        "deployed_envs": ["dev"],
        "created_at": created,
        "state": "dev_deployed",
    }


class FakeCompare:
    """compare(base, head) answering from a table, recording every call."""

    def __init__(self, status: str | None = None, error: Exception | None = None):
        self.status, self.error, self.calls = status, error, []

    def __call__(self, base: str, head: str) -> str:
        self.calls.append((base, head))
        if self.error is not None:
            raise self.error
        return self.status or ""


def run(root: Path, commit: str, compare: FakeCompare, service: str = "org-bff") -> tuple[int, str]:
    out = io.StringIO()
    with redirect_stdout(out):
        code = guard.main(
            ["--infra-root", str(root), "--service", service, "--commit", commit, "--repo", "o/r"],
            compare=compare,
        )
    return code, out.getvalue()


class GuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_rerun_of_an_older_run_does_not_pin_over_a_newer_one(self) -> None:
        # The 2026-12-01 order of events: dev pins NEW (#401); the rerun built OLD (#400).
        write_infra(self.root, "org-bff", DIGEST_NEW, [release("org-bff", NEW, DIGEST_NEW)])
        compare = FakeCompare("behind")
        code, out = run(self.root, OLD, compare)
        self.assertEqual(code, guard.SKIP)
        self.assertEqual(compare.calls, [(NEW, OLD)], "compare must be base=dev's commit, head=this build")
        self.assertIn("::notice::", out)

    def test_a_newer_build_pins(self) -> None:
        write_infra(self.root, "org-bff", DIGEST_OLD, [release("org-bff", OLD, DIGEST_OLD)])
        self.assertEqual(run(self.root, NEW, FakeCompare("ahead"))[0], guard.PIN)

    def test_a_rebuild_of_the_pinned_commit_pins_without_asking(self) -> None:
        write_infra(self.root, "org-bff", DIGEST_NEW, [release("org-bff", NEW, DIGEST_NEW)])
        compare = FakeCompare("behind")
        self.assertEqual(run(self.root, NEW, compare)[0], guard.PIN)
        self.assertEqual(compare.calls, [])

    def test_identical_and_diverged_pin(self) -> None:
        write_infra(self.root, "org-bff", DIGEST_OLD, [release("org-bff", OLD, DIGEST_OLD)])
        self.assertEqual(run(self.root, NEW, FakeCompare("identical"))[0], guard.PIN)
        code, out = run(self.root, NEW, FakeCompare("diverged"))
        self.assertEqual(code, guard.PIN)
        self.assertIn("::warning::", out)

    def test_every_unknown_pins(self) -> None:
        with self.subTest("the compare API fails"):
            write_infra(self.root, "org-bff", DIGEST_NEW, [release("org-bff", NEW, DIGEST_NEW)])
            code, out = run(self.root, OLD, FakeCompare(error=OSError("HTTP 502")))
            self.assertEqual(code, guard.PIN)
            self.assertIn("::warning::", out)
        with self.subTest("no release record names the pinned digest"):
            other = Path(self.tmp.name) / "no-record"
            write_infra(other, "org-bff", DIGEST_NEW, [release("org-bff", OLD, DIGEST_OLD)])
            compare = FakeCompare("behind")
            self.assertEqual(run(other, OLD, compare)[0], guard.PIN)
            self.assertEqual(compare.calls, [])
        with self.subTest("the overlay has no managed digest (first pin)"):
            first = Path(self.tmp.name) / "first-pin"
            write_infra(first, "org-bff", None, [])
            self.assertEqual(run(first, OLD, FakeCompare("behind"))[0], guard.PIN)
        with self.subTest("the service has no overlay at all"):
            empty = Path(self.tmp.name) / "empty"
            empty.mkdir()
            self.assertEqual(run(empty, OLD, FakeCompare("behind"))[0], guard.PIN)

    def test_a_service_sharing_the_name_prefix_is_not_read(self) -> None:
        # releases/org-bff-*.json also globs org-bff-worker-*.json.
        write_infra(self.root, "org-bff", DIGEST_NEW, [release("org-bff-worker", NEW, DIGEST_NEW)])
        compare = FakeCompare("behind")
        self.assertEqual(run(self.root, OLD, compare)[0], guard.PIN)
        self.assertEqual(compare.calls, [])

    def test_the_newest_record_for_a_digest_wins(self) -> None:
        write_infra(self.root, "org-bff", DIGEST_NEW, [
            release("org-bff", OLD, DIGEST_NEW, created="2026-12-01T08:00:00Z"),
            release("org-bff", NEW, DIGEST_NEW, created="2026-12-01T09:26:20Z"),
        ])
        self.assertEqual(guard.pinned_commit(self.root, "org-bff", DIGEST_NEW), NEW)

    def test_frontends_and_the_inboxxhq_prefix(self) -> None:
        write_infra(self.root, "web-app", DIGEST_NEW, [release("web-app", NEW, DIGEST_NEW)], kind="frontends")
        compare = FakeCompare("behind")
        self.assertEqual(run(self.root, OLD, compare, service="inboxxhq-web-app")[0], guard.SKIP)


class WiringTest(unittest.TestCase):
    def setUp(self) -> None:
        workflow = yaml.safe_load((REPO / ".github/workflows/deploy-reusable.yaml").read_text(encoding="utf-8"))
        self.steps = workflow["jobs"]["build-and-pin"]["steps"]
        names = [step.get("name", "") for step in self.steps]
        self.pin_index = names.index("Pin digest into dev overlay (first consumer)")
        self.pin = self.steps[self.pin_index]

    def test_the_guard_is_checked_out_before_the_pin(self) -> None:
        checkouts = [
            (i, step) for i, step in enumerate(self.steps)
            if str(step.get("uses", "")).startswith("actions/checkout")
            and step.get("with", {}).get("repository") == "coderaxis/ci-workflows"
        ]
        self.assertTrue(checkouts, "the build-and-pin job never checks the guard out")
        index, step = checkouts[-1]
        self.assertLess(index, self.pin_index)
        self.assertIn("scripts/dev_pin_order.py", str(step["with"].get("sparse-checkout", "")))
        self.assertEqual(step["with"].get("path"), ".ci-workflows-pin-order")

    def test_the_guard_runs_in_the_loop_between_the_reset_and_the_overlay_write(self) -> None:
        script = self.pin["run"]
        loop = script.index("while [")
        reset = script.index("git reset --hard --quiet origin/main", loop)
        call = script.index(".ci-workflows-pin-order/scripts/dev_pin_order.py", loop)
        write = script.index("scripts/gitops-set-image.sh", loop)
        done = script.index("\ndone", loop)
        self.assertLess(reset, call)
        self.assertLess(call, write)
        self.assertLess(write, done)
        self.assertIn('--commit "${GITHUB_SHA}"', script)
        self.assertIn('[ "${order}" -eq 10 ]', script)

    def test_the_guard_has_a_token_for_the_service_repository(self) -> None:
        self.assertEqual(self.pin["env"].get("GH_REPO_TOKEN"), "${{ github.token }}")


if __name__ == "__main__":
    unittest.main(verbosity=1)
