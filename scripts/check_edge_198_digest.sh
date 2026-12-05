#!/usr/bin/env bash
# One public edge approval; this does not authorize future edge or stable tags.
set -euo pipefail
arch="${1:?missing architecture}"
[[ "$arch" == amd64 || "$arch" == arm64 ]] || exit 1
[[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]
[[ "$GITHUB_SHA" =~ ^[0-9a-f]{40}$ ]]
[[ "$GITHUB_REF" == refs/heads/develop && "$GITHUB_EVENT_NAME" == workflow_dispatch ]] || exit 1
echo 'c3dc15697d2e5210ac3d6b82478163a1603f84d8321193dd59a2097ca1a82634  .grype-ci.yaml' | sha256sum -c -
# This checks the approved December 8 deadline and both exact DHI base digests.
bash scripts/check_ci_grype_review.sh
dir="$(mktemp -d)"
trap 'rm -rf "$dir"' EXIT
bash scripts/install_ci_tool.sh grype "$dir"
"$dir/grype" "registry:${GHCR_IMAGE}@${DIGEST}" --platform "linux/$arch" \
    --config .grype-ci.yaml --fail-on high -o json > "$dir/report.json"
jq -e --arg arch "$arch" --arg sha "$GITHUB_SHA" '
    .descriptor.db.status.valid == true and .source.target.os == "linux" and
    .source.target.architecture == $arch and
    .source.target.labels["org.opencontainers.image.revision"] == $sha
' "$dir/report.json" > /dev/null
# Include ignored matches as well: require all and only the same 25 residual
# findings after fixing OpenSSL, a strict subset of the previously reviewed 52,
# including the absence of any fixed version, independent of scanner row order.
jq -c '[(.matches[], .ignoredMatches[]) |
    select(.vulnerability.severity == "High" or .vulnerability.severity == "Critical") |
    [.vulnerability.id,.artifact.type,.artifact.name,.artifact.version,
     .vulnerability.severity,.vulnerability.fix.state,(.vulnerability.fix.versions|sort)]] | unique' \
    "$dir/report.json" > "$dir/inventory"
echo "579af5b0537a01dac3db130353d28c25f65513ab6b09facd0a665478ed24cbea  $dir/inventory" | sha256sum -c -
echo "PR 205 patched edge inventory verified: linux/$arch $DIGEST"
