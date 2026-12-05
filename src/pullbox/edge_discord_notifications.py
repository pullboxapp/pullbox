"""Announce successfully published development images in Discord."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

if TYPE_CHECKING:
    from collections.abc import Iterator

_REPOSITORY = "pullboxapp/pullbox"
_REPO_URL = f"https://github.com/{_REPOSITORY}"
_API_ROOT = f"repos/{_REPOSITORY}"
_SHA = re.compile(r"[0-9a-f]{40}")
_DELIVERY_ENVIRONMENT = "pullbox-discord-edge"
_DELIVERY_TASK = "pullbox-discord-edge-announcements"


@dataclass(frozen=True)
class EdgeBuild:
    """Immutable identity supplied by the successful image-promotion jobs."""

    version: str
    sha: str
    tag: str
    digest: str
    run_id: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"\d+\.\d+\.\d+-dev", self.version):
            raise ValueError("Edge announcements require a -dev application version.")
        if not _SHA.fullmatch(self.sha) or self.run_id < 1:
            raise ValueError("An exact source SHA and workflow run ID are required.")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.digest):
            raise ValueError("An exact published image digest is required.")
        if not re.fullmatch(rf"sha-{self.sha}-run-{self.run_id}-[1-9]\d*", self.tag):
            raise ValueError("The edge build tag must match its source and publishing run.")


def unreleased_changes(current: str, previous: str) -> str:
    """Keep whole new or edited notes, ignoring wrapping-only and ordering changes."""
    old_entries = {(category, " ".join(entry.split())) for category, entry in _entries(previous)}
    changes: dict[str, list[str]] = {}
    for category, entry in _entries(current):
        if (category, " ".join(entry.split())) not in old_entries:
            changes.setdefault(category, []).append(entry)
    return "\n\n".join(
        f"{category}\n\n" + "\n\n".join(entries) if category else "\n\n".join(entries)
        for category, entries in changes.items()
    )


def _entries(markdown: str) -> Iterator[tuple[str, str]]:
    heading = re.search(r"(?m)^## \[?Unreleased\]?\s*$", markdown)
    if heading is None:
        raise ValueError("CHANGELOG.md must contain an Unreleased section.")
    section = re.split(r"(?m)^## ", markdown[heading.end() :], maxsplit=1)[0]
    category = ""
    entry: list[str] = []
    for line in section.splitlines():
        if line.startswith("### ") or line.startswith("- "):
            if text := "\n".join(entry).strip():
                yield category, text
            entry = []
            if line.startswith("### "):
                category = line.strip()
                continue
        entry.append(line)
    if text := "\n".join(entry).strip():
        yield category, text


def edge_payloads(
    build: EdgeBuild, notes: str, previous_sha: str, *, full_changelog: bool = False
) -> list[dict[str, Any]]:
    """Format all notes into bounded embeds, allowing one deliberate @here mention."""
    if not _SHA.fullmatch(previous_sha):
        raise ValueError("The edge changelog baseline must be an exact commit.")
    notes = re.sub(
        r"(?P<prefix>!?\[[^\]]*\]\()(?P<path>[^)\s]+)(?P<suffix>\))",
        lambda match: (
            match[0]
            if urlsplit(match["path"]).scheme or match["path"].startswith("#")
            else (
                f"{match['prefix']}{_REPO_URL}/blob/{build.sha}/"
                f"{match['path'].lstrip('/')}{match['suffix']}"
            )
        ),
        notes,
    )
    if not notes.strip():
        notes = (
            "No curated entries in the current Unreleased section."
            if full_changelog
            else "No curated changelog entries changed since the previous edge publish."
        )
    changelog_url = f"{_REPO_URL}/blob/{build.sha}/CHANGELOG.md#unreleased"
    scope = (
        "**Changelog:** Full current Unreleased changelog"
        if full_changelog
        else f"**Changes since:** [{previous_sha[:7]}]"
        f"({_REPO_URL}/compare/{previous_sha}...{build.sha})"
    )
    description = (
        "Development preview for testing.\n\n"
        f"**Build:** [{build.tag}]({_REPO_URL}/actions/runs/{build.run_id})\n"
        f"**Source:** [{build.sha[:7]}]({_REPO_URL}/commit/{build.sha})\n"
        f"**Image:** `ghcr.io/{_REPOSITORY}:edge`\n"
        f"**Digest:** `{build.digest}`\n"
        f"{scope}\n\n{notes}"
    )
    chunks = _split_description(description)
    payloads: list[dict[str, Any]] = []
    for index, chunk in enumerate(chunks):
        payload: dict[str, Any] = {
            "allowed_mentions": {"parse": ["everyone"] if index == 0 else []},
            "embeds": [
                {
                    "title": f"Pullbox Edge / Preview: v{build.version}",
                    "description": chunk,
                    "url": changelog_url,
                    "color": 0xF07A2C,
                    "footer": {"text": f"Edge {build.sha[:7]} | Part {index + 1}/{len(chunks)}"},
                }
            ],
        }
        if index == 0:
            payload["content"] = "@here A new Pullbox edge build is available."
        else:
            payload["flags"] = 4096  # Continuations should not send additional push notifications.
        payloads.append(payload)
    return payloads


def _split_description(text: str) -> list[str]:
    chunks: list[str] = []
    while text:
        end = min(len(text), 4096)
        while len(text[:end].encode("utf-16-le")) // 2 > 4096:
            end -= 1
        if end < len(text):
            boundary = text.rfind("\n\n", 0, end)
            if boundary < 1:
                boundary = text.rfind("\n", 0, end)
            if boundary > 0:
                end = boundary
        chunks.append(text[:end].strip())
        text = text[end:].strip()
    return chunks


def previous_edge_sha(run_id: int) -> str | None:
    """Find the previous successful edge run, including beyond the first API page."""
    endpoint = (
        f"{_API_ROOT}/actions/workflows/docker-release.yml/runs"
        "?event=workflow_dispatch&branch=develop"
    )
    for run in _pages(endpoint, key="workflow_runs"):
        if (
            run["id"] < run_id
            and run.get("event") == "workflow_dispatch"
            and run.get("head_branch") == "develop"
            and run.get("status") == "completed"
            and run.get("conclusion") == "success"
        ):
            sha = str(run["head_sha"])
            if not _SHA.fullmatch(sha):
                raise ValueError("Previous edge publication returned an invalid source SHA.")
            return sha
    return None


def github_request(method: str, endpoint: str, payload: dict[str, Any] | None = None) -> Any:
    """Use the runner's GitHub CLI without putting credentials in command arguments."""
    command = ["gh", "api", "--method", method, endpoint]
    if payload is not None:
        command += ["--input", "-"]
    try:
        result = subprocess.run(
            command,
            input=json.dumps(payload) if payload is not None else None,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        return json.loads(result.stdout)
    except (subprocess.SubprocessError, json.JSONDecodeError) as error:
        raise RuntimeError("GitHub edge announcement request failed.") from error


def _pages(endpoint: str, *, key: str | None = None) -> Iterator[dict[str, Any]]:
    separator = "&" if "?" in endpoint else "?"
    page = 1
    while True:
        response = github_request("GET", f"{endpoint}{separator}per_page=100&page={page}")
        items = response[key] if key else response
        if not isinstance(items, list):
            raise ValueError("GitHub returned invalid edge announcement evidence.")
        yield from items
        if len(items) < 100:
            break
        page += 1


def post_webhook(webhook_url: str, payload: dict[str, Any]) -> str:
    """Wait for Discord confirmation without logging the secret-bearing webhook URL."""
    url = urlsplit(webhook_url)
    if (
        url.scheme != "https"
        or url.netloc != "discord.com"
        or not re.fullmatch(r"/api(?:/v\d+)?/webhooks/\d+/[A-Za-z0-9_-]+", url.path)
    ):
        raise ValueError("A Discord announcements webhook is required.")
    query = dict(parse_qsl(url.query))
    query["wait"] = "true"
    request = Request(
        urlunsplit(url._replace(query=urlencode(query))),
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"PullboxReleaseNotifications ({_REPO_URL}, 1)",
        },
    )
    for attempt in range(3):
        try:
            # Only the validated HTTPS Discord webhook above can reach this call.
            with urlopen(request, timeout=30) as response:  # nosec B310
                message = json.load(response)
            break
        except HTTPError as error:
            try:
                if error.code != 429 or attempt == 2:
                    raise RuntimeError(
                        "Discord delivery is unconfirmed; review it before retrying."
                    ) from None
                retry_after = error.headers.get("Retry-After")
                if retry_after is None:
                    retry_after = json.loads(error.read(4096)).get("retry_after")
                delay = float(retry_after)
                if not 0 <= delay <= 60:
                    raise ValueError("Unsupported retry delay")
            except (ValueError, TypeError, AttributeError):
                raise RuntimeError("Discord rate limit requires delivery review.") from None
            finally:
                error.close()
            # A 429 explicitly rejected the send. Other failures may have delivered it.
            time.sleep(delay)
        except (URLError, TimeoutError, json.JSONDecodeError):
            raise RuntimeError(
                "Discord delivery is unconfirmed; review it before retrying."
            ) from None
    message_id = message.get("id") if isinstance(message, dict) else None
    if not isinstance(message_id, str) or not message_id.isdecimal():
        raise RuntimeError("Discord returned no message ID; review delivery before retrying.")
    if payload.get("content", "").startswith("@here ") and (
        message.get("content") != payload["content"] or message.get("mention_everyone") is not True
    ):
        raise RuntimeError(
            "Discord did not confirm the @here mention; review delivery before retrying."
        )
    return message_id


def deliver(build: EdgeBuild, payloads: list[dict[str, Any]], webhook_url: str) -> int:
    """Reserve each message before sending and skip confirmed parts on a retry."""
    endpoint = f"{_API_ROOT}/deployments?environment={_DELIVERY_ENVIRONMENT}&task={_DELIVERY_TASK}"
    deployments = list(_pages(endpoint))
    sent = 0
    for index, payload in enumerate(payloads, 1):
        identity = {
            "build_tag": build.tag,
            "digest": build.digest,
            "part": index,
            "total": len(payloads),
            "payload_sha256": hashlib.sha256(
                json.dumps(payload, sort_keys=True).encode()
            ).hexdigest(),
        }
        prior = next((item for item in deployments if _same_part(item, build.tag, index)), None)
        if prior is not None:
            evidence = prior["payload"]
            if isinstance(evidence, str):
                evidence = json.loads(evidence)
            statuses = github_request(
                "GET", f"{_API_ROOT}/deployments/{prior['id']}/statuses?per_page=1"
            )
            if evidence == identity and statuses and statuses[0]["state"] == "success":
                continue
            raise RuntimeError(
                "An edge announcement is already reserved; review it before retrying."
            )
        deployment = github_request(
            "POST",
            f"{_API_ROOT}/deployments",
            {
                "ref": build.sha,
                "task": _DELIVERY_TASK,
                "environment": _DELIVERY_ENVIRONMENT,
                "description": f"Edge announcement {build.sha[:7]} part {index}/{len(payloads)}",
                "auto_merge": False,
                "required_contexts": [],
                "production_environment": False,
                "payload": identity,
            },
        )
        message_id = post_webhook(webhook_url, payload)
        github_request(
            "POST",
            f"{_API_ROOT}/deployments/{deployment['id']}/statuses",
            {
                "state": "success",
                "environment": _DELIVERY_ENVIRONMENT,
                "log_url": f"{_REPO_URL}/actions/runs/{build.run_id}",
                "description": f"Posted Discord message {message_id}"
                + ("; @here confirmed" if index == 1 else ""),
                "auto_inactive": False,
            },
        )
        sent += 1
    return sent


def _same_part(deployment: dict[str, Any], build_tag: str, part: int) -> bool:
    payload = deployment.get("payload") or {}
    if isinstance(payload, str):
        payload = json.loads(payload)
    return bool(payload.get("build_tag") == build_tag and payload.get("part") == part)


def _git(*arguments: str) -> str:
    return subprocess.run(
        ["git", *arguments],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Announce a verified Pullbox edge build.")
    for name in ("version", "sha", "build-tag", "digest", "run-id"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--full-changelog", action="store_true")
    parser.add_argument("--previous-sha", help="Use an explicit baseline for an offline preview.")
    args = parser.parse_args(argv)
    try:
        build = EdgeBuild(args.version, args.sha, args.build_tag, args.digest, int(args.run_id))
        if args.previous_sha and not args.dry_run:
            raise ValueError("An explicit changelog baseline is only supported for dry runs.")
        previous = args.previous_sha or previous_edge_sha(build.run_id)
        if previous is None:
            tags = _git("tag", "--merged", build.sha, "--sort=-version:refname").splitlines()
            stable = next(tag for tag in tags if re.fullmatch(r"v\d+\.\d+\.\d+", tag))
            previous = _git("rev-list", "-n", "1", stable).strip()
        if not _SHA.fullmatch(previous):
            raise ValueError("The edge changelog baseline must be an exact commit.")
        _git("merge-base", "--is-ancestor", previous, build.sha)
        notes = unreleased_changes(
            _git("show", f"{build.sha}:CHANGELOG.md"),
            "## [Unreleased]\n"
            if args.full_changelog
            else _git("show", f"{previous}:CHANGELOG.md"),
        )
        payloads = edge_payloads(build, notes, previous, full_changelog=args.full_changelog)
        if args.dry_run:
            print(json.dumps(payloads, indent=2))
            return 0
        webhook_url = os.environ.get("DISCORD_WEBHOOK_ANNOUNCEMENTS", "")
        if not webhook_url:
            raise ValueError("DISCORD_WEBHOOK_ANNOUNCEMENTS is required for edge announcements.")
        sent = deliver(build, payloads, webhook_url)
        print(f"Edge announcement: sent {sent} of {len(payloads)} parts; confirmed parts skipped.")
        return 0
    except (ValueError, RuntimeError, StopIteration, subprocess.SubprocessError) as error:
        print(f"Edge announcement failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
