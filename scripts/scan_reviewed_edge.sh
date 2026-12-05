#!/usr/bin/env bash
# Collect fresh immutable image evidence for the reviewed edge-only path.
set -euo pipefail
export LC_ALL=C

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

if [[ "$#" -ne 2 || -z "${2:-}" ]]; then
    fail "Usage: $0 sha256:<reviewed image index> REPORT_DIR"
fi
index_digest="$1"
report_dir="$2"
repository="ghcr.io/pullboxapp/pullbox"
runtime_tag="dhi.io/python:3.14-debian13"
builder_tag="dhi.io/python:3.14-debian13-dev"
[[ "$index_digest" =~ ^sha256:[0-9a-f]{64}$ ]] || fail "Expected an immutable OCI index digest."
python3 -m scripts.edge_review_authorization scope

# Bind the reviewed base names to the actual source as well as the live tags.
bases="$(awk 'toupper($1) == "FROM" {print $2}' docker/Dockerfile | sort -u)"
if [[ "$bases" != "$runtime_tag"$'\n'"$builder_tag" ]]; then
    fail "Dockerfile base selection changed; the reviewed edge scope no longer applies."
fi
check_bases() {
    local runtime builder
    runtime="$(docker buildx imagetools inspect "$runtime_tag" --format '{{.Manifest.Digest}}')"
    builder="$(docker buildx imagetools inspect "$builder_tag" --format '{{.Manifest.Digest}}')"
    if [[ "$runtime" != "$REVIEWED_EDGE_RUNTIME_BASE" || "$builder" != "$REVIEWED_EDGE_BUILDER_BASE" ]]; then
        fail "A reviewed DHI base digest changed; a new review is required."
    fi
}
check_bases

[[ ! -L "$report_dir" ]] || fail "The reviewed edge report directory must not be a symlink."
mkdir -p -- "$report_dir"
shopt -s nullglob dotglob
existing=("$report_dir"/*)
[[ "${#existing[@]}" -eq 0 ]] || fail "The reviewed edge report directory must be empty."
index_json="$report_dir/edge-index.json"
docker buildx imagetools inspect --raw "$repository@$index_digest" > "$index_json"

# Ignore only explicitly marked BuildKit SBOM/provenance records. An extra
# runnable child would otherwise escape the mandatory pair of image scans.
children="$(jq -ec --arg index "$index_digest" '
    def attestation:
        .annotations["vnd.docker.reference.type"] == "attestation-manifest"
        and .platform.os == "unknown" and .platform.architecture == "unknown";
    def platform($arch):
        .platform.os == "linux" and .platform.architecture == $arch
        and (.mediaType == "application/vnd.oci.image.manifest.v1+json"
             or .mediaType == "application/vnd.docker.distribution.manifest.v2+json")
        and (.digest | type == "string" and test("^sha256:[0-9a-f]{64}$"))
        and .digest != $index;
    if .schemaVersion != 2 or .mediaType != "application/vnd.oci.image.index.v1+json"
       or (.manifests | type) != "array" then error("expected an OCI image index") else . end
    | [.manifests[] | select(attestation | not)] as $runnable
    | [$runnable[] | select(platform("amd64")) | .digest] as $amd64
    | [$runnable[] | select(platform("arm64")) | .digest] as $arm64
    | if ($runnable | length) == 2 and ($amd64 | length) == 1 and ($arm64 | length) == 1
         and $amd64[0] != $arm64[0]
      then {amd64: $amd64[0], arm64: $arm64[0]}
      else error("expected one distinct executable image per reviewed platform") end
' "$index_json")"
amd64_digest="$(jq -er '.amd64' <<< "$children")"
arm64_digest="$(jq -er '.arm64' <<< "$children")"

tool_dir="$(mktemp -d)"
trap 'rm -rf -- "$tool_dir"' EXIT
bash scripts/install_ci_tool.sh grype "$tool_dir"
scanner="$tool_dir/grype"
export GRYPE_TIMESTAMP=true GRYPE_DB_CACHE_DIR="$tool_dir/db"
export GRYPE_DB_UPDATE_URL="https://grype.anchore.io/databases"
export GRYPE_DB_VALIDATE_AGE=true GRYPE_DB_VALIDATE_BY_HASH_ON_START=true
export GRYPE_DB_AUTO_UPDATE=true GRYPE_CHECK_FOR_APP_UPDATE=false
"$scanner" db update --config .grype.yaml
export GRYPE_DB_AUTO_UPDATE=false

kev="$report_dir/cisa-kev.json"
curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 2 \
    --connect-timeout 15 --max-time 90 --max-filesize 8388608 --output "$kev" \
    'https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json'

scan_child() {
    local arch="$1" digest="$2" result=0
    "$scanner" "registry:$repository@$digest" --platform "linux/$arch" \
        --config .grype.yaml --fail-on high -o json > "$report_dir/release-$arch.json" || result=$?
    # Grype returns 2 when the blocking cutoff is exceeded. The authorization
    # below may accept only the reviewed exact inventory, never a scanner error.
    if [[ "$result" -ne 0 && "$result" -ne 2 ]]; then
        printf 'Grype scan failed for linux/%s with exit %s.\n' "$arch" "$result" >&2
        exit "$result"
    fi
}
scan_child amd64 "$amd64_digest"
scan_child arm64 "$arm64_digest"

verify_child() {
    local arch="$1" digest="$2"
    python3 -m scripts.edge_review_inventory --scan "$report_dir/release-$arch.json" \
        --kev "$kev" --sha "$GITHUB_SHA" --arch "$arch" --child-digest "$digest" \
        > "$report_dir/inventory-$arch.json"
}
verify_child amd64 "$amd64_digest"
verify_child arm64 "$arm64_digest"
if ! jq -se --arg reviewed "$REVIEWED_EDGE_INVENTORY" \
    'length == 2 and all(.[]; .inventory_sha256 == $reviewed)' \
    "$report_dir/inventory-amd64.json" "$report_dir/inventory-arm64.json" > /dev/null; then
    fail "Both architecture inventories must exactly match the reviewed edge fingerprint."
fi

# A review can expire or a base tag can move while the scans are in flight.
python3 -m scripts.edge_review_authorization scope
check_bases

summary() {
    printf 'Reviewed edge scan passed for OCI index `%s`.\n\n' "$index_digest"
    printf -- '- linux/amd64 `%s`: `release-amd64.json`, `inventory-amd64.json`\n' "$amd64_digest"
    printf -- '- linux/arm64 `%s`: `release-arm64.json`, `inventory-arm64.json`\n' "$arm64_digest"
    printf -- '- Raw OCI index and fresh KEV feed: `edge-index.json`, `cisa-kev.json`\n'
}
summary
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
    summary >> "$GITHUB_STEP_SUMMARY"
fi
