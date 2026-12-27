"""Scope and field definitions shared by Export Library and its record estimates."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import lazyload

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.services.rescan_checksums import digest_evidence

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

SCOPES = {"series": "Series", "issues": "Issues", "owned": "Owned issues", "files": "Library files"}
_GROUPS: dict[str, dict[str, tuple[str, Any]]] = {
    "series": {
        "series_title": ("Series Title", Series.title),
        "series_sort_title": ("Sort Title", Series.sort_title),
        "series_year_start": ("Start Year", Series.year_start),
        "series_year_end": ("End Year", Series.year_end),
        "series_status": ("Series Status", Series.status),
        "series_type": ("Series Type", Series.series_type),
        "series_description": ("Description", Series.description),
        "series_comicvine_id": ("ComicVine ID", Series.comicvine_id),
        "series_comicvine_url": ("ComicVine URL", Series.comicvine_url),
        "series_monitored": ("Monitored", Series.monitored),
        "series_path": ("Series Path", Series.path),
    },
    "issue": {
        "issue_number": ("Issue Number", Issue.issue_number),
        "issue_title": ("Issue Title", Issue.title),
        "issue_type": ("Issue Type", Issue.issue_type),
        "issue_status": ("Issue Status", Issue.status),
        "release_date": ("Release Date", Issue.release_date),
        "store_date": ("Store Date", Issue.store_date),
        "page_count": ("Page Count", Issue.page_count),
        "issue_comicvine_id": ("ComicVine ID", Issue.comicvine_id),
        "issue_comicvine_url": ("ComicVine URL", Issue.comicvine_url),
    },
    "file": {
        "file_path": ("File Path", LibraryFile.file_path),
        "file_name": ("File Name", LibraryFile.file_name),
        "file_size": ("File Size", LibraryFile.file_size),
        "file_format": ("File Format", LibraryFile.file_format),
        "file_hash": ("File Hash", LibraryFile.file_hash),
        "file_link_status": (
            "File link status",
            case(
                (LibraryFile.issue_id.is_not(None), "primary"),
                (LibraryFile.copy_issue_id.is_not(None), "additional_copy"),
                else_="detached",
            ),
        ),
    },
    "publisher": {
        "publisher": ("Publisher", Publisher.name),
        "publisher_comicvine_id": ("Publisher CV ID", Publisher.comicvine_id),
    },
}
_COLUMNS = {key: column for group in _GROUPS.values() for key, (_, column) in group.items()}


def _available(scope: str, key: str) -> bool:
    if key == "file_link_status":
        return scope == "files"
    return scope != "series" or key in _GROUPS["series"] or key in _GROUPS["publisher"]


def field_groups() -> list[dict[str, Any]]:
    return [
        {
            "key": group,
            "label": group.title(),
            "fields": [
                {
                    "key": key,
                    "label": label,
                    "source": "Primary, additional copy or detached"
                    if key == "file_link_status"
                    else f"{column.class_.__name__}.{column.key}",
                    "scopes": [scope for scope in SCOPES if _available(scope, key)],
                }
                for key, (label, column) in entries.items()
            ],
        }
        for group, entries in _GROUPS.items()
    ]


def export_scope(fields: list[str], scope: str | None) -> str:
    if not isinstance(fields, list) or not fields or not all(isinstance(k, str) for k in fields):
        raise ValueError("Select at least one export field.")
    selected = set(fields)
    if len(selected) != len(fields) or not selected.issubset(_COLUMNS):
        raise ValueError("Select supported export fields only once.")
    if scope is None:
        # Older queued requests did not include a scope. Keep their catalog rows,
        # but file-only selections must start from the file table.
        if "file_link_status" in selected or (
            not selected.isdisjoint(_GROUPS["file"]) and selected.isdisjoint(_GROUPS["issue"])
        ):
            scope = "files"
        else:
            scope = "series" if selected.isdisjoint(_GROUPS["issue"]) else "issues"
    if not isinstance(scope, str) or scope not in SCOPES:
        raise ValueError("Choose a valid export scope.")
    if any(not _available(scope, key) for key in fields):
        raise ValueError("Choose fields that belong to this export scope.")
    return scope


async def record_counts(session: AsyncSession) -> dict[str, int]:
    counts = await session.execute(
        select(
            select(func.count(Series.id)).scalar_subquery().label("series"),
            select(func.count(Issue.id)).scalar_subquery().label("issues"),
            select(func.count(Issue.id))
            .where(Issue.status == IssueStatus.OWNED)
            .scalar_subquery()
            .label("owned"),
            select(func.count(LibraryFile.id)).scalar_subquery().label("files"),
        )
    )
    return dict(counts.mappings().one())


async def export_records(
    session: AsyncSession, fields: list[str], scope: str | None = None
) -> list[dict[str, Any]]:
    scope = export_scope(fields, scope)
    keys = [key for key in fields if key != "file_hash"]
    columns = [_COLUMNS[key].label(key) for key in keys]
    if "file_hash" in fields:
        # The shared evidence resolver also understands historical conversion and
        # enrichment receipts. Never read an archive or create a checksum here.
        columns.append(LibraryFile)
    query = select(*columns)
    if scope == "series":
        query = query.select_from(Series).order_by(Series.id)
    elif scope == "files":
        query = (
            query.select_from(LibraryFile)
            .outerjoin(
                Issue, Issue.id == func.coalesce(LibraryFile.issue_id, LibraryFile.copy_issue_id)
            )
            .outerjoin(Series, Series.id == Issue.series_id)
            .order_by(LibraryFile.id)
        )
    else:
        query = (
            query.select_from(Issue)
            .outerjoin(Series, Series.id == Issue.series_id)
            .order_by(Issue.series_id, Issue.issue_number, Issue.id)
        )
        if scope == "owned":
            query = query.where(Issue.status == IssueStatus.OWNED)
        if _GROUPS["file"].keys() & set(fields):
            # One row per issue, even with extra copies. Do not guess between
            # ambiguous legacy primaries; the files scope lists each separately.
            primary = (
                select(LibraryFile.issue_id, func.min(LibraryFile.id).label("file_id"))
                .where(LibraryFile.issue_id.is_not(None))
                .group_by(LibraryFile.issue_id)
                .having(func.count() == 1)
                .subquery()
            )
            query = query.outerjoin(primary, primary.c.issue_id == Issue.id).outerjoin(
                LibraryFile, LibraryFile.id == primary.c.file_id
            )
    if _GROUPS["publisher"].keys() & set(fields):
        query = query.outerjoin(Publisher, Publisher.id == Series.publisher_id)
    if "file_hash" in fields:
        query = query.options(lazyload("*"))
    rows = (await session.execute(query)).mappings().all()
    digests: dict[int, str | None] = {}
    if "file_hash" in fields:
        files = [row[LibraryFile] for row in rows if row[LibraryFile] is not None]
        digests, _ = await digest_evidence(session, files)

    records = []
    for row in rows:
        record = {
            key: value.isoformat() if isinstance(value, date) else value
            for key in keys
            if (value := row[key]) is not None
        }
        if "file_hash" in fields and (file := row[LibraryFile]) is not None:
            record["file_hash"] = digests[file.id]
        records.append(record)
    return records
