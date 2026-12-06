"""Send GitHub bug reports to the Pullbox Discord."""

import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

REPOSITORY = "pullboxapp/pullbox"
CHANNEL_ID = "1484662872129667242"
DELIVERY_ENVIRONMENT = "pullbox-discord-bug-reports"
WEBHOOK_SECRET = "DISCORD_WEBHOOK_BUG_REPORTS"
_DEPLOYMENTS = f"repos/{REPOSITORY}/deployments"
_WEBHOOK_URL = re.compile(r"https://discord\.com/api/webhooks/[0-9]+/[\w-]+", re.ASCII)
_RECEIPT = re.compile(r"Posted Discord message [0-9]+")
_MAX_RESPONSE_BYTES = 1_048_576
_DISCORD_ATTEMPTS = 3
_MAX_RATE_LIMIT_WAIT = 10


@dataclass(frozen=True)
class BugReport:
    issue_id: int
    number: int
    title: str

    @property
    def url(self) -> str:
        return f"https://github.com/{REPOSITORY}/issues/{self.number}"


def _object(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("Expected an object in the issue notification data.")
    return value


def _positive_int(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError("Invalid GitHub issue or deployment identifier.")
    return value


def report_from_event(event: object) -> BugReport | None:
    """Select original bug reports and issues tagged as bugs after opening."""
    data = _object(event)
    repository = _object(data.get("repository"))
    action = data.get("action")
    if (
        repository.get("full_name") != REPOSITORY
        or repository.get("private") is not False
        or action not in ("opened", "labeled")
    ):
        return None
    issue = _object(data.get("issue"))
    if issue.get("state") != "open":
        return None
    if action == "opened":
        labels = issue.get("labels")
        if not isinstance(labels, list) or not any(
            _object(label).get("name") == "bug" for label in labels
        ):
            return None
    elif _object(data.get("label")).get("name") != "bug":
        return None
    title = issue.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("Missing GitHub issue title.")
    return BugReport(_positive_int(issue.get("id")), _positive_int(issue.get("number")), title)


def message_payload(report: BugReport) -> dict[str, object]:
    title = " ".join(
        "".join(
            " " if unicodedata.category(char) in {"Cc", "Cf"} else char for char in report.title
        ).split()
    )
    if len(title) > 240:
        title = f"{title[:239]}…"
    # Keep untrusted Markdown and Discord mention syntax as literal text.
    title = re.sub(r"([\\_*\x60~|<>#\[\]()])", r"\\\1", title)
    return {
        "allowed_mentions": {"parse": []},
        "flags": 4096,  # SUPPRESS_NOTIFICATIONS: a quiet triage feed.
        "embeds": [
            {
                "title": f"🐛 New GitHub bug report #{report.number}",
                "description": title,
                "url": report.url,
            }
        ],
    }


def github_request(method: str, endpoint: str, payload: dict[str, object] | None = None) -> object:
    command = ["gh", "api", "--hostname", "github.com", "--method", method, endpoint]
    if payload is not None:
        command.extend(("--input", "-"))
    try:
        response = subprocess.run(
            command,
            input=json.dumps(payload) if payload is not None else None,
            capture_output=True,
            text=True,
            check=True,
            timeout=25,
        )
        return json.loads(response.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RuntimeError("GitHub bug report receipt request failed.") from None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, req: Request, fp: object, code: int, msg: str, headers: object, newurl: str
    ) -> None:
        return None


def _decode_response(body: bytes) -> object:
    if len(body) > _MAX_RESPONSE_BYTES:
        raise ValueError("Oversized Discord response.")
    return json.loads(body)


def _retry_after(error: HTTPError) -> float | None:
    try:
        raw_delay: object = error.headers.get("Retry-After")
        if raw_delay is None:
            body = _object(_decode_response(error.read(_MAX_RESPONSE_BYTES + 1)))
            raw_delay = body.get("retry_after")
        if isinstance(raw_delay, bool) or not isinstance(raw_delay, (int, float, str)):
            return None
        delay = float(raw_delay)
    except (OSError, ValueError, OverflowError):
        return None
    return delay if 0 < delay <= _MAX_RATE_LIMIT_WAIT else None


def discord_request(method: str, url: str, payload: dict[str, object] | None = None) -> object:
    if not _WEBHOOK_URL.fullmatch(url.removesuffix("?wait=true")):
        raise ValueError(f"{WEBHOOK_SECRET} must be a Discord webhook URL.")
    request = Request(
        url,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Content-Type": "application/json",
            "User-Agent": f"DiscordBot (https://github.com/{REPOSITORY}, 1.0)",
        },
        method=method,
    )
    opener = build_opener(_NoRedirect())
    for attempt in range(_DISCORD_ATTEMPTS):
        try:
            with opener.open(request, timeout=15) as response:
                return _decode_response(response.read(_MAX_RESPONSE_BYTES + 1))
        except HTTPError as error:
            with error:
                if error.code != 429:
                    break
                if attempt + 1 == _DISCORD_ATTEMPTS or (delay := _retry_after(error)) is None:
                    raise RuntimeError("Discord rate limit retry budget exhausted.") from None
            # An explicit 429 rejects this request, so retry the same reservation.
            time.sleep(delay)
        except (OSError, ValueError):
            break
    # Exception messages may contain the secret-bearing URL.
    if method == "POST":
        raise RuntimeError("Discord delivery uncertain; check #bug-reports before retrying.")
    raise RuntimeError("Could not verify the Discord #bug-reports webhook.")


def _has_receipt(prior: object, task: str, identity: dict[str, object]) -> bool:
    if not isinstance(prior, list):
        raise ValueError("Malformed GitHub bug report reservations.")
    if not prior:
        return False
    claim = _object(prior[0])
    payload = claim.get("payload")
    if isinstance(payload, str):
        payload = json.loads(payload)
    if (
        len(prior) != 1
        or claim.get("task") != task
        or claim.get("environment") != DELIVERY_ENVIRONMENT
        or payload != identity
    ):
        raise RuntimeError("Conflicting GitHub bug report reservations.")
    claim_id = _positive_int(claim.get("id"))
    statuses = github_request("GET", f"{_DEPLOYMENTS}/{claim_id}/statuses?per_page=1")
    if isinstance(statuses, list) and statuses:
        latest = _object(statuses[0])
        description = latest.get("description")
        if (
            latest.get("state") == "success"
            and latest.get("environment") == DELIVERY_ENVIRONMENT
            and isinstance(description, str)
            and _RECEIPT.fullmatch(description)
        ):
            return True
    raise RuntimeError("Bug report already reserved; check #bug-reports before retrying.")


def deliver(report: BugReport, webhook_url: str, source_sha: str) -> bool:
    """Reserve an issue before posting and fail closed on uncertain delivery."""
    if not _WEBHOOK_URL.fullmatch(webhook_url):
        raise ValueError(f"{WEBHOOK_SECRET} must be a Discord webhook URL.")
    if not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise ValueError("Expected the exact GitHub Actions source commit.")
    task = f"bug-report-{report.issue_id}"
    identity: dict[str, object] = {"issue_id": report.issue_id, "issue_number": report.number}
    query = urlencode({"environment": DELIVERY_ENVIRONMENT, "task": task, "per_page": 2})
    if _has_receipt(github_request("GET", f"{_DEPLOYMENTS}?{query}"), task, identity):
        return False

    webhook = _object(discord_request("GET", webhook_url))
    if webhook.get("channel_id") != CHANNEL_ID:
        raise RuntimeError("The Discord webhook does not point to Pullbox #bug-reports.")

    reservation = _object(
        github_request(
            "POST",
            _DEPLOYMENTS,
            {
                "ref": source_sha,
                "task": task,
                "environment": DELIVERY_ENVIRONMENT,
                "auto_merge": False,
                "required_contexts": [],
                "production_environment": False,
                "payload": identity,
                "description": f"Discord bug report #{report.number}",
            },
        )
    )
    reservation_id = _positive_int(reservation.get("id"))
    message = _object(discord_request("POST", f"{webhook_url}?wait=true", message_payload(report)))
    message_id = message.get("id")
    if (
        not isinstance(message_id, str)
        or not re.fullmatch(r"[0-9]+", message_id)
        or message.get("channel_id") != CHANNEL_ID
        or message.get("mention_everyone") is not False
        or message.get("mentions") != []
        or message.get("mention_roles") != []
    ):
        raise RuntimeError(
            "Discord did not confirm a quiet post in #bug-reports; check before retrying."
        )
    github_request(
        "POST",
        f"{_DEPLOYMENTS}/{reservation_id}/statuses",
        {
            "state": "success",
            "environment": DELIVERY_ENVIRONMENT,
            "log_url": report.url,
            "description": f"Posted Discord message {message_id}",
            "auto_inactive": False,
        },
    )
    return True


def main() -> int:
    try:
        event_path = os.environ.get("GITHUB_EVENT_PATH")
        if not event_path:
            raise ValueError("A GitHub Actions issue event is required.")
        report = report_from_event(json.loads(Path(event_path).read_text(encoding="utf-8")))
        if report is None:
            return 0
        sent = deliver(report, os.environ.get(WEBHOOK_SECRET, ""), os.environ.get("GITHUB_SHA", ""))
    except (OSError, ValueError, RuntimeError) as error:
        if isinstance(error, (OSError, json.JSONDecodeError)):
            print("Could not read GitHub issue notification data.", file=sys.stderr)
        else:
            print(str(error), file=sys.stderr)
        return 1
    print(f"Discord bug report #{report.number}: {'posted' if sent else 'already posted'}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
