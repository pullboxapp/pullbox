#!/usr/bin/env bash
# Fail before using the temporary CI inventory if its review is no longer current.
set -euo pipefail
export LC_ALL=C
today="$(date -u +%F)"
if [[ ! "$today" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ || "$today" > 2026-11-30 ]]; then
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
review_base dhi.io/python:3.14-debian13 12b99f729cdcf34f78402e3f61b2fe3df63f4099416e8e5212e411631e288151
review_base dhi.io/python:3.14-debian13-dev 4da8a545683aa049dcdf29c373e9eae24448efccee92eac78a8ced38487e2c32
