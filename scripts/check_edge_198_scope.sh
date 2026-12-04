#!/usr/bin/env bash
# The first parent is the qualified application; accept only its release controls.
set -euo pipefail
base="${1:?missing expected application commit}"
head="${2:?missing expected release-controls merge}"
if [[ ! "$base" =~ ^[0-9a-f]{40}$ || ! "$head" =~ ^[0-9a-f]{40}$ ||
      "$(git rev-parse HEAD)" != "$head" || "$(git rev-parse HEAD^1)" != "$base" ]]; then
    echo "The selected release does not directly follow the qualified application commit." >&2
    exit 1
fi
git diff --quiet --no-ext-diff --no-renames "$base" "$head" -- . \
    ':(exclude).github/workflows/docker-release.yml' \
    ':(exclude)docs/development/DEVELOPMENT_IMAGES.md' \
    ':(exclude)scripts/check_edge_197_digest.sh' \
    ':(exclude)scripts/check_edge_198_digest.sh' \
    ':(exclude)scripts/check_edge_198_scope.sh' \
    ':(exclude)tests/fixtures/security/edge-198.grype.yaml' \
    ':(exclude)tests/unit/test_github_actions_security_contracts.py' \
    ':(exclude)tests/unit/test_local_security_scan_contracts.py'
