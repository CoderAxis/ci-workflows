#!/usr/bin/env bash
# Report whether a persistence adapter's test run contains its port contract suite.
#
#   contract-test-report.sh [TAGS]
#
# Run from a Go module root after `go mod download`. TAGS is the build tag list the tests ran
# with, as `go test -tags` takes it.
#
# WHY. The persistence contract testing standard (core-docs
# standards/testing/persistence-contract-testing-standard.md, decision 2) says an adapter's
# contract suite must never silently run nothing. Each adapter's own workflow used to check that;
# the check was not carried over when those workflows became thin callers of service-ci.yaml. An
# adapter whose contract test file is deleted, loses its build tag, or stops importing the suite
# still passes Build and test, because a run with no contract cases has nothing in it to fail.
#
# A REPORT, NOT A GATE. This script exits 0 whatever it finds, and when it cannot find out. It
# prints one line, and for an adapter with no contract test at all a `::warning::` annotation and
# a line in the job summary. Most adapters have no suite yet, so failing here today would fail
# them for work that is tracked on the conformance scorecard, not for a regression. It becomes a
# failure once no adapter is reported.
#
# WHAT IS COUNTED. Only a module whose path ends in `-core-postgres` is an adapter; any other
# module is left alone. In the test files the build selects under TAGS:
#   functions  top-level `func TestContract...(`, the name the standard and its reference
#              implementation use
#   importers  files importing a `.../contracttest/...` package, which is how a suite is
#              consumed whatever the test function is called
# Zero of both is reported. The port owner's published suites (`contracttest/<port>/` in the
# `-core` module this adapter pairs with) are counted too, because "the suite exists and is not
# run" is a wiring fault, while "no suite is published yet" is adoption backlog.
#
# KNOWN LIMIT. This reads what the tagged build compiles in, not what executed: Build and test
# runs `go test` without -v, and changing that command for every repository is a larger risk
# than this report is worth. A contract test that calls t.Skip is therefore not seen. The
# standard closes that side separately: the adapter's TestMain fails when TEST_DATABASE_URL is
# missing, so a compiled-in contract test either runs or fails the job.

tags="${1:-}"

say() { printf 'contract-test-report: %s\n' "$*"; }
summary() {
  [[ -n "${GITHUB_STEP_SUMMARY:-}" ]] || return 0
  printf '%s\n' "$*" >> "${GITHUB_STEP_SUMMARY}" 2>/dev/null || true
}

main() {
  local module
  module="$(GOWORK=off go list -m 2>/dev/null | head -n 1)"
  if [[ -z "${module}" ]]; then
    say "not a Go module, or the module could not be read; nothing reported"
    return 0
  fi
  if [[ "${module}" != *-core-postgres ]]; then
    say "${module} is not a persistence adapter (-core-postgres); nothing to report"
    return 0
  fi

  # -e so that a package go list cannot fully load still yields its file names: this runs after
  # the tests passed, and a report must not turn a loading oddity into a red step.
  local files
  files="$(GOWORK=off go list -e -tags="${tags}" \
    -f '{{$d := .Dir}}{{range .TestGoFiles}}{{$d}}/{{.}}{{"\n"}}{{end}}{{range .XTestGoFiles}}{{$d}}/{{.}}{{"\n"}}{{end}}' \
    ./... 2>/dev/null | sed '/^$/d' | sort -u)"

  local functions=0 importers=0 f n
  while IFS= read -r f; do
    [[ -n "${f}" && -f "${f}" ]] || continue
    n="$(grep -cE '^func TestContract[A-Za-z0-9_]*\(' -- "${f}" 2>/dev/null)"
    functions=$(( functions + ${n:-0} ))
    if grep -qE '^[[:space:]]*(import[[:space:]]+)?([A-Za-z0-9_.]+[[:space:]]+)?"[^"]+/contracttest(/[^"]*)?"' -- "${f}" 2>/dev/null; then
      importers=$(( importers + 1 ))
    fi
  done <<< "${files}"

  # The suites the port owner publishes. "unknown" when the paired core is not a dependency or
  # its source is not in the module cache; that changes the wording, never the outcome.
  local core="${module%-postgres}" core_dir published="unknown" d
  core_dir="$(GOWORK=off go list -m -f '{{.Dir}}' "${core}" 2>/dev/null | head -n 1)"
  if [[ -n "${core_dir}" && -d "${core_dir}" ]]; then
    published=0
    for d in "${core_dir}"/contracttest/*/; do
      [[ -d "${d}" ]] || continue
      if compgen -G "${d}*.go" > /dev/null; then published=$(( published + 1 )); fi
    done
  fi

  say "module=${module} tags=${tags:-<none>} TestContract functions=${functions} test files importing a contracttest suite=${importers} suites published by ${core}=${published}"

  if (( functions > 0 )); then
    summary "Persistence contract tests: ${functions} \`TestContract\` function(s) in the tagged build (suites published by \`${core}\`: ${published})."
    return 0
  fi
  if (( importers > 0 )); then
    say "the suite is run from a test not named TestContract*; the standard's name is TestContract_<Port>"
    summary "Persistence contract tests: ${importers} test file(s) run a \`contracttest\` suite, none from a function named \`TestContract*\` (suites published by \`${core}\`: ${published})."
    return 0
  fi

  local why
  if [[ "${published}" == "unknown" ]]; then
    why="Whether ${core} publishes a contracttest suite could not be read."
  elif (( published > 0 )); then
    why="${core} publishes ${published} contracttest suite(s) and this adapter runs none of them: a wiring gap, not missing work upstream."
  else
    why="${core} publishes no contracttest suite yet, so there is nothing for this adapter to run."
  fi
  echo "::warning title=Persistence contract suite runs zero tests::${module}: the test run (tags: ${tags:-none}) contains no TestContract function and no test importing a contracttest suite. ${why} Report only today; this becomes a failure once no adapter is reported (core-docs standards/testing/persistence-contract-testing-standard.md)."
  summary "**Persistence contract tests: zero.** \`${module}\` has no \`TestContract\` function and no test importing a \`contracttest\` suite in the tagged build. ${why} Report only; not a failure today."
  return 0
}

main || true
exit 0
