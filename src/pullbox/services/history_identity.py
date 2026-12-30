"""Search-time identity snapshots and current download publication facts."""

from __future__ import annotations

import re
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, SQLColumnExpression, or_

from pullbox.core.db_utils import escape_like
from pullbox.core.issue_numbers import format_issue_number, parse_issue_number_text
from pullbox.services.publication_classification import PublicationTarget, classifications

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.download import DownloadHistory
    from pullbox.models.issue import Issue
    from pullbox.schemas.publication import PublicationRead
    from pullbox.services.search_targets import IssueSearchTarget


def search_identity(target: IssueSearchTarget) -> dict[str, object]:
    """Keep the designation at search time even after a rename or metadata correction."""
    return {
        "issue_number_text": target.effective_issue_number_text,
        "publication": target.publication.model_dump(mode="json", exclude_defaults=True),
    }


async def download_publications(
    session: AsyncSession, downloads: Sequence[DownloadHistory]
) -> dict[int, PublicationRead]:
    return await issue_publications(session, [row.issue for row in downloads])


async def issue_publications(
    session: AsyncSession, issues: Sequence[Issue | None]
) -> dict[int, PublicationRead]:
    targets = {}
    for issue in issues:
        if issue and issue.series:
            series = issue.series
            targets[issue.id] = PublicationTarget(
                series.id, series.series_type, series.binding, issue.id, issue.issue_type
            )
    result: dict[int, PublicationRead] = {}
    for batch in batched(targets, 450):
        facts = await classifications(session, [targets[i] for i in batch], editor=True)
        result.update(zip(batch, facts, strict=True))
    return result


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
