"""Edge announcements carry complete notes and ping only once per published build."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

import pytest
import yaml

from pullbox import edge_discord_notifications as edge

SHA = "a" * 40
PREVIOUS_SHA = "b" * 40
BUILD = edge.EdgeBuild(
    version="2.0.0-dev",
    sha=SHA,
    tag=f"sha-{SHA}-run-300-1",
    digest="sha256:" + "c" * 64,
    run_id=300,
)
BEFORE = """# Changelog

## [Unreleased]

### Added

- Existing feature with a
  wrapped explanation.

### Fixed

- Old fix.

## [1.3.0] - 2026-09-15

- Previously released feature.
"""
AFTER = BEFORE.replace(
    "### Added\n", "### Added\n\n- A new feature.\n  Its full explanation belongs in the post.\n"
).replace("- Old fix.", "- A corrected fix.\n\n- An additional fix.")


def test_changed_notes_preserve_complete_entries_and_categories() -> None:
    notes = edge.unreleased_changes(AFTER, BEFORE)
    assert "### Added" in notes
    assert "- A new feature.\n  Its full explanation belongs in the post." in notes
    assert "### Fixed" in notes
    assert "- A corrected fix." in notes
    assert "- An additional fix." in notes
    assert "Existing feature" not in notes
    assert "Old fix" not in notes
    assert "Previously released" not in notes


def test_changelog_line_wrapping_does_not_reannounce_old_entries() -> None:
    rewrapped = BEFORE.replace("a\n  wrapped explanation", "a wrapped\n  explanation")
    assert edge.unreleased_changes(rewrapped, BEFORE) == ""


def test_first_edge_can_use_an_empty_unreleased_section_as_baseline() -> None:
    assert "A new feature" in edge.unreleased_changes(AFTER, "## [Unreleased]\n")


@pytest.mark.parametrize("markdown", ["# Changelog\n", "## [1.3.0]\n- Old release.\n"])
def test_missing_unreleased_section_blocks_a_misleading_announcement(markdown: str) -> None:
    with pytest.raises(ValueError, match="Unreleased"):
        edge.unreleased_changes(markdown, BEFORE)


def test_long_changelog_is_complete_and_here_is_only_in_first_message() -> None:
    entries = [
        (f"- Fix {number}: " + "comic-library detail " * 15).rstrip() for number in range(60)
    ]
    notes = "### Fixed\n\n" + "\n\n".join(entries)
    payloads = edge.edge_payloads(BUILD, notes, PREVIOUS_SHA)
    assert len(payloads) > 1
    assert payloads[0]["content"].startswith("@here ")
    assert payloads[0]["allowed_mentions"] == {"parse": ["everyone"]}
    for payload in payloads[1:]:
        assert "@here" not in payload.get("content", "")
        assert payload["allowed_mentions"] == {"parse": []}
        assert payload["flags"] == 4096
    descriptions = "\n".join(payload["embeds"][0]["description"] for payload in payloads)
    for entry in entries:
        assert entry in descriptions
    for number, payload in enumerate(payloads, 1):
        embed = payload["embeds"][0]
        assert len(embed["description"].encode("utf-16-le")) // 2 <= 4096
        assert "Edge / Preview" in embed["title"]
        assert (
            embed["url"]
            == f"https://github.com/pullboxapp/pullbox/blob/{SHA}/CHANGELOG.md#unreleased"
        )
        assert f"{number}/{len(payloads)}" in embed["footer"]["text"]


def test_notes_with_a_large_single_paragraph_and_emoji_are_not_truncated() -> None:
    notes = "### Added\n\n- " + "📚" * 5000
    payloads = edge.edge_payloads(BUILD, notes, PREVIOUS_SHA)
    text = "".join(payload["embeds"][0]["description"] for payload in payloads)
    assert text.count("📚") == 5000
    assert all(
        len(payload["embeds"][0]["description"].encode("utf-16-le")) // 2 <= 4096
        for payload in payloads
    )


def test_relative_documentation_links_point_at_published_source() -> None:
    payload = edge.edge_payloads(BUILD, "- Read [the guide](docs/example.md#setup).", PREVIOUS_SHA)[
        0
    ]
    assert f"https://github.com/pullboxapp/pullbox/blob/{SHA}/docs/example.md#setup" in json.dumps(
        payload
    )
    assert BUILD.tag in json.dumps(payload)
    assert BUILD.digest in json.dumps(payload)


def test_same_source_rebuild_still_gets_an_honest_announcement() -> None:
    payloads = edge.edge_payloads(BUILD, "", SHA)
    assert len(payloads) == 1
    assert "No curated changelog" in payloads[0]["embeds"][0]["description"]


def test_empty_full_changelog_does_not_claim_to_be_an_incremental_update() -> None:
    payloads = edge.edge_payloads(BUILD, "", PREVIOUS_SHA, full_changelog=True)
    assert "No curated entries in the current Unreleased section." in json.dumps(payloads)
    assert "since the previous edge publish" not in json.dumps(payloads)


@pytest.mark.parametrize(
    "field,value",
    [("version", "2.0.0"), ("sha", "develop"), ("digest", "edge"), ("tag", "edge")],
)
def test_build_identity_must_describe_an_exact_edge_artifact(field: str, value: str) -> None:
    fields = dict(version=BUILD.version, sha=SHA, tag=BUILD.tag, digest=BUILD.digest, run_id=300)
    fields[field] = value
    with pytest.raises(ValueError):
        edge.EdgeBuild(**fields)


def _run(run_id: int, **overrides: Any) -> dict[str, Any]:
    result = dict(
        id=run_id,
        head_sha=PREVIOUS_SHA,
        event="workflow_dispatch",
        head_branch="develop",
        conclusion="success",
        status="completed",
    )
    result.update(overrides)
    return result


def test_baseline_uses_the_latest_earlier_successful_edge_publish(monkeypatch) -> None:
    runs = [
        _run(310),
        _run(300),
        _run(299, conclusion="failure"),
        _run(298, event="push"),
        _run(297),
    ]
    monkeypatch.setattr(edge, "github_request", lambda *_args: {"workflow_runs": runs})
    assert edge.previous_edge_sha(300) == PREVIOUS_SHA


def test_baseline_search_paginates_past_recent_failed_builds(monkeypatch) -> None:
    responses = iter(
        [
            {"workflow_runs": [_run(299 - number, conclusion="failure") for number in range(100)]},
            {"workflow_runs": [_run(100)]},
        ]
    )
    monkeypatch.setattr(edge, "github_request", lambda *_args: next(responses))
    assert edge.previous_edge_sha(300) == PREVIOUS_SHA


def _fake_deliveries(monkeypatch, deployments: list[dict[str, Any]], status: str = "success"):
    calls: list[tuple[str, str, Any]] = []

    def request(method: str, endpoint: str, payload: Any = None) -> Any:
        calls.append((method, endpoint, payload))
        if method == "GET" and "/statuses" in endpoint:
            return [{"state": status}]
        if method == "GET":
            return deployments
        if endpoint.endswith("/deployments"):
            return {"id": 42 + len(calls)}
        return {}

    monkeypatch.setattr(edge, "github_request", request)
    return calls


def test_successful_parts_are_not_resent_or_repinged_on_retry(monkeypatch) -> None:
    stored: list[dict[str, Any]] = []
    calls = _fake_deliveries(monkeypatch, [])
    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(edge, "post_webhook", lambda _url, payload: posted.append(payload) or "123")
    payloads = edge.edge_payloads(BUILD, "- New feature.", PREVIOUS_SHA)
    assert edge.deliver(BUILD, payloads, "https://discord.com/api/webhooks/123/token") == 1
    stored = [
        dict(id=77, payload=payload["payload"])
        for method, endpoint, payload in calls
        if method == "POST" and endpoint.endswith("/deployments")
    ]
    confirmed = [
        payload
        for method, endpoint, payload in calls
        if method == "POST" and endpoint.endswith("/statuses")
    ]
    assert "@here confirmed" in confirmed[0]["description"]
    _fake_deliveries(monkeypatch, stored)
    assert edge.deliver(BUILD, payloads, "https://discord.com/api/webhooks/123/token") == 0
    assert len(posted) == 1


def test_unknown_prior_delivery_stops_before_another_here_ping(monkeypatch) -> None:
    calls = _fake_deliveries(monkeypatch, [])
    monkeypatch.setattr(edge, "post_webhook", lambda *_args: "123")
    payloads = edge.edge_payloads(BUILD, "- New feature.", PREVIOUS_SHA)
    edge.deliver(BUILD, payloads, "https://discord.com/api/webhooks/123/token")
    stored = [
        dict(id=77, payload=payload["payload"])
        for method, endpoint, payload in calls
        if method == "POST" and endpoint.endswith("/deployments")
    ]
    _fake_deliveries(monkeypatch, stored, status="in_progress")
    monkeypatch.setattr(edge, "post_webhook", lambda *_args: pytest.fail("Must not repost"))
    with pytest.raises(RuntimeError, match="review"):
        edge.deliver(BUILD, payloads, "https://discord.com/api/webhooks/123/token")


def test_post_is_never_attempted_when_reservation_fails(monkeypatch) -> None:
    def request(method, _endpoint, _payload=None):
        if method == "GET":
            return []
        raise RuntimeError("GitHub reservation failed")

    monkeypatch.setattr(edge, "github_request", request)
    monkeypatch.setattr(edge, "post_webhook", lambda *_args: pytest.fail("Must reserve first"))
    with pytest.raises(RuntimeError, match="reservation"):
        edge.deliver(
            BUILD, [{"content": "@here test"}], "https://discord.com/api/webhooks/123/token"
        )


def test_retry_sends_only_remaining_parts_without_repeating_here(monkeypatch) -> None:
    calls = _fake_deliveries(monkeypatch, [])
    payloads = edge.edge_payloads(BUILD, "- " + "details " * 1200, PREVIOUS_SHA)
    monkeypatch.setattr(edge, "post_webhook", lambda *_args: "123")
    edge.deliver(BUILD, payloads[:1], "https://discord.com/api/webhooks/123/token")
    stored = [
        dict(id=77, payload=payload["payload"])
        for method, endpoint, payload in calls
        if method == "POST" and endpoint.endswith("/deployments")
    ]
    stored[0]["payload"]["total"] = len(payloads)
    _fake_deliveries(monkeypatch, stored)
    posted: list[dict[str, Any]] = []
    monkeypatch.setattr(edge, "post_webhook", lambda _url, payload: posted.append(payload) or "124")
    assert (
        edge.deliver(BUILD, payloads, "https://discord.com/api/webhooks/123/token")
        == len(payloads) - 1
    )
    assert all("@here" not in item.get("content", "") for item in posted)


def test_webhook_waits_for_confirmation_and_uses_explicit_mentions(monkeypatch) -> None:
    captured: dict[str, Any] = {}

    def urlopen(request, *, timeout):
        captured.update(url=request.full_url, timeout=timeout, payload=json.loads(request.data))
        return BytesIO(
            json.dumps(
                {
                    "id": "123",
                    "content": captured["payload"]["content"],
                    "mention_everyone": True,
                }
            ).encode()
        )

    monkeypatch.setattr(edge, "urlopen", urlopen)
    payload = edge.edge_payloads(BUILD, "- Notes mention @everyone and <@123>.", PREVIOUS_SHA)[0]
    assert (
        edge.post_webhook("https://discord.com/api/webhooks/123/token?wait=false", payload) == "123"
    )
    assert "wait=true" in captured["url"]
    assert captured["timeout"] == 30
    assert captured["payload"]["content"] == "@here A new Pullbox edge build is available."
    assert captured["payload"]["allowed_mentions"] == {"parse": ["everyone"]}


@pytest.mark.parametrize("echo,mentioned", [(True, False), (True, None), (False, True)])
def test_discord_must_confirm_the_here_mention_without_retrying(
    monkeypatch, echo, mentioned
) -> None:
    attempts = []
    payload = edge.edge_payloads(BUILD, "- Full notes.", PREVIOUS_SHA)[0]

    def urlopen(request, *, timeout):
        attempts.append(request)
        return BytesIO(
            json.dumps(
                {
                    "id": "123",
                    "content": payload["content"] if echo else "",
                    "mention_everyone": mentioned,
                }
            ).encode()
        )

    monkeypatch.setattr(edge, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match=r"@here.*review"):
        edge.post_webhook("https://discord.com/api/webhooks/123/token", payload)
    assert len(attempts) == 1


def test_unconfirmed_webhook_never_exposes_the_webhook_secret(monkeypatch) -> None:
    secret_url = "https://discord.com/api/webhooks/123/private-token"

    def urlopen(*_args, **_kwargs):
        raise URLError(secret_url)

    monkeypatch.setattr(edge, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="review") as error:
        edge.post_webhook(secret_url, {"content": "@here test"})
    assert "private-token" not in str(error.value)


def test_only_explicit_rate_limit_rejections_are_retried(monkeypatch) -> None:
    attempts: list[int] = []
    waits: list[float] = []

    def urlopen(request, *, timeout):
        attempts.append(timeout)
        if len(attempts) == 1:
            raise HTTPError(
                request.full_url, 429, "Rate limited", {}, BytesIO(b'{"retry_after": 0.25}')
            )
        return BytesIO(b'{"id": "123"}')

    monkeypatch.setattr(edge, "urlopen", urlopen)
    monkeypatch.setattr(edge.time, "sleep", waits.append)
    assert edge.post_webhook("https://discord.com/api/webhooks/123/token", {}) == "123"
    assert waits == [0.25]
    assert len(attempts) == 2


def test_server_error_is_not_retried_because_delivery_may_have_happened(monkeypatch) -> None:
    attempts: list[int] = []

    def urlopen(request, *, timeout):
        attempts.append(timeout)
        raise HTTPError(request.full_url, 500, "Unknown outcome", {}, BytesIO())

    monkeypatch.setattr(edge, "urlopen", urlopen)
    with pytest.raises(RuntimeError, match="review"):
        edge.post_webhook("https://discord.com/api/webhooks/123/token", {})
    assert len(attempts) == 1


def test_main_dry_run_uses_published_shas_and_makes_no_delivery_calls(monkeypatch, capsys) -> None:
    def git(*arguments):
        if arguments == ("merge-base", "--is-ancestor", PREVIOUS_SHA, SHA):
            return ""
        return {
            ("show", f"{SHA}:CHANGELOG.md"): AFTER,
            ("show", f"{PREVIOUS_SHA}:CHANGELOG.md"): BEFORE,
        }[arguments]

    monkeypatch.setattr(edge, "_git", git)
    monkeypatch.setattr(edge, "deliver", lambda *_args: pytest.fail("Dry runs must not send"))
    monkeypatch.setattr(
        edge, "github_request", lambda *_args: pytest.fail("Explicit baseline is offline")
    )
    assert (
        edge.main(
            [
                "--version",
                BUILD.version,
                "--sha",
                SHA,
                "--build-tag",
                BUILD.tag,
                "--digest",
                BUILD.digest,
                "--run-id",
                str(BUILD.run_id),
                "--previous-sha",
                PREVIOUS_SHA,
                "--dry-run",
            ]
        )
        == 0
    )
    assert "A new feature" in json.dumps(json.loads(capsys.readouterr().out))


@pytest.mark.parametrize("full", [False, True])
def test_full_changelog_is_opt_in_and_does_not_include_stable_history(
    monkeypatch, capsys, full: bool
) -> None:
    def git(*arguments):
        if arguments == ("merge-base", "--is-ancestor", PREVIOUS_SHA, SHA):
            return ""
        return {
            ("show", f"{SHA}:CHANGELOG.md"): AFTER,
            ("show", f"{PREVIOUS_SHA}:CHANGELOG.md"): BEFORE,
        }[arguments]

    monkeypatch.setattr(edge, "_git", git)
    monkeypatch.setattr(edge, "deliver", lambda *_args: pytest.fail("Preview must not send"))
    monkeypatch.setattr(edge, "github_request", lambda *_args: pytest.fail("Offline preview"))
    arguments = [
        "--version",
        BUILD.version,
        "--sha",
        SHA,
        "--build-tag",
        BUILD.tag,
        "--digest",
        BUILD.digest,
        "--run-id",
        str(BUILD.run_id),
        "--previous-sha",
        PREVIOUS_SHA,
        "--dry-run",
    ]
    if full:
        arguments.append("--full-changelog")
    assert edge.main(arguments) == 0
    payloads = json.loads(capsys.readouterr().out)
    descriptions = "\n".join(payload["embeds"][0]["description"] for payload in payloads)
    assert ("Existing feature" in descriptions) is full
    assert "A new feature" in descriptions
    assert "Previously released feature" not in descriptions
    assert ("Full current Unreleased changelog" in descriptions) is full
    assert ("**Changes since:**" in descriptions) is not full
    assert sum(payload.get("content", "").count("@here") for payload in payloads) == 1


def test_workflow_full_changelog_is_an_explicit_dispatch_option() -> None:
    workflow = yaml.safe_load(Path(".github/workflows/docker-release.yml").read_text())
    option = workflow[True]["workflow_dispatch"]["inputs"]["full_edge_changelog"]
    assert option["type"] == "boolean"
    assert option["default"] is False
    step = workflow["jobs"]["announce-edge"]["steps"][-1]
    assert step["env"]["FULL_EDGE_CHANGELOG"] == "${{ inputs.full_edge_changelog }}"
    assert "--full-changelog" in step["run"]
    assert '"$FULL_EDGE_CHANGELOG" = "true"' in step["run"]


def test_workflow_announces_only_after_verified_edge_promotion() -> None:
    workflow = yaml.safe_load(Path(".github/workflows/docker-release.yml").read_text())
    job = workflow["jobs"].get("announce-edge")
    assert job is not None, "Successful edge publication needs an announcements job"
    assert set(job["needs"]) == {"build", "push", "sign"}
    assert "workflow_dispatch" in job["if"]
    assert "refs/heads/develop" in job["if"]
    assert "always()" not in job["if"]
    assert job["permissions"]["deployments"] == "write"
    rendered = json.dumps(job)
    assert "DISCORD_WEBHOOK_ANNOUNCEMENTS" in rendered
    assert "DISCORD_WEBHOOK_SUPPORT" not in rendered
    assert "pullbox.edge_discord_notifications" in rendered
