"""Submit an authenticated handoff for a verified stable Pullbox release."""

from __future__ import annotations

import argparse
import hmac
import http.client
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

_REPOSITORY = "pullboxapp/pullbox"
_REPOSITORY_ID = 1264638089
_GITHUB_HOST = "api.github.com"
_NOTIFIER_HOST = "notifier-production-a0071f00.up.railway.app"
_SEMVER_COMPONENT = r"(?:0|[1-9][0-9]{0,9})"
_STABLE_TAG = re.compile(rf"v{_SEMVER_COMPONENT}\.{_SEMVER_COMPONENT}\.{_SEMVER_COMPONENT}")
_UTC_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_MAX_CHANGELOG_BYTES = 65_536
_MAX_HANDOFF_BYTES = 256 * 1024
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class HandoffError(ValueError):
    """A stable handoff failed with a diagnostic safe to print in CI."""


def _parse_utc(value: object, label: str) -> datetime:
    if isinstance(value, str) and _UTC_TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(f"{value[:-1]}+00:00")
        except ValueError:
            pass
    raise HandoffError(f"{label} must be a valid UTC timestamp (YYYY-MM-DDTHH:MM:SSZ).")


def _release_section(body: str, start: str, end: str) -> list[str]:
    lines = body.split("\n")
    if lines.count(start) == 1 and lines.count(end) == 1:
        start_index, end_index = lines.index(start), lines.index(end)
        section = lines[start_index + 1 : end_index]
        if start_index < end_index and not any(line.startswith("## ") for line in section):
            return section
    raise HandoffError("GitHub release notes have missing or ambiguous section boundaries.")


def _check_release_notes(body: object, changelog: str, image_digest: str) -> None:
    if not isinstance(body, str):
        raise HandoffError("GitHub returned no valid release notes.")
    curated = _release_section(body, "## What's Changed", "## Commit Details")
    if "\n".join(curated).strip() != changelog:
        raise HandoffError("Published curated notes do not match the workflow changelog.")

    docker = _release_section(body, "## 🐳 Docker Images", "## 🔐 Image Verification")
    digests = [line for line in docker if line.lstrip().startswith("**Digest:**")]
    if digests != [f"**Digest:** `{image_digest}`"]:
        raise HandoffError("Published release notes do not match the workflow image digest.")


def _request_json(
    host: str, path: str, *, method: str, headers: dict[str, str], body: bytes | None = None
) -> tuple[int, object]:
    # Direct HTTPS transport deliberately does not follow redirects or retry submissions.
    connection = http.client.HTTPSConnection(host, timeout=15)
    try:
        connection.request(method, path, body=body, headers=headers)
        with connection.getresponse() as response:
            if response.status not in (200, 202):
                return response.status, None
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                raise HandoffError(f"{host} response exceeded the supported size.")
            return response.status, json.loads(raw)
    except HandoffError:
        raise
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        raise HandoffError(f"Could not read a valid response from {host}.") from None
    finally:
        connection.close()


def submit_stable_release_handoff(
    *,
    tag: str,
    release_id: int,
    commit_sha: str,
    image_digest: str,
    changelog: str,
    github_token: str,
    secret: str,
    cutover_at: str,
) -> str:
    """Return queued, already-queued, or skipped after validating the final GitHub release."""
    if not _STABLE_TAG.fullmatch(tag):
        raise HandoffError("A canonical stable release tag is required.")
    if type(release_id) is not int or not 0 < release_id < 2**63:
        raise HandoffError("A valid GitHub release ID is required.")
    if not re.fullmatch(r"[a-f0-9]{40}", commit_sha):
        raise HandoffError("A canonical release commit SHA is required.")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_digest):
        raise HandoffError("A canonical release image digest is required.")
    changelog = changelog.strip()
    if not changelog or len(changelog.encode("utf-8")) > _MAX_CHANGELOG_BYTES:
        raise HandoffError("A non-empty curated changelog of at most 64 KiB is required.")
    cutover = _parse_utc(cutover_at, "STABLE_RELEASE_CUTOVER_AT")
    if not github_token:
        raise HandoffError("GITHUB_TOKEN is required to verify the canonical release.")

    releases_path = f"/repos/{_REPOSITORY}/releases"
    status, release = _request_json(
        _GITHUB_HOST,
        f"{releases_path}/tags/{tag}",
        method="GET",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {github_token}",
            "User-Agent": "pullbox-stable-release-handoff",
        },
    )
    if status != 200:
        raise HandoffError(f"GitHub could not verify the canonical stable release (HTTP {status}).")
    if (
        not isinstance(release, dict)
        or type(release.get("id")) is not int
        or release["id"] != release_id
        or release.get("url") != f"https://{_GITHUB_HOST}{releases_path}/{release_id}"
        or release.get("html_url") != f"https://github.com/{_REPOSITORY}/releases/tag/{tag}"
        or release.get("tag_name") != tag
        or release.get("draft") is not False
        or release.get("prerelease") is not False
    ):
        raise HandoffError("GitHub did not return the exact published stable release.")

    published_at = release.get("published_at")
    if _parse_utc(published_at, "Release publication time") < cutover:
        return "skipped"
    _check_release_notes(release.get("body"), changelog, image_digest)

    secret_bytes = secret.encode("utf-8")
    if len(secret_bytes) < 32:
        raise HandoffError("STABLE_RELEASE_HANDOFF_SECRET must contain at least 32 UTF-8 bytes.")

    payload = {
        "schema_version": 1,
        "repository_id": _REPOSITORY_ID,
        "repository": _REPOSITORY,
        "tag": tag,
        "release_id": release_id,
        "commit_sha": commit_sha,
        "image_digest": image_digest,
        "changelog": changelog,
        "published_at": published_at,
    }
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > _MAX_HANDOFF_BYTES:
        raise HandoffError("Encoded release handoff exceeded the supported size.")
    signature = hmac.digest(secret_bytes, b"pullbox-stable-handoff-v1\n" + body, "sha256")
    status, receipt = _request_json(
        _NOTIFIER_HOST,
        "/stable-release",
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Pullbox-Signature-256": f"sha256={signature.hex()}",
        },
        body=body,
    )
    expected_status = {202: "queued", 200: "already-queued"}.get(status)
    if (
        expected_status is None
        or not isinstance(receipt, dict)
        or receipt.get("status") != expected_status
        or receipt.get("tag") != tag
    ):
        raise HandoffError(f"Notifier did not confirm a valid stable handoff (HTTP {status}).")
    return expected_status


def main(argv: list[str] | None = None) -> int:
    """Read inputs from the release workflow and send a verified handoff."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--release-id", required=True, type=int)
    parser.add_argument("--commit-sha", required=True)
    parser.add_argument("--image-digest", required=True)
    parser.add_argument("--changelog", required=True, type=Path)
    args = parser.parse_args(argv)

    try:
        changelog = args.changelog.read_bytes().decode("utf-8")
        outcome = submit_stable_release_handoff(
            tag=args.tag,
            release_id=args.release_id,
            commit_sha=args.commit_sha,
            image_digest=args.image_digest,
            changelog=changelog,
            github_token=os.environ.get("GITHUB_TOKEN", ""),
            secret=os.environ.get("STABLE_RELEASE_HANDOFF_SECRET", ""),
            cutover_at=os.environ.get("STABLE_RELEASE_CUTOVER_AT", ""),
        )
    except (OSError, UnicodeError):
        print("Stable handoff failed: could not read valid UTF-8 input.", file=sys.stderr)
        return 1
    except HandoffError as error:
        print(f"Stable handoff failed: {error}", file=sys.stderr)
        return 1

    print(f"Stable handoff: {outcome}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
