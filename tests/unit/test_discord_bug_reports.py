"""Exercise the standalone GitHub issue notification without network access."""

import time
from email.message import Message
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

import pytest
import yaml

from scripts import discord_bug_reports as notify

REPORT = notify.BugReport(123456, 42, "Import stalls")
WEBHOOK = "https://discord.com/api/webhooks/12345/test-token"
SOURCE_SHA = "a" * 40


def event(
    *, action: str = "opened", labels: tuple[str, ...] = ("bug", "triage"), label: str = "bug"
) -> dict[str, Any]:
    return {
        "action": action,
        "repository": {"full_name": notify.REPOSITORY, "private": False},
        "issue": {
            "id": REPORT.issue_id,
            "number": REPORT.number,
            "state": "open",
            "title": REPORT.title,
            "body": "Do not copy this log into Discord",
            "html_url": "https://example.invalid/untrusted",
            "labels": [{"name": name} for name in labels],
        },
        "label": {"name": label},
    }


@pytest.mark.parametrize("action", ["opened", "labeled"])
def test_bug_form_and_later_label_both_qualify(action: str) -> None:
    assert notify.report_from_event(event(action=action)) == REPORT


@pytest.mark.parametrize(
    ("action", "labels", "label"),
    [
        ("opened", ("enhancement",), "enhancement"),
        ("opened", ("bugfix",), "bugfix"),
        ("labeled", ("bug", "triage"), "triage"),
        ("unlabeled", ("bug",), "bug"),
        ("reopened", ("bug",), "bug"),
        ("edited", ("bug",), "bug"),
    ],
)
def test_nonqualifying_events_are_ignored(action: str, labels: tuple[str, ...], label: str) -> None:
    assert notify.report_from_event(event(action=action, labels=labels, label=label)) is None


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("repository", "private", True),
        ("repository", "full_name", "other/pullbox"),
        ("issue", "state", "closed"),
    ],
)
def test_skips_other_repositories_and_closed_issues(
    section: str, field: str, value: object
) -> None:
    data = event()
    data[section][field] = value
    assert notify.report_from_event(data) is None


def test_payload_uses_canonical_link_and_never_mentions_or_repeats_body() -> None:
    data = event()
    data["issue"]["title"] = "@here [Misleading title](https://example.invalid)\nUnexpected"
    report = notify.report_from_event(data)
    assert report is not None
    payload = notify.message_payload(report)
    assert payload["allowed_mentions"] == {"parse": []}
    assert payload["flags"] == 4096
    embeds = payload["embeds"]
    assert isinstance(embeds, list) and len(embeds) == 1
    assert embeds[0]["title"] == "🐛 New GitHub bug report #42"
    assert embeds[0]["url"] == "https://github.com/pullboxapp/pullbox/issues/42"
    assert r"\[Misleading title\]" in embeds[0]["description"]
    assert "\n" not in embeds[0]["description"]
    assert "Do not copy this log" not in str(payload)


class DeliveryDouble:
    def __init__(self) -> None:
        self.reservations: list[dict[str, object]] = []
        self.statuses: list[dict[str, object]] = []
        self.posts: list[dict[str, object]] = []
        self.channel = notify.CHANNEL_ID
        self.discord_timeout = False
        self.fail_receipt = False

    def github(
        self, method: str, endpoint: str, payload: dict[str, object] | None = None
    ) -> object:
        assert endpoint.startswith(f"repos/{notify.REPOSITORY}/deployments")
        if method == "GET" and "/statuses" not in endpoint:
            query = parse_qs(urlsplit(endpoint).query)
            assert query["task"] == [f"bug-report-{REPORT.issue_id}"]
            assert query["environment"] == [notify.DELIVERY_ENVIRONMENT]
            assert "sha" not in query and "ref" not in query
            return self.reservations[:]
        if method == "GET":
            return self.statuses[:]
        assert payload is not None
        if endpoint.endswith("/statuses"):
            if self.fail_receipt:
                raise RuntimeError("receipt write failed")
            self.statuses.append(payload)
            return payload
        record = {**payload, "id": 1}
        self.reservations.append(record)
        return record

    def discord(self, method: str, url: str, payload: dict[str, object] | None = None) -> object:
        if method == "GET":
            assert url == WEBHOOK
            return {"channel_id": self.channel}
        assert method == "POST" and url == f"{WEBHOOK}?wait=true"
        assert len(self.reservations) == 1  # Claim this issue before contacting Discord.
        assert payload is not None
        self.posts.append(payload)
        if self.discord_timeout:
            raise RuntimeError("Discord delivery uncertain")
        return {
            "id": "1234567890",
            "channel_id": self.channel,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
        }


@pytest.fixture
def delivery(monkeypatch: pytest.MonkeyPatch) -> DeliveryDouble:
    fake = DeliveryDouble()
    monkeypatch.setattr(notify, "github_request", fake.github)
    monkeypatch.setattr(notify, "discord_request", fake.discord)
    return fake


def test_only_one_post_across_relabel_retries_and_new_default_branch_sha(
    delivery: DeliveryDouble,
) -> None:
    assert notify.deliver(REPORT, WEBHOOK, SOURCE_SHA)
    assert not notify.deliver(notify.BugReport(123456, 42, "Edited title"), WEBHOOK, "b" * 40)
    assert len(delivery.posts) == len(delivery.reservations) == len(delivery.statuses) == 1
    claim = delivery.reservations[0]
    assert claim["auto_merge"] is False and claim["production_environment"] is False
    assert claim["required_contexts"] == []
    assert REPORT.title not in str(claim)
    assert delivery.statuses[0]["auto_inactive"] is False
    assert delivery.statuses[0]["description"] == "Posted Discord message 1234567890"


def test_never_sends_or_claims_a_webhook_for_another_channel(delivery: DeliveryDouble) -> None:
    delivery.channel = "987654321"
    with pytest.raises(RuntimeError, match="#bug-reports"):
        notify.deliver(REPORT, WEBHOOK, SOURCE_SHA)
    assert not delivery.reservations and not delivery.posts


@pytest.mark.parametrize("secret", ["", "https://discord.com.example.invalid/api/webhooks/1/token"])
def test_missing_or_invalid_webhook_cannot_claim_or_send(
    secret: str, delivery: DeliveryDouble
) -> None:
    with pytest.raises(ValueError, match="DISCORD_WEBHOOK_BUG_REPORTS"):
        notify.deliver(REPORT, secret, SOURCE_SHA)
    assert not delivery.reservations and not delivery.posts


@pytest.mark.parametrize("fail_at", ["discord_timeout", "fail_receipt"])
def test_ambiguous_delivery_blocks_a_second_post(fail_at: str, delivery: DeliveryDouble) -> None:
    setattr(delivery, fail_at, True)
    with pytest.raises(RuntimeError, match=r"uncertain|receipt write failed"):
        notify.deliver(REPORT, WEBHOOK, SOURCE_SHA)
    with pytest.raises(RuntimeError, match="already reserved"):
        notify.deliver(REPORT, WEBHOOK, SOURCE_SHA)
    assert len(delivery.posts) == 1 and not delivery.statuses


@pytest.mark.parametrize("use_header", [True, False])
def test_discord_retries_only_explicit_rate_limit(
    use_header: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers = Message()
    if use_header:
        headers["Retry-After"] = "0.25"
    calls: list[Request] = []
    delays: list[float] = []

    def open_request(request: Request, timeout: int) -> BytesIO:
        assert timeout == 15
        calls.append(request)
        if len(calls) == 1:
            raise HTTPError(
                request.full_url, 429, "rate limited", headers, BytesIO(b'{"retry_after":0.25}')
            )
        assert request.get_header("User-agent").startswith("DiscordBot (")
        return BytesIO(b'{"id":"1234567890"}')

    monkeypatch.setattr(notify, "build_opener", lambda _: SimpleNamespace(open=open_request))
    monkeypatch.setattr(time, "sleep", delays.append)
    assert notify.discord_request("POST", f"{WEBHOOK}?wait=true", {}) == {"id": "1234567890"}
    assert len(calls) == 2 and delays == [0.25]


def test_discord_transport_does_not_retry_or_expose_url_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def open_request(request: Request, timeout: int) -> BytesIO:
        calls.append(request.full_url)
        raise TimeoutError(request.full_url)

    monkeypatch.setattr(notify, "build_opener", lambda _: SimpleNamespace(open=open_request))
    with pytest.raises(RuntimeError, match="Discord delivery uncertain") as failure:
        notify.discord_request("POST", f"{WEBHOOK}?wait=true", {})
    assert calls == [f"{WEBHOOK}?wait=true"]
    assert WEBHOOK not in str(failure.value)
    assert failure.value.__context__ is None or failure.value.__suppress_context__


def test_workflow_keeps_notifications_out_of_ci_and_serializes_per_issue() -> None:
    path = Path(".github/workflows/discord-bug-reports.yml")
    assert path.is_file()
    workflow = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    assert workflow["on"] == {"issues": {"types": ["opened", "labeled"]}}
    assert workflow["permissions"] == {}
    job = next(iter(workflow["jobs"].values()))
    assert job["runs-on"] == "ubuntu-latest"
    assert job["permissions"] == {"contents": "read", "deployments": "write"}
    assert "github.event.issue.id" in job["concurrency"]["group"]
    assert job["concurrency"]["cancel-in-progress"] == "false"
    post = job["steps"][-1]
    assert post["env"]["DISCORD_WEBHOOK_BUG_REPORTS"] == (
        "${{ secrets.DISCORD_WEBHOOK_BUG_REPORTS }}"
    )
    assert post["run"] == "python3 -m scripts.discord_bug_reports"
