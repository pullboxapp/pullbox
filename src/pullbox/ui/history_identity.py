"""Shared search predicates and compact edition cues for history tables."""

import re

from sqlalchemy import ColumnElement, SQLColumnExpression, or_

from pullbox.core.db_utils import escape_like
from pullbox.core.issue_numbers import format_issue_number, parse_issue_number_text
from pullbox.models.search_log import SearchLog
from pullbox.schemas.publication import PublicationFacts
from pullbox.ui.detail_metadata import publication_labels


def history_match(
    query: str,
    title: SQLColumnExpression[str],
    number: SQLColumnExpression[float],
    exact: SQLColumnExpression[str | None],
    release: SQLColumnExpression[str] | None = None,
) -> ColumnElement[bool]:
    """A hash requests an exact issue; plain text can still find a release or title."""
    pattern = f"%{escape_like(query)}%"
    text_match: ColumnElement[bool] = title.ilike(pattern, escape="\\")
    if release is not None:
        text_match = or_(text_match, release.ilike(pattern, escape="\\"))

    prefix, marker, token = query.rpartition("#")
    if not marker:
        prefix, _, token = query.rpartition(" ")
    token = token.strip()
    if not re.fullmatch(r"[+\-\u2212]?(?:[\d./]+|[\d]*[\u00bc-\u00be])(?:-?[a-zA-Z]+)?", token):
        return text_match
    try:
        numeric, designation = parse_issue_number_text(token)
    except ValueError:
        return text_match
    match: ColumnElement[bool] = exact == designation
    if designation == format_issue_number(numeric):
        match = or_(match, exact.is_(None) & (number == numeric))
    if prefix.strip():
        match = match & title.ilike(f"%{escape_like(prefix.strip())}%", escape="\\")
    return match if marker else or_(match, text_match)


def edition_caption(facts: PublicationFacts) -> str:
    # Don't repeat the ordinary "Single Issue / Regular" on every row.
    return " · ".join(
        label for label in publication_labels(facts) if label not in {"Single Issue", "Regular"}
    )


def search_captions(logs: list[SearchLog]) -> dict[int, str]:
    return {
        log.id: edition_caption(PublicationFacts.model_validate(log.details["publication"]))
        for log in logs
        if (log.details or {}).get("publication")
    }
