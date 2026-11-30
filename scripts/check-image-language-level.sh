#!/usr/bin/env bash
# Build this module's packages at the Go language level service images compile at.
#
#   check-image-language-level.sh [LEVEL_FILE]
#
# Run from a Go module root after `go mod download`.
#
# WHY. Every service Dockerfile compiles every package, dependencies included, with
# GOFLAGS=-gcflags=all=-lang=go<level> (templates/Dockerfile.service, GO_LANG_VERSION). The level
# trails the toolchain a library's go.mod names, so a library can use a construct its own
# toolchain accepts, pass every test it has, release, and only then stop each consumer's image
# from building. product-core v0.43.0 did exactly that with `new(expr)`: its CI was green and a
# service's image build failed for hours. No test run finds this, because tests compile at the
# go.mod level. This build does, before the release exists.
#
# THE LEVEL IS DEFINED ONCE, in scripts/go-image-language-level beside this file. The Dockerfile
# standard checker reads the same file and fails any Dockerfile that compiles at another level
# (DS-0019), so what a library is proven against here is what the images are held to there.
# Never write the level into a workflow, a test or a library.
#
# WHAT IS BUILT. `./...` with -gcflags=-lang, which applies to this module's packages only: each
# dependency is held to the level by its own run of this check, and third-party modules are not
# this repository's to fix. Test files are not built, because no image compiles them.
set -euo pipefail

level_file="${1:-$(dirname "${BASH_SOURCE[0]}")/go-image-language-level}"
[[ -r "${level_file}" ]] || { echo "::error::the image language level file ${level_file} is missing"; exit 1; }
level="$(tr -d '[:space:]' < "${level_file}")"
[[ "${level}" =~ ^1\.[0-9]+$ ]] || { echo "::error::${level_file} must hold one Go language version such as 1.25, found '${level}'"; exit 1; }

echo "Building ./... at -lang=go${level}, the level service images compile at."
# GOFLAGS is cleared so nothing inherited changes what is built; CGO is off as it is in the images.
if ! GOWORK=off GOFLAGS= CGO_ENABLED=0 go build -gcflags="-lang=go${level}" ./...; then
  echo "::error::this module does not compile at Go language level ${level}. Service images compile every package, this one included, with -gcflags=all=-lang=go${level}, so releasing it would stop their builds. Rewrite the construct named above in go${level} syntax."
  exit 1
fi
echo "The module compiles at go${level}."
