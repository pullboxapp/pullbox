#!/usr/bin/env bash
# Check live bases and optionally emit a reviewed build's digest-pinned Dockerfile.
set -euo pipefail
python3 -m scripts.edge_review_authorization scope
runtime_tag="dhi.io/python:3.14-debian13"
builder_tag="dhi.io/python:3.14-debian13-dev"
bases="$(awk 'toupper($1) == "FROM" { print $2 }' docker/Dockerfile | LC_ALL=C sort -u)"
if [[ "$bases" != "$runtime_tag"$'\n'"$builder_tag" ]]; then
  echo "Unexpected reviewed Dockerfile base selection" >&2
  exit 1
fi
review_base() {
  local tag="$1" digest="$2" current
  current="$(docker buildx imagetools inspect "$tag" --format '{{.Manifest.Digest}}')"
  if [[ "$current" != "$digest" ]]; then
    echo "Reviewed base $tag changed; scan and review a new candidate." >&2
    exit 1
  fi
}
review_base "$runtime_tag" "$REVIEWED_EDGE_RUNTIME_BASE"
review_base "$builder_tag" "$REVIEWED_EDGE_BUILDER_BASE"
if [[ "${1:-}" == "--dockerfile" ]]; then
  # Keep the reviewed digests in every FROM, even if a tag moves during the build.
  awk -v runtime="$runtime_tag" -v builder="$builder_tag" \
    -v runtime_digest="$REVIEWED_EDGE_RUNTIME_BASE" -v builder_digest="$REVIEWED_EDGE_BUILDER_BASE" '
    toupper($1) == "FROM" && $2 == runtime { $2 = $2 "@" runtime_digest }
    toupper($1) == "FROM" && $2 == builder { $2 = $2 "@" builder_digest }
    { print }
  ' docker/Dockerfile
elif [[ "$#" -ne 0 ]]; then
  echo "Expected --dockerfile or no arguments" >&2
  exit 1
fi
