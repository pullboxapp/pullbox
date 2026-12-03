#!/usr/bin/env bash
# Fail before using the temporary CI inventory if its review is no longer current.
set -euo pipefail
export LC_ALL=C
today="$(date -u +%F)"
if [[ ! "$today" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ || "$today" > 2026-12-08 ]]; then
    echo "Container CI exceptions expired. Re-scan without exceptions and review." >&2
    exit 1
fi

bases="$(awk 'toupper($1) == "FROM" {print $2}' docker/Dockerfile | sort -u)"
if [[ "$bases" != $'dhi.io/python:3.14-debian13\ndhi.io/python:3.14-debian13-dev' ]]; then
    echo "Dockerfile base selection changed. Re-scan without exceptions and review." >&2
    exit 1
fi

review_base() {
    local tag="$1" digest="$2" current
    current="$(docker buildx imagetools inspect "$tag" --format '{{.Manifest.Digest}}')"
    if [[ "$current" != "sha256:$digest" ]]; then
        echo "Reviewed base $tag changed. Re-scan without exceptions and review." >&2
        exit 1
    fi
}
review_base dhi.io/python:3.14-debian13 814e5be216d2488f8df21303580f18d05273068841f0de5e1676e215c074ac5d
review_base dhi.io/python:3.14-debian13-dev 7bf1aa8dfe7e482756010c0eb3c343b51fb0d88492c73019d08ee314ed316f0e
