#!/usr/bin/env python3
"""Read controls/release-cascade.yaml: which module releases reach consumers at once, and the
coalescing window for every other one.

  python3 scripts/release_cascade_policy.py --policy controls/release-cascade.yaml --module M

prints `cascade=immediate` or `cascade=coalesced` and `window_hours=N` (GITHUB_OUTPUT lines).

One reader for both callers: module-release.yaml asks it whether a release fans out its own bump
PRs, and cascade_reconcile.py asks it when a consumer's batch is due. Two copies of the rule could
disagree about a module, and the module would then be bumped by neither or by both.

load() is strict: a missing key, a window that is not a positive number, or a module that is not
a full github.com path raises, and test_release_cascade.py loads the real file, so a typo cannot
merge. The CLI is not strict, because its caller is a release: when the file cannot be read it
answers `immediate`, which is the cascade as it was before coalescing, and warns. A release must
never be blocked by the file that only decides how fast its bumps travel.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Policy:
    window_hours: float
    immediate: frozenset[str]

    def is_immediate(self, module: str) -> bool:
        return module.strip().lower() in self.immediate


# What the cascade did before this file existed: every release bumps every consumer at once.
LEGACY = Policy(window_hours=0.0, immediate=frozenset())


def load(path: Path) -> Policy:
    import yaml  # the callers install PyYAML; imported here so `--help` works without it

    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise ValueError(f"{path}: expected a mapping")
    window = doc.get("coalesce_window_hours")
    if isinstance(window, bool) or not isinstance(window, (int, float)) or window <= 0:
        raise ValueError(f"{path}: coalesce_window_hours must be a positive number, got {window!r}")
    mods = doc.get("immediate_modules")
    if not isinstance(mods, list):
        raise ValueError(f"{path}: immediate_modules must be a list (empty is allowed)")
    for m in mods:
        if not isinstance(m, str) or not m.lower().startswith("github.com/") or m.count("/") < 2:
            raise ValueError(f"{path}: immediate_modules entry {m!r} is not a full module path")
    return Policy(window_hours=float(window), immediate=frozenset(m.strip().lower() for m in mods))


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--policy", type=Path, required=True)
    ap.add_argument("--module", required=True, help="the module being released")
    args = ap.parse_args(argv)
    try:
        policy = load(args.policy)
    except Exception as e:  # noqa: BLE001 - any failure falls back to the old cascade, loudly
        print(f"::warning::cannot read {args.policy} ({e}); {args.module} fans out at once, "
              "as every release did before coalescing")
        print("cascade=immediate")
        print("window_hours=0")
        return 0
    print(f"cascade={'immediate' if policy.is_immediate(args.module) else 'coalesced'}")
    print(f"window_hours={policy.window_hours:g}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
