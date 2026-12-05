#!/usr/bin/env bash
# A successful job on an auto-created environment is not an approval.
set -euo pipefail
environment="${1:?edge review environment required}"
case "$environment" in
  edge-release-staging|edge-release-promotion) ;;
  *) echo "Unexpected edge review environment" >&2; exit 1 ;;
esac
python3 -m scripts.edge_review_authorization scope
if [[ "$(gh api "repos/$GITHUB_REPOSITORY/git/ref/heads/develop" --jq '.object.sha')" != "$GITHUB_SHA" ]]; then
  echo "Develop advanced after this edge review was requested." >&2
  exit 1
fi
review_dir="$(mktemp -d)"
trap 'rm -rf "$review_dir"' EXIT
gh api "repos/$GITHUB_REPOSITORY/environments/$environment" > "$review_dir/configuration.json"
gh api "repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID/approvals" > "$review_dir/approvals.json"
python3 -m scripts.edge_review_authorization approval --environment "$environment" \
  --configuration "$review_dir/configuration.json" --reviews "$review_dir/approvals.json"
