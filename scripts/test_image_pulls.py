#!/usr/bin/env python3
"""Self-test for how image builds pull: setup-buildx/docker-hub-mirror.sh and scripts/retry-image-pulls.sh.

Both fail silently. A builder that is not told about the machine's Docker Hub mirror builds all the
same, past the mirror, until the host's address has used up its anonymous pulls. A retry that knows
too few errors is a build that dies on the first 429, and one that knows too many builds a broken
Dockerfile four times.
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
FAILURES: list[str] = []


def expect(ok: bool, what: str, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'} {what}")
    if not ok:
        FAILURES.append(f"{what}: {detail}" if detail else what)


def executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def outputs(mirrors: list[str], hosted: bool) -> tuple[str, str]:
    """The `docker-hub` and `config` outputs for a daemon with these mirrors."""
    with tempfile.TemporaryDirectory() as tmp:
        lines = "".join(f"echo '{m}'\n" for m in mirrors)
        executable(Path(tmp) / "docker", f"#!/bin/sh\n{lines}echo\n")
        out = subprocess.run(
            ["bash", str(REPO / "setup-buildx" / "docker-hub-mirror.sh")],
            env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "HOSTED": str(hosted).lower()},
            capture_output=True, text=True, check=True,
        ).stdout
    first, rest = out.split("\n", 1)
    head, tail = "config<<BUILDKITD_CONFIG_EOF\n", "BUILDKITD_CONFIG_EOF\n"
    assert rest.startswith(head) and rest.endswith(tail), out
    return first, rest[len(head):-len(tail)]


print("where a builder's Docker Hub pulls go:")
expect(outputs([], hosted=True) == ("docker-hub=true", ""), "a hosted runner: Docker Hub, a plain builder")
expect(outputs([], hosted=False) == ("docker-hub=false", ""),
       "a self-hosted runner without a mirror: not Docker Hub, a plain builder")
expect(outputs(["http://192.0.2.1:5000/"], hosted=False) == (
    "docker-hub=true",
    '[registry."docker.io"]\n  mirrors = ["192.0.2.1:5000"]\n[registry."192.0.2.1:5000"]\n  http = true\n'),
    "a mirror over http: Docker Hub, through it", str(outputs(["http://192.0.2.1:5000/"], hosted=False)))
expect(outputs(["https://a.example/", "http://192.0.2.1:5000"], hosted=False) == (
    "docker-hub=true",
    '[registry."docker.io"]\n  mirrors = ["a.example","192.0.2.1:5000"]\n'
    '[registry."192.0.2.1:5000"]\n  http = true\n'),
    "two mirrors, in the daemon's order; only the one over http is marked so")

action = yaml.safe_load((REPO / "setup-buildx" / "action.yaml").read_text(encoding="utf-8"))
buildx = [s for s in action["runs"]["steps"] if str(s.get("uses", "")).startswith("docker/setup-buildx-action@")]
expect(len(buildx) == 1 and buildx[0]["with"] == {"buildkitd-config-inline": "${{ steps.hub.outputs.config }}"},
       "the action gives the builder that configuration", str(buildx))

print("which failures of a build are tried again:")
ERR = "ERROR: failed to solve: "
NODE = "public.ecr.aws/docker/library/node:22-alpine"


def tries(last_lines: list[str], waits: str = "0 0 0") -> tuple[int, int]:
    """How often a build is run whose n-th run ends with the n-th line ("" succeeds), and the last status."""
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        for n, line in enumerate(last_lines):
            (t / f"line{n}").write_text(line, encoding="utf-8")
        executable(t / "build", f"""#!/bin/bash
n=$(cat {t}/n 2>/dev/null || echo 0); echo $((n + 1)) > {t}/n
[ -f {t}/line$n ] || n={len(last_lines) - 1}
line="$(cat {t}/line$n)"
echo "#7 a test that prints 429 Too Many Requests"
[ -z "$line" ] && exit 0
echo "$line" >&2; exit 17
""")
        done = subprocess.run(["bash", str(REPO / "scripts" / "retry-image-pulls.sh"), str(t / "build")],
                              env={**os.environ, "RETRY_IMAGE_PULL_WAITS": waits}, capture_output=True, text=True)
        return int((t / "n").read_text()), done.returncode


LIMIT = f"{ERR}{NODE}: failed to resolve source metadata for {NODE}: unexpected status from HEAD request to " \
        "https://public.ecr.aws/v2/docker/library/node/manifests/22-alpine: 429 Too Many Requests"
expect(tries([""]) == (1, 0), "a build that passes runs once", str(tries([""])))
expect(tries([LIMIT, LIMIT, ""]) == (3, 0), "a pull limit is waited out", str(tries([LIMIT, LIMIT, ""])))
expect(tries([LIMIT]) == (4, 17), "and given up after four tries, with the build's status", str(tries([LIMIT])))
expect(tries([f"{ERR}failed to compute cache key: failed to copy: httpReadSeeker: failed open: "
              "unexpected status code https://registry.example/v2/x: 503 Service Unavailable", ""]) == (2, 0),
       "a layer that did not arrive is fetched again")
expect(tries([f'{ERR}process "/bin/sh -c pnpm run build" did not complete successfully: exit code: 1']) == (1, 17),
       "a step that failed is not run again, whatever its log says")
expect(tries([f'{ERR}process "/bin/sh -c curl https://x # 429 Too Many Requests" did not complete successfully: '
              "exit code: 22"]) == (1, 17), "not even one whose own command names the limit")
expect(tries([f"{ERR}dockerfile parse error on line 3: unknown instruction: FORM"]) == (1, 17),
       "nor a Dockerfile that cannot be read")

if FAILURES:
    print(f"image pulls self-test: {len(FAILURES)} failure(s)")
    for f in FAILURES:
        print(f"  - {f}")
    raise SystemExit(1)
print("image pulls self-test: OK")
