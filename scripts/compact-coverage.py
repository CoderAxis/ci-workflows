#!/usr/bin/env python3
"""Write a Go coverage profile with one line per block.

    compact-coverage.py coverage.out > compact/coverage.out

`go test -coverpkg` writes every block once per test binary, so the profile of a service with 55
test packages names each block 55 times: 194 MB and 1.66 million lines for 30 thousand blocks
(voice-ai-agent-service, 2026-12-27). Every reader adds those lines up again, `go tool cover`
first of all (golang.org/x/tools/cover.ParseProfiles). This adds them up once, the same way, so the
stored copy gives the same figures to the last digit at a fiftieth of the size.

It is for the copy that is STORED. The gate reads the profile the tests wrote, before this runs.
"""
from __future__ import annotations

import sys


def compact(lines) -> list[str]:
    mode = None
    blocks: dict[tuple[str, str], int] = {}
    for number, line in enumerate(lines, 1):
        line = line.rstrip("\n")
        if not line:
            continue
        if line.startswith("mode: "):
            if mode not in (None, line):
                raise ValueError(f"line {number}: {line!r} after {mode!r}")
            mode = line
            continue
        block, statements, count = line.rsplit(" ", 2)
        key = (block, statements)
        # "set" says whether a block ran; "count" and "atomic" how often.
        if mode == "mode: set":
            blocks[key] = blocks.get(key, 0) | int(count)
        else:
            blocks[key] = blocks.get(key, 0) + int(count)
    if mode is None:
        raise ValueError("not a coverage profile: it has no mode line")
    return [mode, *(f"{b} {s} {c}" for (b, s), c in sorted(blocks.items()))]


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    with open(sys.argv[1], encoding="utf-8") as f:
        sys.stdout.write("\n".join(compact(f)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
