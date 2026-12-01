#!/usr/bin/env python3
"""Self-test for scripts/event-compliance.sh.

Two halves.

THE VERDICTS. The script is run against small synthetic repositories, one per
rule, and the exit code and the annotation it prints are asserted. Every caller
in the fleet runs this script, so a role whose verdict flips is a fleet-wide
event in either direction; these cases pin each role's outcome so that an edit
to the script's prose (its messages name the governing documents) cannot change
what it decides.

THE REFERENCES. A message that sends an engineer to a document that does not
exist is worse than no reference. The policy document this gate once named was
removed; nothing in this repository may name it again.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "event-compliance.sh"

FAILURES: list[str] = []

# The topic check is lexical: it reads string literals that begin with the prefix written into
# the script's own pattern. Taken from the script so the cases follow it.
_PREFIX = re.search(r"""grep_go -oE '"([a-z0-9]+)\\.""", SCRIPT.read_text(encoding="utf-8"))
assert _PREFIX, "event-compliance.sh no longer has a topic-literal pattern to read the prefix from"
STREAM = f"{_PREFIX.group(1)}.chat.messages"
UNDECLARED = f"{_PREFIX.group(1)}.other"

PRODUCER = """package app

import "github.com/IBM/sarama"

func New() { _, _ = sarama.NewSyncProducer(nil, nil) }
"""
PRODUCER_CANONICAL = PRODUCER + """
import _ "github.com/coderaxis/platform-shared-go/messaging/kafka"
"""
TOPIC = f"""package app

const stream = "{STREAM}"
"""
OUTBOX_HAND_ROLLED = """package app

func Save(q Queries) { q.InsertOrderOutboxEvent(nil) }
"""
OUTBOX_SHARED = OUTBOX_HAND_ROLLED + """
import _ "github.com/coderaxis/platform-shared-go/outbox"
"""
RAW_CONSUMER = """package app

import "github.com/IBM/sarama"

func Run() { _, _ = sarama.NewConsumerGroup(nil, "g", nil) }
"""
PLAIN = "package app\n"

# name, role, allowed topics, files, exit code, text that must appear, text that must not
CASES = [
    ("P clean", "P", "", {"a.go": PLAIN}, 0, ["role=P: no direct producer found"], ["::error::"]),
    ("P with a direct producer", "P", "", {"a.go": PRODUCER}, 1,
     ["::error::role=P services must publish domain events EXCLUSIVELY"], []),
    ("H with a direct producer", "H", "", {"a.go": PRODUCER}, 1,
     ["::error::role=H services must publish domain events EXCLUSIVELY"], []),
    ("a producer in a test file is not the repo's runtime", "P", "", {"a_test.go": PRODUCER}, 0,
     ["role=P: no direct producer found"], ["::error::"]),
    ("a producer in the central checkout is not the caller's", "P", "",
     {"a.go": PLAIN, ".coderaxis-ci/fixtures/x/a.go": PRODUCER}, 0, [], ["::error::"]),
    ("DK with no producer", "DK", "", {"a.go": PLAIN}, 0,
     ["role=DK: no direct producer found in this repo"], ["::error::"]),
    ("DK producer without the allowlist", "DK", "", {"a.go": PRODUCER_CANONICAL}, 1,
     ["::error::role=DK requires ALLOWED_TOPICS to be set"], []),
    ("DK producer, declared topic", "DK", STREAM,
     {"a.go": PRODUCER_CANONICAL, "t.go": TOPIC}, 0, [], ["::error::", "::warning::"]),
    ("DK producer, undeclared topic", "DK", UNDECLARED,
     {"a.go": PRODUCER_CANONICAL, "t.go": TOPIC}, 1,
     ["NOT in the declared ALLOWED_TOPICS", f"    {STREAM}"], []),
    ("DK producer without the canonical envelope is advice", "DK", STREAM,
     {"a.go": PRODUCER, "t.go": TOPIC}, 0,
     ["::warning::role=DK direct-Kafka producer(s) found"], ["::error::"]),
    ("Hybrid producer, declared topic", "Hybrid", STREAM,
     {"a.go": PRODUCER_CANONICAL, "t.go": TOPIC}, 0, [], ["::error::"]),
    ("E with a producer is noted, not failed", "E", "", {"a.go": PRODUCER}, 0,
     ["role=E: no producer restriction enforced"], ["::error::"]),
    ("Bridge with a producer is noted, not failed", "Bridge", "", {"a.go": PRODUCER}, 0,
     ["role=Bridge: no producer restriction enforced"], ["::error::"]),
    ("an unknown role fails", "Q", "", {"a.go": PLAIN}, 1, ["::error::unknown ROLE=Q"], []),
    ("a hand-rolled outbox insert fails for every role", "E", "", {"a.go": OUTBOX_HAND_ROLLED}, 1,
     ["::error::this repo constructs/inserts an outbox row via a hand-rolled call site"], []),
    ("an outbox insert through the shared library passes", "P", "", {"a.go": OUTBOX_SHARED}, 0,
     ["outbox write-path references the canonical shared library"], ["::error::"]),
    ("a generated outbox query is not a call site", "P", "",
     {"internal/db/q.sql.go": OUTBOX_HAND_ROLLED}, 0, ["no local outbox-row-insert call site found"],
     ["::error::"]),
    ("a raw consumer group is advice", "P", "", {"a.go": RAW_CONSUMER}, 0,
     ["::warning::this repo constructs a raw sarama.NewConsumerGroup consumer"], ["::error::"]),
]


def expect(condition: bool, message: str) -> None:
    if not condition:
        FAILURES.append(message)


def run_case(root: Path, role: str, topics: str, files: dict[str, str]) -> tuple[int, str]:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("ROLE", "ALLOWED_TOPICS")}
    env["ROLE"] = role
    if topics:
        env["ALLOWED_TOPICS"] = topics
    proc = subprocess.run(["bash", str(SCRIPT)], cwd=root, env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    return proc.returncode, proc.stdout


def test_verdicts() -> None:
    for name, role, topics, files, want_rc, present, absent in CASES:
        with tempfile.TemporaryDirectory() as tmp:
            rc, out = run_case(Path(tmp), role, topics, files)
        expect(rc == want_rc, f"{name}: exit {rc}, expected {want_rc}\n{out}")
        for text in present:
            expect(text in out, f"{name}: output lacks {text!r}\n{out}")
        for text in absent:
            expect(text not in out, f"{name}: output has {text!r}\n{out}")


def test_role_is_required() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        env = {k: v for k, v in os.environ.items() if k != "ROLE"}
        proc = subprocess.run(["bash", str(SCRIPT)], cwd=tmp, env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    expect(proc.returncode != 0, "a run with no ROLE must fail")
    expect("ROLE must be set" in proc.stdout, f"a run with no ROLE must say so\n{proc.stdout}")


def test_no_reference_to_the_removed_policy_document() -> None:
    # Spelled in two halves so this file is not itself a hit.
    removed = "ENTERPRISE_NOTIFICATION" + "_PATTERN"
    tracked = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], text=True,
                             stdout=subprocess.PIPE, check=True).stdout.split("\0")
    for rel in filter(None, tracked):
        path = REPO / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        expect(removed not in text, f"{rel} names {removed}.md, a document that no longer exists")


def test_messages_name_the_governing_documents() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    for doc in ("standards/events/event-standards.md",
                "standards/messaging/messaging-standards.md",
                "architecture/messaging/OUTBOX_PATTERN.md",
                "catalog/schema/service.schema.json"):
        expect(doc in text, f"event-compliance.sh no longer names core-docs {doc}")


def main() -> int:
    tests = [test_verdicts, test_role_is_required,
             test_no_reference_to_the_removed_policy_document,
             test_messages_name_the_governing_documents]
    for test in tests:
        test()
    if FAILURES:
        print(f"event-compliance self-test: {len(FAILURES)} failure(s)")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print(f"event-compliance self-test: OK ({len(CASES)} verdict case(s), {len(tests)} test(s)) - "
          "every role's verdict is pinned, and no file names the removed policy document.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
