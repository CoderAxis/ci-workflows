#!/usr/bin/env bash
# Prints the outputs of setup-buildx's first step: `docker-hub`, and `config`, the buildkitd.toml that
# makes a builder pull docker.io through the mirrors this machine's Docker daemon has. BuildKit asks
# the mirrors in order and docker.io itself last, so a mirror that is down costs time, not the build.
#
# HOSTED=true on a GitHub-hosted runner. Its daemon may name a mirror too; Docker Hub is used either way.
set -euo pipefail

mapfile -t mirrors < <(docker info --format '{{range .RegistryConfig.Mirrors}}{{println .}}{{end}}' | sed '/^[[:space:]]*$/d')

if [[ "${HOSTED:-false}" == "true" || ${#mirrors[@]} -gt 0 ]]; then
  echo "docker-hub=true"
else
  echo "docker-hub=false"
fi

echo "config<<BUILDKITD_CONFIG_EOF"
if (( ${#mirrors[@]} > 0 )); then
  hosts=()
  plain_http=()
  for mirror in "${mirrors[@]}"; do
    host="${mirror#*://}"
    host="${host%/}"
    hosts+=("\"${host}\"")
    if [[ "${mirror}" == http://* ]]; then plain_http+=("${host}"); fi
  done
  echo '[registry."docker.io"]'
  (IFS=,; echo "  mirrors = [${hosts[*]}]")
  for host in "${plain_http[@]}"; do
    echo "[registry.\"${host}\"]"
    echo '  http = true'
  done
fi
echo "BUILDKITD_CONFIG_EOF"
