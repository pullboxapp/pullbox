#!/usr/bin/env bash
# One reviewed follow-up: CI controls plus the approved narrow DHI security overlay.
# Application code, Python dependencies and changelog stay unchanged.
set -euo pipefail
base="${1:?missing approved application baseline}"
head="${2:?missing controls merge}"
parent="${3:-$base}"
if [[ ! "$base" =~ ^[0-9a-f]{40}$ || ! "$head" =~ ^[0-9a-f]{40}$ ||
      ! "$parent" =~ ^[0-9a-f]{40}$ ||
      "$(git rev-parse HEAD)" != "$head" || "$(git rev-parse HEAD^1)" != "$parent" ]]; then
    echo "The selected release does not directly follow the expected approved parent." >&2
    exit 1
fi
# Always compare the whole change against the original application baseline,
# including when a narrow repair follows the already-approved controls merge.
git diff --quiet --no-ext-diff --no-renames "$base" "$head" -- . \
    ':(exclude).grype-ci.yaml' \
    ':(exclude).grype.yaml' \
    ':(exclude).github/scripts/validate-development-image.py' \
    ':(exclude).github/e2e-groups.json' \
    ':(exclude).github/workflows/ci.yml' \
    ':(exclude).github/workflows/docker-release-benchmark.yml' \
    ':(exclude).github/workflows/docker-release.yml' \
    ':(exclude).github/workflows/docker-validate.yml' \
    ':(exclude).github/workflows/security.yml' \
    ':(exclude)docs/development/DEVELOPMENT_IMAGES.md' \
    ':(exclude)docs/development/GIT_WORKFLOW.md' \
    ':(exclude)docs/development/INFRASTRUCTURE.md' \
    ':(exclude)docs/development/SECURITY_STANDARDS.md' \
    ':(exclude)docker/Dockerfile' \
    ':(exclude)scripts/check_edge_198_digest.sh' \
    ':(exclude)scripts/check_edge_discord_scope.sh' \
    ':(exclude)scripts/e2e_groups.py' \
    ':(exclude)scripts/stage_runtime_openssl.py' \
    ':(exclude)scripts/verify_container_security_runtime.py' \
    ':(exclude)scripts/wait_container_ready.py' \
    ':(exclude)tests/e2e/test_native_orphan_recovery.py' \
    ':(exclude)tests/fixtures/security/edge-205.grype.yaml' \
    ':(exclude)tests/unit/test_container_readiness.py' \
    ':(exclude)tests/unit/test_docker_security_contracts.py' \
    ':(exclude)tests/unit/test_stage_runtime_openssl.py' \
    ':(exclude)tests/unit/test_verify_container_security_runtime.py' \
    ':(exclude)tests/unit/test_development_image_workflow.py' \
    ':(exclude)tests/unit/test_ci_scheduling.py' \
    ':(exclude)tests/unit/test_e2e_groups.py' \
    ':(exclude)tests/unit/test_github_actions_security_contracts.py' \
    ':(exclude)tests/unit/test_local_security_scan_contracts.py'
