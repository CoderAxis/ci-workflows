#!/usr/bin/env bash
# Put the pinned golangci-lint in the directory given, checked against its sha256.
#
# It must be built with a Go at least as new as the fleet's go.mod files name, so raise this pin
# before a Go minor version. Raising it turns no repository red: go-lint-ratchet.py reads both commits
# with the same binary.
set -euo pipefail

VERSION="2.16.0"
SHA256_AMD64="9bb2f6f4a1d527a30f4dbf185efcb6435e86578f3bef62eb0a476467ca15e758"
SHA256_ARM64="528fd13315d32c624407cbd1f8e0193cbb469c3911ff5c998fbc5a40091e1066"

dir="${1:?usage: install-golangci-lint.sh <directory>}"
case "$(uname -m)" in
  x86_64)  arch=amd64; sha="${SHA256_AMD64}" ;;
  aarch64) arch=arm64; sha="${SHA256_ARM64}" ;;
  *) echo "::error::unsupported runner architecture $(uname -m)"; exit 1 ;;
esac
name="golangci-lint-${VERSION}-linux-${arch}"
archive="$(mktemp)"
trap 'rm -f "${archive}"' EXIT
curl -sSfL --retry 3 -o "${archive}" \
  "https://github.com/golangci/golangci-lint/releases/download/v${VERSION}/${name}.tar.gz"
echo "${sha}  ${archive}" | sha256sum -c -
tar -xzf "${archive}" -C "${dir}" --strip-components=1 "${name}/golangci-lint"
