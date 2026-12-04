#!/usr/bin/env bash
# One notification-followup edge approval, not a grant for future edge or stable builds.
set -euo pipefail
base="${1:?missing approved notification baseline}"
head="${2:?missing notification-followup merge}"
if [[ ! "$base" =~ ^[0-9a-f]{40}$ || ! "$head" =~ ^[0-9a-f]{40}$ ||
      "$(git rev-parse HEAD)" != "$head" || "$(git rev-parse HEAD^1)" != "$base" ]]; then
    echo "The selected release does not directly follow the approved notification baseline." >&2
    exit 1
fi
git diff --quiet --no-ext-diff --no-renames "$base" "$head" -- . \
    ':(exclude).github/workflows/docker-release.yml' \
    ':(exclude)CHANGELOG.md' \
    ':(exclude)docs/development/DEVELOPMENT_IMAGES.md' \
    ':(exclude)scripts/check_edge_discord_scope.sh' \
    ':(exclude)src/pullbox/edge_discord_notifications.py' \
    ':(exclude)tests/unit/test_development_image_workflow.py' \
    ':(exclude)tests/unit/test_edge_discord_notifications.py' \
    ':(exclude)tests/unit/test_local_security_scan_contracts.py'
