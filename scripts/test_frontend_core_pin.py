#!/usr/bin/env python3
"""Tests for scripts/frontend_core_pin.py and its wiring, against a fake GitHub (no network).

The fake models frontend-core as a commit graph and answers what the guard asks: compare (is one
commit an ancestor of the other), the pull requests a commit belongs to, and an app's open bump
pull requests with the `.frontend-core-ref` each one carries. The cases are the real ones of
2026-12-24/25: inboxxhq-web-app pinned the head of the open frontend-core #207, so every bump to
main's tip was a revert (#552); inboxxhq-web-console #475 targets a tip older than main's pin.
"""
from __future__ import annotations

import contextlib
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import frontend_core_pin as fcp  # noqa: E402

FAILS = 0
CORE = "coderaxis/frontend-core"


def expect(cond: bool, msg: str) -> None:
    global FAILS
    print(f"  {'ok  ' if cond else 'FAIL'}  {msg}")
    FAILS += 0 if cond else 1


def sha(c: str) -> str:
    return (c * 40)[:40]


class FakeCore:
    """frontend-core as a commit graph plus an app's open pull requests."""

    def __init__(self, parents: dict[str, list[str]], pulls: dict[str, list[dict]] | None = None,
                 app_prs: list[dict] | None = None, app_files: dict[str, str] | None = None,
                 fail_on: str = ""):
        self.parents, self.pulls = parents, pulls or {}
        self.app_prs, self.app_files = app_prs or [], app_files or {}
        self.fail_on, self.sent = fail_on, []

    def ancestors(self, c: str) -> set[str]:
        seen, todo = set(), [c]
        while todo:
            x = todo.pop()
            if x not in seen:
                seen.add(x)
                todo += self.parents.get(x, [])
        return seen

    def get(self, owner, path, raw=False):
        if self.fail_on and self.fail_on in path:
            raise RuntimeError("HTTP 502")
        if "/compare/" in path:
            base, head = path.split("/compare/", 1)[1].split("?")[0].split("...")
            if base not in self.parents or head not in self.parents:
                return None
            if base == head:
                return {"status": "identical"}
            if base in self.ancestors(head):
                return {"status": "ahead"}
            if head in self.ancestors(base):
                return {"status": "behind"}
            return {"status": "diverged"}
        if path.endswith("/pulls") and "/commits/" in path:
            return self.pulls.get(path.split("/commits/", 1)[1].split("/")[0], [])
        if "/pulls?state=open" in path:
            return self.app_prs
        if "/contents/.frontend-core-ref?ref=" in path:
            return self.app_files.get(path.split("?ref=", 1)[1])
        return None

    def send(self, owner, method, path, body=None):
        if self.fail_on and self.fail_on in path:
            raise RuntimeError("HTTP 403")
        self.sent.append((method, path, body))
        return {}


# main: m1 <- m2 (47a3bb37) <- m3 (4cdef15d) <- m4 (3c4b476e) <- m5 (54285b3b) <- m6 (6f9a8a26)
# #207: p1 (384a7846), parent m2. After it merges as a squash: m7 (parent m6) <- m8.
M = {k: sha(k) for k in ("1", "2", "3", "4", "5", "6", "7", "8")}
P1, LOST = sha("c"), sha("d")
MAIN = {M["1"]: [], M["2"]: [M["1"]], M["3"]: [M["2"]], M["4"]: [M["3"]], M["5"]: [M["4"]],
        M["6"]: [M["5"]], P1: [M["2"]], LOST: [M["2"]]}
OPEN_207 = {P1: [{"number": 207, "state": "open", "merged_at": None, "merge_commit_sha": "q" * 40}]}
MERGED = dict(MAIN, **{M["7"]: [M["6"]], M["8"]: [M["7"]]})
MERGED_207 = {P1: [{"number": 207, "state": "closed", "merged_at": "2026-12-27T00:00:00Z",
                    "merge_commit_sha": M["7"]}]}


def verdict_tests() -> None:
    print("\nfrontend-core pin: a pin moves only to a commit that carries it")
    ok, why = fcp.verdict(FakeCore(MAIN), CORE, M["2"], M["6"])
    expect(ok and "contains" in why, f"a newer tip on main carries an older main pin: {why}")
    ok, why = fcp.verdict(FakeCore(MAIN), CORE, M["6"], M["4"])
    expect(not ok and "older" in why, f"web-console #475 replayed: an older tip is refused: {why}")
    ok, why = fcp.verdict(FakeCore(MAIN, OPEN_207), CORE, P1, M["6"])
    expect(not ok and "open coderaxis/frontend-core#207" in why and "once it merges" in why,
           f"web-app #552 replayed: main's tip lacks the open #207 the app pins: {why}")
    ok, why = fcp.verdict(FakeCore(MERGED, MERGED_207), CORE, P1, M["8"])
    expect(ok and "#207" in why, f"once #207 is squash-merged, a tip containing the merge carries the pin: {why}")
    ok, why = fcp.verdict(FakeCore(MERGED, MERGED_207), CORE, P1, M["6"])
    expect(not ok and "does not contain yet" in why, f"...and a tip from before that merge does not: {why}")
    ok, why = fcp.verdict(FakeCore(MAIN), CORE, LOST, M["6"])
    expect(not ok and "a person must choose" in why, f"a pin on no pull request holds: {why}")
    ok, why = fcp.verdict(FakeCore(MAIN), CORE, sha("e"), M["6"])
    expect(not ok and "not a commit" in why, f"a pin frontend-core does not have holds: {why}")
    ok, _ = fcp.verdict(FakeCore(MAIN), CORE, M["6"], M["6"])
    expect(not ok, "the same commit is nothing to move")
    try:
        fcp.verdict(FakeCore(MAIN, fail_on="/compare/"), CORE, M["2"], M["6"])
        raised = False
    except RuntimeError:
        raised = True
    expect(raised, "a comparison that cannot be read raises, so every caller holds the pin")


def cli_tests() -> None:
    print("\nfrontend-core pin: the check step's outputs")
    real = fcp._api_from_env

    def run(argv, api):
        fcp._api_from_env = lambda *a, **k: api
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = fcp.main(argv)
        finally:
            fcp._api_from_env = real
        return rc, out.getvalue(), err.getvalue()

    rc, out, _ = run(["check", "--core", CORE, "--pin", M["2"], "--target", M["6"]], FakeCore(MAIN))
    lines = out.splitlines()
    expect(rc == 0 and lines[0] == "carries=true" and lines[1].startswith("reason="),
           f"carries=true and a one-line reason: {out!r}")
    rc, out, _ = run(["check", "--core", CORE, "--pin", P1, "--target", M["6"]], FakeCore(MAIN, OPEN_207))
    expect(rc == 0 and out.splitlines()[0] == "carries=false" and "#207" in out, f"carries=false: {out!r}")
    rc, out, err = run(["check", "--core", CORE, "--pin", M["2"], "--target", M["6"]],
                       FakeCore(MAIN, fail_on="/compare/"))
    expect(rc == 2 and not out and "::error::" in err, f"cannot tell: exit 2, no outputs: {rc} {err!r}")
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            fcp.main(["check", "--core", CORE, "--pin", "abc", "--target", M["6"]])
        refused = False
    except SystemExit as e:
        refused = e.code == 2
    expect(refused, "a short SHA is refused before anything is read")


def pr(n, branch, head, repo="InboxxHQ-CoderAxis/inboxxhq-web-app"):
    return {"number": n, "head": {"ref": branch, "sha": head, "repo": {"full_name": repo}}}


def ref(c):
    return f"# header\ncore_repo=coderaxis/frontend-core\ncore_sha={c}\nbumped_at=x\n"


def sweep_tests() -> None:
    print("\nfrontend-core pin: open bump pull requests that would move the pin backwards are closed")
    app = "InboxxHQ-CoderAxis/inboxxhq-web-app"
    prs = [pr(552, "chore/bump-frontend-core-666666666", "h552"),
           pr(553, "chore/bump-frontend-core-888888888", "h553"),
           pr(554, "chore/bump-frontend-core-444444444", "h554", repo="someone/fork"),
           pr(555, "fix/people-search", "h555"),
           pr(556, "chore/bump-frontend-core-ccccccccc", "h556"),
           pr(557, "chore/bump-frontend-core-broken", "h557")]
    files = {"h552": ref(M["6"]), "h553": ref(M["8"]), "h554": ref(M["4"]), "h555": ref(M["1"]),
             "h556": ref(P1), "h557": "core_sha=short\n"}
    fake = FakeCore(MAIN, OPEN_207, prs, files)
    log = fcp.sweep(fake, CORE, app, P1, keep="chore/bump-frontend-core-888888888")
    closed = sorted({p.split("/")[-1] for m, p, _ in fake.sent if m == "PATCH"})
    expect(closed == ["552"], f"web-app #552 (main's tip, lacks the pinned #207) is closed, nothing else: {closed}")
    calls = [(m, p) for m, p, _ in fake.sent]
    expect(calls == [("POST", f"/repos/{app}/issues/552/comments"), ("PATCH", f"/repos/{app}/pulls/552"),
                     ("DELETE", f"/repos/{app}/git/refs/heads/chore/bump-frontend-core-666666666")],
           f"commented on, closed, then its branch deleted: {calls}")
    body = fake.sent[0][2]["body"]
    expect("backwards" in body and "#207" in body, f"the comment says why: {body!r}")
    expect(any("#557" in ln and "no core_sha" in ln for ln in log), f"an unreadable pin file is left open and logged: {log}")

    console = "InboxxHQ-CoderAxis/inboxxhq-web-console"
    fake = FakeCore(MAIN, {}, [pr(475, "chore/bump-frontend-core-444444444", "h475", repo=console),
                               pr(480, "chore/bump-frontend-core-666666666", "h480", repo=console)],
                    {"h475": ref(M["4"]), "h480": ref(M["6"])})
    fcp.sweep(fake, CORE, console, M["6"])
    expect([p for m, p, _ in fake.sent if m == "PATCH"] == [f"/repos/{console}/pulls/475"],
           "web-console #475 (older than main's pin) is closed; one at main's pin is left")

    fake = FakeCore(MAIN, {}, [pr(475, "chore/bump-frontend-core-444444444", "h475", repo=console)],
                    {"h475": ref(M["4"])}, fail_on="/pulls/475")
    log = fcp.sweep(fake, CORE, console, M["6"])
    expect(any(ln.startswith("::warning::#475: could not close") for ln in log), f"a refused close is a warning: {log}")

    fake = FakeCore(MAIN, {}, [pr(475, "chore/bump-frontend-core-444444444", "h475", repo=console)],
                    {"h475": ref(M["4"])}, fail_on="/compare/")
    log = fcp.sweep(fake, CORE, console, M["6"])
    expect(not fake.sent and any("cannot compare" in ln for ln in log), f"an unreadable comparison closes nothing: {log}")


def workflow_tests() -> None:
    import yaml
    print("\nfrontend-core-bump.yaml: the guard runs before anything is written")
    root = Path(fcp.__file__).resolve().parent.parent
    wf = yaml.safe_load((root / ".github/workflows/frontend-core-bump.yaml").read_text())
    job = wf["jobs"]["bump"]
    steps = job["steps"]
    by_id = {st.get("id"): st for st in steps if st.get("id")}
    order = [st.get("id") or st.get("name") for st in steps]
    guard, bump, cpr = by_id["guard"], by_id["bump"], by_id["cpr"]
    sweep = next(st for st in steps if "sweep" in str(st.get("run", "")))
    expect("frontend_core_pin.py check" in guard["run"] and '--pin "${CURRENT}"' in guard["run"]
           and '--target "${SHA}"' in guard["run"], "the guard compares the requested commit with the pin on main")
    expect(order.index("guard") < order.index("bump") < order.index("cpr"), f"guard, then rewrite, then PR: {order}")
    expect(bump.get("if") == "steps.guard.outputs.carries == 'true'", "the pin is rewritten only when the commit carries it")
    expect(cpr.get("if") == "steps.bump.outputs.changed == 'true'", "and a pull request opens only for a rewrite")
    expect(cpr["with"].get("add-paths") == ".frontend-core-ref" and cpr["with"].get("path") == "consumer",
           "the pull request commits the pin file alone, from the app's checkout")
    expect("--pin \"${CURRENT}\"" in sweep["run"] and "if" not in sweep and sweep.get("continue-on-error") is True,
           "every run sweeps against main's pin, and a sweep failure never blocks a bump")
    expect(order.index(sweep["name"]) < order.index("cpr"), "the sweep runs before the new pull request opens")
    central = next(st for st in steps if (st.get("with") or {}).get("repository") == "coderaxis/ci-workflows")
    expect(central["with"].get("ref") == "v1" and central["with"].get("path") == "central",
           "the guard comes from this repository at v1, beside the app's checkout")
    expect(job["permissions"] == {"contents": "read"}, "the job's own token reads the app and nothing more")
    # 2026-12-26, the first live run: the read scope (coderaxis-module-reader) has no pull-request
    # permission, so the guard got 403 looking up the pull request that carried web-app's pin.
    reader = by_id["coretoken"]
    expect(reader.get("uses") == "actions/create-github-app-token@v1"
           and reader["with"].get("owner") == "${{ steps.pin.outputs.core_owner }}"
           and reader["with"].get("repositories") == "${{ steps.pin.outputs.core_name }}",
           "frontend-core is read with the release bot, minted for that one repository")
    perms = {k: v for k, v in reader["with"].items() if k.startswith("permission-")}
    expect(perms == {"permission-contents": "read", "permission-pull-requests": "read"},
           f"narrowed to reading commits and pull requests: {perms}")
    expect(guard["env"].get("CORE_TOKEN") == sweep["env"].get("CORE_TOKEN") == "${{ steps.coretoken.outputs.token }}",
           "the guard and the sweep both read frontend-core with it")
    expect(order.index("coretoken") < order.index("guard"), "minted before the guard asks")
    expect(not any("ci-app-token" in str(st.get("uses", "")) for st in steps),
           "no read-scope token: it cannot see the pull requests the guard asks about")
    expect(job.get("concurrency", {}).get("cancel-in-progress") is False, "one run at a time per app, none cancelled")
    on = wf.get("on") or wf.get(True)
    expect(set(on["workflow_call"]["secrets"]) == {"RELEASE_BOT_APP_ID", "RELEASE_BOT_APP_PRIVATE_KEY"},
           "the caller forwards the release-bot App secrets it already holds")


def main() -> int:
    verdict_tests()
    cli_tests()
    sweep_tests()
    workflow_tests()
    print(f"\n{'FAILED' if FAILS else 'passed'}: {FAILS} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
