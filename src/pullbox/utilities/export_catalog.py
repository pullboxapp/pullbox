"""Scope and field definitions shared by Export Library and its record estimates."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import lazyload

from pullbox.core.issue_numbers import format_issue_number
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.utilities.export_covers import cover_rows
from pullbox.utilities.export_links import Links, provider_rows
from pullbox.utilities.export_metadata import metadata_rows, normalized

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

SCOPES = {"series": "Series", "issues": "Issues", "owned": "Owned issues", "files": "Library files"}
_GROUPS: dict[str, dict[str, tuple[str, Any]]] = {
    "series": {
        "series_title": ("Series Title", Series.title),
        "series_sort_title": ("Sort Title", Series.sort_title),
        "series_description": ("Series Description", Series.description),
        "series_genres": ("Series Genres", None),
        "series_keywords": ("Series Keywords", None),
        "series_year_start": ("Start Year", Series.year_start),
        "series_year_end": ("End Year", Series.year_end),
        "series_volume_count": ("Total Volumes", Series.volume_count),
        "series_issue_count": ("Issue Count", Series.issue_count),
        "series_language": ("Language", Series.language),
        "series_country": ("Country", Series.country),
        "series_publication_frequency": (
            "Series Publication Frequency",
            Series.publication_frequency,
        ),
        "series_status": ("Series Status", Series.status),
        "series_monitored": ("Monitored", Series.monitored),
        "series_path": ("Series Path", Series.path),
    },
    "publisher": {
        "publisher": ("Publisher", Publisher.name),
        "series_imprint": ("Series Imprint", None),
        "publisher_comicvine_id": ("Publisher CV ID", Publisher.comicvine_id),
    },
    "issue": {
        "issue_number_text": ("Issue Number", Issue.issue_number_text),
        "alternative_number": ("Alternative Issue Number", None),
        "issue_title": ("Issue Title", Issue.title),
        "issue_description": ("Issue Description", Issue.description),
        "release_date": ("Cover Date", Issue.release_date),
        "store_date": ("Store Date", Issue.store_date),
        "publication_date": ("Publication Date", Issue.publication_date),
        "foc_date": ("Final Order Cutoff", Issue.foc_date),
        "content_rating": ("Content Rating", Issue.content_rating),
        "issue_status": ("Issue Status", Issue.status),
        "issue_owned": ("Owned", Issue.status == IssueStatus.OWNED),
        "catalog_page_count": ("Catalog Page Count", None),
    },
    "publication": {
        "issue_imprint": ("Issue Imprint", None),
        "indicia_publisher": ("Indicia Publisher", Issue.indicia_publisher),
        "cover_brands": ("Cover Brands", None),
        "issue_publication_frequency": ("Issue Publication Frequency", Issue.publication_frequency),
        "publication_type": ("Publication Type", None),
        "issue_designation": ("Issue Designation", None),
        "publication_edition": ("Edition", None),
        "publication_binding": ("Binding", None),
        "construction": ("Construction", None),
        "distribution": ("Distribution", None),
        "volume_designation": ("Volume Designation", None),
        "volume_number": ("Volume Number", None),
    },
    "physical": {
        "dimensions": ("Dimensions", None),
        "cover_color": ("Cover Color", None),
        "interior_color": ("Interior Color", None),
        "paper_stock": ("Paper Stock", None),
        "cover_type": ("Cover Type", None),
    },
    "commercial": {
        "prices": ("Cover Prices", None),
        "isbn": ("ISBN", None),
        "upc": ("UPC", None),
        "gtin": ("GTIN", None),
    },
    "relationships": {
        "genres": ("Issue Genres", None),
        "keywords": ("Issue Keywords", None),
        "creators": ("Creator Credits", None),
        "characters": ("Characters", None),
        "character_profiles": ("Character Profiles", None),
        "teams": ("Teams", None),
        "team_profiles": ("Team Profiles", None),
        "locations": ("Locations", None),
        "location_profiles": ("Location Profiles", None),
        "universes": ("Universes", None),
        "universe_profiles": ("Universe Profiles", None),
        "story_titles": ("Story Titles", None),
        "reprints": ("Reprints", None),
        "story_arcs": ("Story Arcs", None),
        "arc_memberships": ("Story Arc Memberships", None),
        "stories": ("Stories and Other Content", None),
        "variants": ("Cover Variants", None),
    },
    "file": {
        "digital_cover": ("Digital Cover", None),
        "file_path": ("File Path", LibraryFile.file_path),
        "file_name": ("File Name", LibraryFile.file_name),
        "file_size": ("File Size", LibraryFile.file_size),
        "file_format": ("File Format", LibraryFile.file_format),
        "file_hash": ("File Hash", LibraryFile.file_hash),
        "file_page_count": ("File Page Count", LibraryFile.page_count),
        "file_link_status": (
            "File link status",
            case(
                (LibraryFile.issue_id.is_not(None), "primary"),
                (LibraryFile.copy_issue_id.is_not(None), "additional_copy"),
                else_="detached",
            ),
        ),
    },
}
for _owner in ("series", "issue"):
    _GROUPS[f"{_owner}_provider"] = {
        f"{_owner}_{provider}_{part.lower()}": (f"{label} {_owner.title()} {part}", None)
        for provider, label in (
            ("comicvine", "Comic Vine"),
            ("metron", "Metron"),
            ("gcd", "GCD"),
            ("locg", "LOCG"),
        )
        for part in ("ID", "URL")
    }

# Existing jobs can be replayed with their original columns, including numeric issue numbers.
_LEGACY = {
    "series_type": Series.series_type,
    "issue_type": Issue.issue_type,
    "issue_number": Issue.issue_number,
    "page_count": Issue.page_count,
}
_COLUMNS = {
    key: column for group in _GROUPS.values() for key, (_, column) in group.items()
} | _LEGACY
_SERIES = (
    _GROUPS["series"].keys()
    | _GROUPS["publisher"].keys()
    | _GROUPS["series_provider"].keys()
    | {"series_type"}
)
_PROVIDERS = _GROUPS["series_provider"].keys() | _GROUPS["issue_provider"].keys()
LIST_FIELDS = _GROUPS["relationships"].keys() | {
    "series_genres",
    "series_keywords",
    "prices",
    "cover_brands",
    "publication_edition",
    "distribution",
}
_DESCRIPTIVE = (
    _GROUPS["series"].keys()
    | _GROUPS["publisher"].keys()
    | _GROUPS["issue"].keys()
    | _GROUPS["publication"].keys()
    | _GROUPS["physical"].keys()
    | _GROUPS["commercial"].keys()
    | (
        _GROUPS["relationships"].keys()
        - {
            "arc_memberships",
            "character_profiles",
            "team_profiles",
            "location_profiles",
            "universe_profiles",
            "stories",
            "variants",
        }
    )
)
_SOURCES = {
    f"{key}_source": key
    for key in _DESCRIPTIVE
    - {"series_monitored", "series_path", "issue_status", "issue_owned", "publisher_comicvine_id"}
}


def _available(scope: str, key: str) -> bool:
    if key == "file_link_status":
        return scope == "files"
    return scope != "series" or key in _SERIES


def _description(key: str, column: Any) -> str:
    descriptions = {
        "creators": "Saved names, roles and linked library profile IDs",
        "characters": "Saved names only",
        "character_profiles": "Saved names with verified roles and linked library profile IDs",
        "team_profiles": "Saved team names and verified library profile IDs",
        "location_profiles": "Saved location names and verified library profile IDs",
        "universe_profiles": "Saved names, designations and verified library profile IDs",
        "story_arcs": "Descriptive or inherited",
        "arc_memberships": "Confirmed chapters only",
        "stories": "Verified provider entries",
        "variants": "Catalog, not ownership",
        "digital_cover": "Selection for this file",
        "universes": "Names and designations",
    }
    if key in descriptions:
        return descriptions[key]
    if key in _PROVIDERS:
        return "Verified provider link"
    if key == "file_link_status":
        return "Primary, additional copy or detached"
    if key == "issue_owned":
        return "Issue marked Owned"
    if key == "file_hash":
        return "Recorded file checksum"
    if key == "catalog_page_count":
        return "Published count, including fractions and uncertainty"
    if key == "file_page_count":
        return "Pages in the registered file"
    if column is None:
        return "Effective library value"
    return f"{column.class_.__name__}.{column.key}"


def field_groups() -> list[dict[str, Any]]:
    return [
        {
            "key": group,
            "label": group.replace("_", " ").title(),
            "fields": [
                {
                    "key": key,
                    "label": label,
                    "source": _description(key, column),
                    "provenance": key + "_source" in _SOURCES,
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
    if len(selected) != len(fields) or not selected <= _COLUMNS.keys() | _SOURCES.keys():
        raise ValueError("Select supported export fields only once.")
    for key in selected & _SOURCES.keys():
        if _SOURCES[key] not in selected:
            raise ValueError("Select the corresponding metadata field with its source.")
    selected -= _SOURCES.keys()
    if scope is None:
        needs_issue = selected - _SERIES - _GROUPS["file"].keys()
        if "file_link_status" in selected or (
            not needs_issue and selected & _GROUPS["file"].keys()
        ):
            scope = "files"
        else:
            scope = "issues" if needs_issue else "series"
    if not isinstance(scope, str) or scope not in SCOPES:
        raise ValueError("Choose a valid export scope.")
    if any(not _available(scope, key) for key in selected):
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
    selected = set(fields)
    sources = {_SOURCES[key] for key in selected & _SOURCES.keys()}
    keys = [key for key in fields if key != "file_hash" and _COLUMNS.get(key) is not None]
    derived = selected - set(keys) - {"file_hash"} - _SOURCES.keys()
    links = derived & _PROVIDERS
    if selected & {"genres", "keywords", "stories"}:
        links.update({"issue_gcd_id", "series_gcd_id"})
    if "stories" in selected:
        links.update({"issue_locg_id", "series_locg_id"})
    covers = selected & {"variants", "digital_cover"}
    metadata = (
        (derived - _PROVIDERS - covers)
        | sources
        | (selected & {"series_description", "issue_description"})
    )
    columns = [_COLUMNS[key].label(key) for key in keys]
    if "issue_number_text" in fields:
        columns.append(Issue.issue_number.label("_numeric"))
    if metadata or links or covers:
        columns.append(Series.id.label("_series"))
        if scope != "series":
            columns.append(Issue.id.label("_issue"))
    need_file = bool(selected & {"file_hash", "digital_cover"})
    if need_file:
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
    if need_file:
        query = query.options(lazyload("*"))
    rows = (await session.execute(query)).mappings().all()
    digests: dict[int, str | None] = {}
    files = [row[LibraryFile] for row in rows if row[LibraryFile] is not None] if need_file else []
    if "file_hash" in fields:
        digests, _ = await digest_evidence(session, files)

    series_ids = {r["_series"] for r in rows if r.get("_series") is not None}
    issue_ids = {r["_issue"] for r in rows if r.get("_issue") is not None}
    series_data: dict[int, dict[str, Any]] = {}
    issue_data: dict[int, dict[str, Any]] = {}
    parents: Links = {}
    issues: Links = {}
    if links:
        parents, issues = await provider_rows(
            session, series_ids, issue_ids if links - _SERIES else set(), links
        )
    if metadata:
        series_data, issue_data = await metadata_rows(
            session,
            series_ids,
            issue_ids if metadata - _SERIES else set(),
            sources & _SERIES,
            sources - _SERIES,
            selected,
            parents,
            issues,
        )
    if links:
        for sid, pages in parents.items():
            series_data.setdefault(sid, {}).update(pages)
        for iid, pages in issues.items():
            issue_data.setdefault(iid, {}).update(pages)
    choices: dict[int, dict[str, Any]] = {}
    if covers:
        variants, choices = await cover_rows(
            session,
            issue_ids,
            files if "digital_cover" in covers else [],
            include_variants="variants" in covers,
        )
        for iid, entries in variants.items():
            issue_data.setdefault(iid, {})["variants"] = entries
    lists = selected & LIST_FIELDS
    records = []
    for row in rows:
        record = {
            key: value.isoformat() if isinstance(value, date) else normalized(key, value)
            for key in keys
            if (value := row[key]) is not None
        }
        if "issue_number_text" in fields and row["_numeric"] is not None:
            record.setdefault("issue_number_text", format_issue_number(row["_numeric"]))
        for owner, lookup in (("_series", series_data), ("_issue", issue_data)):
            if (owner_id := row.get(owner)) is None:
                continue
            extra = lookup.get(owner_id, {})
            record.update({k: v for k, v in extra.items() if k in selected and v is not None})
        if "file_hash" in fields and (file := row[LibraryFile]) is not None:
            record["file_hash"] = digests[file.id]
        if (
            "digital_cover" in covers
            and (file := row[LibraryFile]) is not None
            and file.id in choices
        ):
            record["digital_cover"] = choices[file.id]
        for key in lists:
            record.setdefault(key, [])
        records.append(record)
    return records
