"""Filesystem imports: provider tags constrain a candidate but cannot confirm XML."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.services.import_metron_matching import file_metron_evidence
from pullbox.services.naming_identity import NamingIndex, naming_index, path_ids

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.import_job import ImportedFile
    from pullbox.services.import_file_match_targets import FileMatchTargetIndex


async def load_naming_targets(
    session: AsyncSession,
    target: FileMatchTargetIndex,
    files: list[ImportedFile],
) -> None:
    selected = {
        row[0]
        for row in (
            *target.exact_number_map.values(),
            *target.cv_id_map.values(),
            *target.provider_id_map.values(),
        )
        if row[0]
    }
    target.names = await naming_index(
        session,
        (path_ids(Path(f.file_path)) for f in files),
        series_ids=[target.existing_series.id] if target.existing_series else [],
        issue_ids=selected,
    )


def file_evidence(file: ImportedFile) -> list[ExternalIdentityRef]:
    refs = []
    for item in (file_metron_evidence(file) or {}).get("identities", []):
        if item.get("kind") in ("issue", "series"):
            refs.append(
                ExternalIdentityRef(
                    IdentityNamespace(item["namespace"]),
                    MetadataEntityKind(item["kind"]),
                    item["id"],
                )
            )
    if file.comicvine_issue_id:
        refs.append(
            ExternalIdentityRef(
                IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, str(file.comicvine_issue_id)
            )
        )
    return refs


def naming_conflict(
    index: NamingIndex,
    file: ImportedFile,
    series_id: int | None,
    series_cv: int | None,
    issue_id: int | None,
    issue_cv: int | None,
) -> str | None:
    ids = path_ids(Path(file.file_path))
    if not (ids.series or ids.file):
        return None
    return index.conflict(
        ids,
        series_id,
        issue_id,
        series_cv=series_cv,
        issue_cv=issue_cv,
        evidence=file_evidence(file),
    )
