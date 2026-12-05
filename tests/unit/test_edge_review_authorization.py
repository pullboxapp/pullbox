"""Contracts for the reviewed edge release authorization checks."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts.edge_review_authorization import (
    EdgeReviewError,
    main,
    validate_approval,
    validate_scope,
)

NOW = datetime(2026, 12, 5, 12, tzinfo=UTC)
STAGING = "edge-release-staging"
PROMOTION = "edge-release-promotion"


def _scope() -> dict[str, str]:
    return {
        "GITHUB_REPOSITORY": "pullboxapp/pullbox",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF": "refs/heads/develop",
        "GITHUB_SHA": "a" * 40,
        "REVIEWED_EDGE_SHA": "a" * 40,
        "REVIEWED_EDGE_INVENTORY": "b" * 64,
        "REVIEWED_EDGE_RUNTIME_BASE": "sha256:" + "c" * 64,
        "REVIEWED_EDGE_BUILDER_BASE": "sha256:" + "d" * 64,
        "REVIEWED_EDGE_EXPIRES": "2026-12-07T12:00:00Z",
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "1",
    }


def _configuration(environment: str = STAGING) -> dict[str, object]:
    return {
        "id": 21 if environment == PROMOTION else 20,
        "name": environment,
        "protection_rules": [
            {
                "type": "required_reviewers",
                "reviewers": [{"type": "User", "reviewer": {"id": 10, "login": "maintainer"}}],
            }
        ],
    }


def _review(environment: str = STAGING) -> dict[str, object]:
    return {
        "state": "approved",
        "environments": [{"id": 21 if environment == PROMOTION else 20, "name": environment}],
        "user": {"id": 10, "login": "maintainer", "type": "User"},
    }


def test_scope_accepts_fresh_first_attempt_on_exact_develop_revision() -> None:
    validate_scope(_scope(), now=NOW)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("GITHUB_REPOSITORY", "somefork/pullbox"),
        ("GITHUB_EVENT_NAME", "push"),
        ("GITHUB_REF", "refs/tags/v1.2.0"),
        ("GITHUB_SHA", "f" * 40),
        ("GITHUB_SHA", "A" * 40),
        ("REVIEWED_EDGE_SHA", "a" * 39),
        ("REVIEWED_EDGE_INVENTORY", "sha256:" + "b" * 64),
        ("REVIEWED_EDGE_RUNTIME_BASE", "c" * 64),
        ("REVIEWED_EDGE_BUILDER_BASE", "sha256:" + "D" * 64),
        ("REVIEWED_EDGE_EXPIRES", "2026-12-05T12:00:00Z"),
        ("REVIEWED_EDGE_EXPIRES", "2026-12-07T12:00:01Z"),
        ("REVIEWED_EDGE_EXPIRES", "2026-12-5T13:00:00Z"),
        ("REVIEWED_EDGE_EXPIRES", "2026-12-05T13:00:00+00:00"),
        ("REVIEWED_EDGE_EXPIRES", "2026-12-32T13:00:00Z"),
        ("GITHUB_RUN_ID", "0"),
        ("GITHUB_RUN_ID", "1/approvals"),
        ("GITHUB_RUN_ID", "١٢"),
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_RUN_ATTEMPT", "01"),
    ],
)
def test_scope_rejects_any_invalid_input(key: str, value: str) -> None:
    with pytest.raises(EdgeReviewError):
        validate_scope(_scope() | {key: value}, now=NOW)


@pytest.mark.parametrize("key", _scope())
def test_scope_rejects_any_missing_input(key: str) -> None:
    environment = _scope()
    del environment[key]
    with pytest.raises(EdgeReviewError):
        validate_scope(environment, now=NOW)


@pytest.mark.parametrize("environment", [STAGING, PROMOTION])
def test_approval_accepts_recorded_review_from_the_configured_user(environment: str) -> None:
    validate_approval(
        environment, configuration=_configuration(environment), reviews=[_review(environment)]
    )


def test_approval_does_not_substitute_staging_for_promotion() -> None:
    with pytest.raises(EdgeReviewError):
        validate_approval(PROMOTION, configuration=_configuration(PROMOTION), reviews=[_review()])


def test_promotion_approval_accepts_history_with_both_distinct_reviews() -> None:
    validate_approval(
        PROMOTION,
        configuration=_configuration(PROMOTION),
        reviews=[_review(), _review(PROMOTION)],
    )


def test_approval_rejects_other_environment_names() -> None:
    with pytest.raises(EdgeReviewError):
        validate_approval(
            "production",
            configuration=_configuration("production"),
            reviews=[_review("production")],
        )


@pytest.mark.parametrize(
    "reviews",
    [
        [],
        {},
        [_review() | {"state": "rejected"}],
        [_review(), _review() | {"state": "rejected"}],
        [_review() | {"environments": [{"id": 21, "name": STAGING}]}],
        [_review() | {"environments": []}],
        [_review() | {"user": {}}],
        [_review() | {"user": {"id": True, "login": "maintainer", "type": "User"}}],
        [_review() | {"user": {"id": 10, "login": " ", "type": "User"}}],
        [_review() | {"user": {"id": 10, "login": "maintainer", "type": "Bot"}}],
        [_review() | {"user": {"id": 11, "login": "maintainer", "type": "User"}}],
        [_review() | {"user": {"id": 10, "login": "someone-else", "type": "User"}}],
        [_review() | {"user": {"id": 10, "login": "maintainer"}}],
        [_review(), None],
    ],
)
def test_approval_rejects_missing_or_untrusted_review_evidence(reviews: object) -> None:
    with pytest.raises(EdgeReviewError):
        validate_approval(STAGING, configuration=_configuration(), reviews=reviews)


@pytest.mark.parametrize(
    "configuration",
    [
        None,
        {},
        _configuration(PROMOTION),
        _configuration() | {"id": False},
        _configuration() | {"protection_rules": []},
        _configuration() | {"protection_rules": [{"type": "wait_timer"}]},
        _configuration() | {"protection_rules": [{"type": "required_reviewers", "reviewers": []}]},
        _configuration()
        | {"protection_rules": [{"type": "required_reviewers", "reviewers": [{"type": []}]}]},
    ],
)
def test_approval_requires_the_current_environment_to_require_reviewers(
    configuration: object,
) -> None:
    with pytest.raises(EdgeReviewError):
        validate_approval(STAGING, configuration=configuration, reviews=[_review()])


def test_cli_verifies_scope_for_approval_and_rejects_malformed_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    deadline = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for key, value in (_scope() | {"REVIEWED_EDGE_EXPIRES": deadline}).items():
        monkeypatch.setenv(key, value)

    configuration = tmp_path / "configuration.json"
    configuration.write_text(json.dumps(_configuration()), encoding="utf-8")
    reviews = tmp_path / "reviews.json"
    reviews.write_text(json.dumps([_review()]), encoding="utf-8")
    args = [
        "approval",
        "--environment",
        STAGING,
        "--configuration",
        str(configuration),
        "--reviews",
        str(reviews),
    ]
    assert main(["scope"]) == 0
    assert main(args) == 0

    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    assert main(args) == 1
    assert "GITHUB_RUN_ATTEMPT" in capsys.readouterr().err

    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    reviews.write_text("not valid JSON", encoding="utf-8")
    assert main(args) == 1
    assert "Cannot read GitHub review evidence as JSON" in capsys.readouterr().err
