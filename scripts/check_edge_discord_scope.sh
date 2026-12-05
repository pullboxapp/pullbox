#!/usr/bin/env bash
# One notification/Firefox-followup edge, not a grant for future edge or stable builds.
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
    ':(exclude)src/pullbox/services/import_workflow_state.py' \
    ':(exclude)src/pullbox/ui/import_routes.py' \
    ':(exclude)tests/e2e/conftest.py' \
    ':(exclude)tests/e2e/test_live_server_seed.py' \
    ':(exclude)tests/e2e/test_mylar_import_provider_outage.py' \
    ':(exclude)tests/ui/test_import_collection_shell_ui_routes.py' \
    ':(exclude)tests/unit/test_import_workflow_state.py' \
    ':(exclude)tests/unit/test_local_security_scan_contracts.py'
