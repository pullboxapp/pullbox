"""Verify scope and GitHub review evidence for an exceptional edge release."""

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

ENVIRONMENTS = ("edge-release-staging", "edge-release-promotion")
_FIXED_SCOPE = {
    "GITHUB_REPOSITORY": "pullboxapp/pullbox",
    "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_REF": "refs/heads/develop",
    "GITHUB_RUN_ATTEMPT": "1",
}
_VALIDATED_SCOPE = {
    "GITHUB_SHA": r"[a-f0-9]{40}",
    "REVIEWED_EDGE_SHA": r"[a-f0-9]{40}",
    "REVIEWED_EDGE_INVENTORY": r"[a-f0-9]{64}",
    "REVIEWED_EDGE_RUNTIME_BASE": r"sha256:[a-f0-9]{64}",
    "REVIEWED_EDGE_BUILDER_BASE": r"sha256:[a-f0-9]{64}",
    "GITHUB_RUN_ID": r"[1-9][0-9]*",
}
_UTC_EXPIRATION = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"


class EdgeReviewError(ValueError):
    """The reviewed edge release is not authorized."""


def validate_scope(environment: Mapping[str, str], *, now: datetime) -> None:
    """Require the exact inputs of a reviewed edge release."""
    for key, expected in _FIXED_SCOPE.items():
        if environment.get(key) != expected:
            raise EdgeReviewError(f"Invalid reviewed edge scope: {key}.")
    for key, pattern in _VALIDATED_SCOPE.items():
        if re.fullmatch(pattern, environment.get(key, "")) is None:
            raise EdgeReviewError(f"Invalid reviewed edge scope: {key}.")
    if environment["GITHUB_SHA"] != environment["REVIEWED_EDGE_SHA"]:
        raise EdgeReviewError("The run source does not match the reviewed edge commit.")

    expires = environment.get("REVIEWED_EDGE_EXPIRES", "")
    if re.fullmatch(_UTC_EXPIRATION, expires) is None:
        raise EdgeReviewError("The reviewed edge deadline must be a canonical UTC timestamp.")
    try:
        deadline = datetime.fromisoformat(expires)
    except ValueError as error:
        raise EdgeReviewError("The reviewed edge deadline is not a valid UTC timestamp.") from error
    if not timedelta(0) < deadline - now <= timedelta(hours=48):
        raise EdgeReviewError("The reviewed edge deadline must be within the next 48 hours.")


def _positive_id(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise EdgeReviewError("GitHub approval evidence has a missing or invalid numeric ID.")
    return value


def _user_identity(value: object) -> tuple[int, str]:
    if not isinstance(value, dict):
        raise EdgeReviewError("GitHub approval evidence has no named reviewer.")
    login = value.get("login")
    if not isinstance(login, str) or not login or login != login.strip():
        raise EdgeReviewError("GitHub approval evidence has no named reviewer.")
    return _positive_id(value.get("id")), login.casefold()


def _protected_environment(
    environment: str, configuration: object
) -> tuple[int, set[tuple[int, str]]]:
    if not isinstance(configuration, dict) or configuration.get("name") != environment:
        raise EdgeReviewError("GitHub environment configuration does not match the requested gate.")
    environment_id = _positive_id(configuration.get("id"))
    rules = configuration.get("protection_rules")
    if not isinstance(rules, list) or any(not isinstance(rule, dict) for rule in rules):
        raise EdgeReviewError("GitHub did not supply valid environment protection rules.")
    review_rules = [rule for rule in rules if rule.get("type") == "required_reviewers"]
    if len(review_rules) != 1 or not isinstance(review_rules[0].get("reviewers"), list):
        raise EdgeReviewError("The edge environment must have an active required-reviewers rule.")
    reviewers: set[tuple[int, str]] = set()
    for entry in review_rules[0]["reviewers"]:
        if not isinstance(entry, dict) or entry.get("type") not in ("User", "Team"):
            raise EdgeReviewError("GitHub did not supply valid configured reviewers.")
        if entry["type"] == "User":
            reviewers.add(_user_identity(entry.get("reviewer")))
    if not reviewers:
        raise EdgeReviewError("The edge environment must require a named user reviewer.")
    return environment_id, reviewers


def _covers_environment(environments: object, name: str, environment_id: int) -> bool:
    if not isinstance(environments, list) or not environments:
        raise EdgeReviewError("GitHub approval record is missing its environments.")
    matched = False
    for environment in environments:
        if not isinstance(environment, dict):
            raise EdgeReviewError("GitHub approval record has an invalid environment.")
        listed_id = _positive_id(environment.get("id"))
        listed_name = environment.get("name")
        if not isinstance(listed_name, str) or not listed_name:
            raise EdgeReviewError("GitHub approval record has an invalid environment name.")
        if listed_id == environment_id or listed_name == name:
            if listed_id != environment_id or listed_name != name:
                raise EdgeReviewError(
                    "GitHub approval record does not identify the protected environment."
                )
            matched = True
    return matched


def validate_approval(environment: str, *, configuration: object, reviews: object) -> None:
    """Require a recorded approval from a configured reviewer."""
    if environment not in ENVIRONMENTS:
        raise EdgeReviewError("Unknown reviewed edge environment.")
    environment_id, reviewers = _protected_environment(environment, configuration)
    if not isinstance(reviews, list):
        raise EdgeReviewError("GitHub workflow review evidence must be a list of records.")

    found = False
    for review in reviews:
        if not isinstance(review, dict):
            raise EdgeReviewError("GitHub workflow review evidence contains a malformed record.")
        if not _covers_environment(review.get("environments"), environment, environment_id):
            continue
        if review.get("state") != "approved":
            raise EdgeReviewError("The reviewed edge environment has a non-approved record.")
        user = review.get("user")
        if not isinstance(user, dict) or user.get("type") != "User":
            raise EdgeReviewError("The environment approval did not come from a user.")
        if _user_identity(user) not in reviewers:
            raise EdgeReviewError("The approver is not a currently configured required reviewer.")
        found = True
    if not found:
        raise EdgeReviewError("No recorded approval for the requested edge environment.")


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise EdgeReviewError("Cannot read GitHub review evidence as JSON.") from error


def main(argv: list[str] | None = None) -> int:
    """Check the workflow context and optional authenticated API responses."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("scope", help="Check the exact source, attempt and expiration.")
    approval = commands.add_parser(
        "approval", help="Check the scope and environment review evidence."
    )
    approval.add_argument("--environment", choices=ENVIRONMENTS, required=True)
    approval.add_argument("--configuration", type=Path, required=True)
    approval.add_argument("--reviews", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        validate_scope(os.environ, now=datetime.now(UTC))
        if args.command == "approval":
            validate_approval(
                args.environment,
                configuration=_read_json(args.configuration),
                reviews=_read_json(args.reviews),
            )
    except EdgeReviewError as error:
        print(f"Reviewed edge authorization blocked: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
