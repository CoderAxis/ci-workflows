#!/usr/bin/env bash
# Runs an image build (the arguments) and, when it failed because a registry did not hand over an
# image, runs it again after a while: 30 s, 1 min, 2 min, then it is over.
#
# Only for a registry: a build whose own step failed ends at once with that step's status. What failed
# is read from the last line BuildKit writes (`ERROR: failed to ...`), not from the log, where a test
# or a package manager may print "429" about something else. The builder keeps the layers it finished,
# so a repeat starts where the pull failed.
set -uo pipefail

REGISTRY='429 Too Many Requests|toomanyrequests|failed to resolve source metadata|failed to authorize|failed to fetch (anonymous|oauth) token|httpReadSeeker|failed to copy|TLS handshake timeout|i/o timeout|connection reset by peer|unexpected status( code)?( from [A-Z]+ request)?.*: 5[0-9][0-9]'
read -r -a waits <<<"${RETRY_IMAGE_PULL_WAITS-30 60 120}"

log="$(mktemp)"
trap 'rm -f "${log}"' EXIT
try=0
while :; do
  "$@" 2>&1 | tee "${log}"
  status="${PIPESTATUS[0]}"
  (( status == 0 )) && exit 0
  why="$(grep -E '^ERROR: ' "${log}" | tail -n 1)"
  if [[ "${why}" == *"did not complete successfully"* ]] || ! grep -qE "${REGISTRY}" <<<"${why}"; then
    exit "${status}"
  fi
  if (( try >= ${#waits[@]} )); then
    echo "::error::a registry did not hand over an image after $(( try + 1 )) tries: ${why}"
    exit "${status}"
  fi
  echo "::warning::a registry did not hand over an image; trying again in ${waits[try]} s: ${why}"
  sleep "${waits[try]}"
  try=$(( try + 1 ))
done
