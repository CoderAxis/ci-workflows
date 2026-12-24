#!/usr/bin/env python3
"""Precision/recall self-check for the topic-literal rule in event-compliance.sh.

For a DK or Hybrid repository with a direct Kafka producer, the gate reads every non-test Go
string literal that starts "inboxxhq." as a Kafka topic and fails on one the repository did not
declare in ALLOWED_TOPICS. The rule is lexical, so the company's own DNS name looks exactly like a
topic: on 2026-12-11 org-service failed it on "inboxxhq.com", the default of an email-domain
setting. The script now sets that literal aside, matched whole.

Both directions are held here, because each fix for one costs the other:

PRECISION. "inboxxhq.com" in a DK or Hybrid repository is not reported, and the run says it was
set aside rather than dropping it silently.

RECALL. Every topic the platform uses today still fails when it is undeclared. The obvious ways
to exempt a domain name lose real topics: a "known TLD" rule would drop inboxxhq.org.events and
inboxxhq.dev.<service>.outbox.cdc (whose second label is a TLD), a "two labels" rule would drop
inboxxhq.presence, and an "ends in a TLD" rule would drop inboxxhq.events. So the list below is
every topic in use, and the near-misses that a looser rule would let through are pinned too.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "event-compliance.sh"

# The company's registered DNS name: the apex of every public zone in the infra repository
# (dev., staging., preprod., and prod's own zone is the apex itself).
DNS_NAME = "inboxxhq.com"

# The implicit allowance: the canonical outbox bus is allowed for every DK/Hybrid repository.
IMPLICIT = "inboxxhq.events"

# Every topic in use on 2026-12-11, from two sources:
#   - platform-shared-go messaging/kafka/topics.go (OutboxTopic, SecurityAuditTopic,
#     MediaLifecycleTopic, ChatMessageTopic, VoiceCallTopic, PresenceTopic), and
#   - every "inboxxhq.*" string literal in the fleet's non-test Go source, plus the raw CDC
#     stream shape inboxxhq.<env>.<service>.outbox.cdc that topics.go documents.
# OutboxTopic is IMPLICIT above; every other one must fail the gate when it is undeclared.
TOPICS = [
    "inboxxhq.security.audit",
    "inboxxhq.media.lifecycle",
    "inboxxhq.chat.messages",
    "inboxxhq.voice.calls",
    "inboxxhq.presence",
    "inboxxhq.realtime.events",
    "inboxxhq.events.dlq",
    "inboxxhq.auth.events",
    "inboxxhq.chat.events",
    "inboxxhq.org.events",
    "inboxxhq.voice.call.incoming",
    "inboxxhq.voice.call.ended",
    "inboxxhq.voice.call.transfer",
    "inboxxhq.voice.call.recording",
    "inboxxhq.voice.call.transcription",
    "inboxxhq.voice.call.status.changed",
    "inboxxhq.voice.call.admin.unavailable",
    "inboxxhq.dev.order.outbox.cdc",
    "inboxxhq.staging.auth.outbox.cdc",
    "inboxxhq.prod.org.outbox.cdc",
]

# Literals a looser exemption would wrongly let through. Each is not the DNS name, so each is
# still a topic to this gate.
NEAR_MISSES = [
    "inboxxhq.com.events",  # the DNS name as a prefix
    "inboxxhq.co",  # a different TLD, not a domain we hold
    "inboxxhq.io",  # used as a Kubernetes label prefix, never as a bare literal
    "inboxxhq.dev",  # an environment label, the start of dev's CDC stream names
]

PRODUCER = """package app

import (
\t"github.com/IBM/sarama"
\t_ "github.com/coderaxis/platform-shared-go/messaging/kafka"
)

func New() { _, _ = sarama.NewSyncProducer(nil, nil) }
"""

DECLARED = "inboxxhq.chat.messages"
OTHER_DECLARED = "inboxxhq.presence"

FAILURES: list[str] = []


def literals_file(*values: str) -> str:
    body = "".join(f'\t"{v}",\n' for v in values)
    return f"package app\n\nvar names = []string{{\n{body}}}\n"


def run(role: str, allowed: str, files: dict[str, str]) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for rel, body in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if k not in ("ROLE", "ALLOWED_TOPICS")}
        env.update(ROLE=role, ALLOWED_TOPICS=allowed)
        proc = subprocess.run(["bash", str(SCRIPT)], cwd=root, env=env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
        return proc.returncode, proc.stdout


def reported(out: str) -> set[str]:
    """The literals the gate listed as undeclared topics (one per line, four-space indent)."""
    lines = out.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if "NOT in the declared ALLOWED_TOPICS" in line)
    except StopIteration:
        return set()
    found: set[str] = set()
    for line in lines[start + 1:]:
        if not line.startswith("    "):
            break
        found.add(line.strip())
    return found


def expect(ok: bool, message: str, out: str = "") -> None:
    if not ok:
        FAILURES.append(f"{message}\n{out}" if out else message)


def test_dns_name_is_not_a_topic() -> None:
    for role in ("DK", "Hybrid"):
        # The org-service shape: a declared topic, and the domain as a setting default.
        rc, out = run(role, DECLARED, {
            "producer.go": PRODUCER,
            "config.go": literals_file(DECLARED, DNS_NAME),
        })
        expect(rc == 0, f"{role}: {DNS_NAME} beside a declared topic must pass, got exit {rc}", out)
        expect("::error::" not in out, f"{role}: {DNS_NAME} must raise no error", out)
        expect(f"not topics (the company's DNS name, matched whole): {DNS_NAME}" in out,
               f"{role}: the run must say it set {DNS_NAME} aside", out)


def test_dns_name_does_not_hide_a_topic_beside_it() -> None:
    rc, out = run("Hybrid", DECLARED, {
        "producer.go": PRODUCER,
        "config.go": literals_file(DNS_NAME, "inboxxhq.voice.calls"),
    })
    expect(rc == 1, f"an undeclared topic beside {DNS_NAME} must still fail, got exit {rc}", out)
    expect(reported(out) == {"inboxxhq.voice.calls"},
           f"exactly the undeclared topic must be listed, got {sorted(reported(out))}", out)


def test_every_topic_in_use_still_fails_undeclared() -> None:
    for topic in TOPICS:
        allowed = OTHER_DECLARED if topic != OTHER_DECLARED else DECLARED
        rc, out = run("Hybrid", allowed, {"producer.go": PRODUCER, "t.go": literals_file(topic)})
        expect(rc == 1, f"undeclared topic {topic} must fail, got exit {rc}", out)
        expect(reported(out) == {topic}, f"{topic} must be listed, got {sorted(reported(out))}", out)


def test_every_topic_in_use_passes_declared() -> None:
    rc, out = run("Hybrid", ",".join(TOPICS), {
        "producer.go": PRODUCER,
        "t.go": literals_file(*TOPICS, IMPLICIT, DNS_NAME),
    })
    expect(rc == 0, f"every topic declared (plus {IMPLICIT} and {DNS_NAME}) must pass, got exit {rc}",
           out)


def test_near_misses_are_still_topics() -> None:
    for literal in NEAR_MISSES:
        rc, out = run("DK", DECLARED, {"producer.go": PRODUCER, "t.go": literals_file(literal)})
        expect(rc == 1, f"{literal!r} is not the DNS name and must still fail undeclared, got {rc}",
               out)
        expect(reported(out) == {literal}, f"{literal!r} must be listed, got {sorted(reported(out))}",
               out)


def test_fixture_matches_the_script() -> None:
    # The cases above build literals with this prefix; if the script's pattern moved away from it,
    # every recall case would pass for the wrong reason (nothing matched, nothing reported) while
    # the precision case still passed. Fail loudly instead.
    text = SCRIPT.read_text(encoding="utf-8")
    expect("grep_go -oE '\"inboxxhq\\.[a-z0-9_.]+\"'" in text,
           "event-compliance.sh no longer reads literals with the pattern this test was built for")
    expect(f"company_dns_names='{DNS_NAME}'" in text,
           f"event-compliance.sh no longer names {DNS_NAME} as the set-aside DNS name")


def main() -> int:
    tests = [
        test_fixture_matches_the_script,
        test_dns_name_is_not_a_topic,
        test_dns_name_does_not_hide_a_topic_beside_it,
        test_every_topic_in_use_still_fails_undeclared,
        test_every_topic_in_use_passes_declared,
        test_near_misses_are_still_topics,
    ]
    for test in tests:
        test()
    if FAILURES:
        print(f"event topic literals: {len(FAILURES)} failure(s)")
        for failure in FAILURES:
            print(f"  - {failure}")
        return 1
    print(f"event topic literals: OK - {DNS_NAME} is set aside; all {len(TOPICS)} topics in use and "
          f"{len(NEAR_MISSES)} near-misses still fail undeclared.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
