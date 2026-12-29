#!/usr/bin/env python3
"""Self-test of the Go lint gate: config/go-lint/golangci.yaml, scripts/go-lint-ratchet.py, wiring.

It runs in every Go repository, so a mistake here either stops the whole fleet or stops nothing.
Everything is tried with the real linter: what matters is what golangci-lint does with this
configuration, which reading the file does not show.

Usage: test_go_lint_ratchet.py [--linter PATH]
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "fixtures" / "go-lint"
LINTER = "golangci-lint"

spec = importlib.util.spec_from_file_location("go_lint_ratchet", ROOT / "scripts" / "go-lint-ratchet.py")
ratchet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ratchet)

GOOD = "package m\n\nimport \"os\"\n\nfunc Enter(d string) error { return os.Chdir(d) }\n"
DROPS = "\nfunc Drop{n}(d string) {{ _ = os.Chdir(d) }}\n"


def drops(*names: str) -> str:
    return GOOD + "".join(DROPS.format(n=n) for n in names)


class Repo:
    """A Go module with history, and the event GitHub would report for it."""

    def __init__(self, tmp: str):
        self.path = Path(tmp)
        self.git("init", "--quiet", "--initial-branch=main")
        self.git("config", "user.name", "t")
        self.git("config", "user.email", "t@example.com")
        self.write("go.mod", "module example.com/m\n\ngo 1.25\n")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.path, check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(self, name: str, text: str) -> None:
        (self.path / name).write_text(text, encoding="utf-8", newline="\n")

    def commit(self, name: str = "m.go", text: str | None = None) -> str:
        if text is not None:
            self.write(name, text)
        self.git("add", "-A")
        self.git("commit", "--quiet", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")

    def main_is_here(self) -> None:
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def judge(self, event_name: str = "push", event: dict | None = None, linter: str = "") -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event.json"
            path.write_text(json.dumps(event or {}), encoding="utf-8")
            env = {"GITHUB_EVENT_NAME": event_name, "GITHUB_EVENT_PATH": str(path), "GITHUB_STEP_SUMMARY": ""}
            argv = ["go-lint-ratchet.py", "--repo-root", str(self.path), "--linter", linter or LINTER]
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", argv), \
                    contextlib.redirect_stdout(out):
                return ratchet.main(), out.getvalue()


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.repo = Repo(tmp.name)


class TheConfiguration(unittest.TestCase):
    def test_finds_every_example_and_nothing_else(self):
        want = set()
        for path in FIXTURE.glob("*.go"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                m = re.search(r"// want: (.+)$", line)
                if m:
                    want.add((path.name, number, m.group(1)))
        got = [(i["Pos"]["Filename"], i["Pos"]["Line"], ratchet.check_of(i))
               for i in ratchet.lint(FIXTURE, LINTER, ratchet.CONFIG, "")]
        self.assertEqual(sorted(want), sorted(got))

    def test_every_linter_has_an_example(self):
        linters = yaml.safe_load(ratchet.CONFIG.read_text(encoding="utf-8"))["linters"]
        checks = set(re.findall(r"// want: (.+)$", (FIXTURE / "found.go").read_text(encoding="utf-8"), re.M))
        want = set(linters["enable"]) - {"gosec", "govet"}
        want |= {f"gosec {r}" for r in linters["settings"]["gosec"]["includes"]}
        want |= {f"govet {r}" for r in linters["settings"]["govet"]["enable"]}
        self.assertEqual(want, checks)


class TheRatchet(Case):
    def test_a_rise_fails_and_names_only_the_new_finding(self):
        self.repo.commit(text=drops("Old"))
        self.repo.main_is_here()
        self.repo.git("checkout", "--quiet", "-b", "change")
        # The old one moves down the file: it is still the old one.
        self.repo.commit(text=drops("New", "Old"))
        code, out = self.repo.judge()
        self.assertEqual(1, code, out)
        self.assertIn("errcheck: 1 on main, 2 here", out)
        self.assertEqual(1, out.count("::error file="), out)
        self.assertIn("file=m.go,line=7,", out)
        self.assertEqual("change", self.repo.git("branch", "--show-current"), "left on another commit")

    def test_what_main_has_passes_and_a_fall_holds(self):
        self.repo.commit(text=drops("A", "B"))
        self.repo.main_is_here()
        self.repo.git("checkout", "--quiet", "-b", "change")
        self.repo.commit("other.go", "package m\n")
        self.assertEqual(0, self.repo.judge()[0])
        self.repo.commit(text=drops("A"))
        code, out = self.repo.judge()
        self.assertEqual(0, code)
        self.assertIn("| errcheck | 2 | 1 |", out)
        # Merged, and the next change is held to the lower count with nobody having written it down.
        self.repo.main_is_here()
        self.repo.commit(text=drops("A", "C"))
        self.assertEqual(1, self.repo.judge()[0])

    def test_one_check_does_not_pay_for_another(self):
        self.repo.commit(text=drops("A", "B"))
        self.repo.main_is_here()
        self.repo.git("checkout", "--quiet", "-b", "change")
        self.repo.commit(text=GOOD)
        self.repo.commit("n.go", 'package m\n\nimport "net/http"\n\nfunc Get() (*http.Request, error) '
                                 '{ return http.NewRequest("GET", "http://example.com", nil) }\n')
        code, out = self.repo.judge()
        self.assertEqual(1, code)
        self.assertIn("noctx: 0 on main, 1 here", out)

    def test_a_reason_on_the_line_is_taken(self):
        self.repo.commit(text=GOOD)
        self.repo.main_is_here()
        self.repo.git("checkout", "--quiet", "-b", "change")
        self.repo.commit(text=GOOD + "\nfunc D(d string) { _ = os.Chdir(d) } //nolint:errcheck // it may be gone\n")
        self.assertEqual(0, self.repo.judge()[0])

    def test_a_new_repository_starts_at_zero(self):
        self.repo.commit(text=drops("A"))
        self.assertEqual(1, self.repo.judge()[0])

    def test_a_repository_with_no_go_yet(self):
        self.repo.commit("README.md", "x\n")
        self.repo.main_is_here()
        self.repo.git("checkout", "--quiet", "-b", "change")
        self.repo.commit("README.md", "y\n")
        self.assertEqual(0, self.repo.judge(linter="no-such-linter")[0])

    def test_code_that_does_not_compile_is_not_nothing_found(self):
        self.repo.commit(text=GOOD)
        self.repo.main_is_here()
        self.repo.git("checkout", "--quiet", "-b", "change")
        self.repo.commit(text="package m\n\nfunc F() int { return missing }\n")
        self.assertEqual(2, self.repo.judge()[0])

    def test_the_change_that_repairs_main_can_merge(self):
        sound = (self.repo.path / "go.mod").read_text(encoding="utf-8")
        for what, name, text in (
            ("it does not compile", "m.go", "package m\n\nfunc F() int { return missing }\n"),
            ("a module it needs is not there", "go.mod",
             sound + "\nrequire example.com/x v1.0.0\n\nreplace example.com/x => ./gone\n"),
        ):
            with self.subTest(what):
                self.repo.commit(text=drops("A"))
                self.repo.commit(name, text)
                self.repo.main_is_here()
                self.repo.git("checkout", "--quiet", "-B", "change")
                self.repo.write("go.mod", sound)
                self.repo.commit(text=drops("A"))
                code, out = self.repo.judge()
                self.assertEqual(0, code, out)
                self.assertIn("main could not be linted", out)

    def test_a_linter_that_cannot_run_is_not_nothing_found(self):
        self.repo.commit(text=GOOD)
        self.repo.commit(text=GOOD + "\n// changed\n")
        with mock.patch.object(ratchet, "CONFIG", self.repo.path / "missing.yaml"):
            self.assertEqual(2, self.repo.judge()[0])


    def test_a_linter_that_fails_once_is_run_again(self):
        self.repo.commit(text=GOOD)
        self.repo.commit(text=drops("A"))
        real, runs = ratchet.run, []

        def flaky(cmd, repo):
            if cmd[1] == "run":
                runs.append(cmd)
                if len(runs) == 1:
                    return subprocess.CompletedProcess(cmd, 5, "", "no go files to analyze")
            return real(cmd, repo)

        with mock.patch.object(ratchet, "run", flaky):
            self.assertEqual(1, self.repo.judge()[0])
        self.assertEqual(3, len(runs))


class TheCommitItIsHeldTo(Case):
    def base(self, event_name: str, event: dict | None = None) -> str | None:
        return ratchet.base_commit(self.repo.path, event_name, event or {})

    def test_a_pull_request_is_held_to_the_tip_it_merges_into(self):
        self.repo.commit("a", "1")
        self.repo.git("checkout", "--quiet", "-b", "change")
        self.repo.commit("b", "1")
        self.repo.git("checkout", "--quiet", "main")
        tip = self.repo.commit("a", "2")
        self.repo.git("merge", "--quiet", "--no-ff", "-m", "merge", "change")
        self.assertEqual(tip, self.base("pull_request"))

    def test_a_branch_push_is_held_to_main_and_not_to_the_push_before(self):
        forked = self.repo.commit("a", "1")
        self.repo.main_is_here()
        self.repo.git("checkout", "--quiet", "-b", "change")
        earlier = self.repo.commit("b", "1")
        self.repo.commit("b", "2")
        self.assertEqual(forked, self.base("push", {"before": earlier}))

    def test_a_push_to_main_is_held_to_what_main_was(self):
        before = self.repo.commit("a", "1")
        self.repo.commit("a", "2")
        self.repo.commit("a", "3")
        self.repo.main_is_here()
        self.assertEqual(before, self.base("push", {"before": before}))

    def test_a_run_started_by_hand_on_main_is_held_to_the_commit_before(self):
        before = self.repo.commit("a", "1")
        self.repo.commit("a", "2")
        self.repo.main_is_here()
        self.assertEqual(before, self.base("workflow_dispatch"))

    def test_a_first_commit_has_none(self):
        self.repo.commit("a", "1")
        self.repo.main_is_here()
        self.assertIsNone(self.base("push", {"before": "0" * 40}))


class TheWiring(unittest.TestCase):
    def setUp(self):
        workflows = ROOT / ".github" / "workflows"
        self.service = yaml.safe_load((workflows / "service-ci.yaml").read_text(encoding="utf-8"))["jobs"]
        self.lint = yaml.safe_load((workflows / "go-lint.yaml").read_text(encoding="utf-8"))["jobs"]["ratchet"]

    def test_every_go_pipeline_runs_it_and_waits_for_it(self):
        job = self.service["lint"]
        self.assertEqual("coderaxis/ci-workflows/.github/workflows/go-lint.yaml@v1", job["uses"])
        self.assertIn("language == 'go'", job["if"])
        for waits in ("artifact", "ci-passed", "notify"):
            self.assertIn("lint", self.service[waits]["needs"], waits)

    def test_it_runs_on_our_own_runners_with_the_whole_history(self):
        self.assertEqual("inboxxhq-ci", self.lint["runs-on"])
        self.assertEqual(0, self.lint["steps"][0]["with"]["fetch-depth"])


if __name__ == "__main__":
    if "--linter" in sys.argv:
        at = sys.argv.index("--linter")
        LINTER = str(Path(sys.argv[at + 1]).resolve())
        del sys.argv[at:at + 2]
    unittest.main(verbosity=1)
