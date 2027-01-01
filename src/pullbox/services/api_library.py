"""Read registered files and bind explicit assignment to the reviewed local evidence."""

import hashlib
import json
from pathlib import PureWindowsPath

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.composition.services import build_matching_service
from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import NotFoundError, PullboxError, ValidationError
from pullbox.core.import_publication import ImportFacts
from pullbox.core.issue_numbers import format_issue_number
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile
from pullbox.schemas.api_catalog import IssueSummary
from pullbox.schemas.api_library import (
    ConfirmMatch,
    Document,
    Evidence,
    LibraryRecord,
    MatchPreview,
    MatchRequest,
)
from pullbox.services.api_catalog import issue_summaries, series_provider_ids
from pullbox.services.archive_metadata_reconciliation import EmbeddedMetadataValues
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.library_match_identity import MatchEvidence, find_candidate
from pullbox.services.library_match_ownership import (
    InspectedFile,
    check_selection,
    inspect_file,
    match_revision,
)
from pullbox.services.naming_identity import path_ids
from pullbox.services.series_rescan_identity import rescan_targets


def changed() -> PullboxError:
    return PullboxError(
        "Reload this file and review the issue and edition again.", "LIBRARY_MATCH_CHANGED", 409
    )


async def require_file(session: AsyncSession, file_id: int) -> LibraryFile:
    file = await session.get(LibraryFile, file_id)
    if file is None:
        raise NotFoundError("LibraryFile", file_id)
    return file


def _record(file: LibraryFile, issue: IssueSummary | None) -> LibraryRecord:
    return LibraryRecord(
        id=file.id,
        root_id=file.library_root_id,
        file_name=PureWindowsPath(file.file_name).name,
        file_format=file.file_format,
        size_bytes=file.file_size,
        storage_mode=file.storage_mode,
        page_count=file.page_count,
        parsed_series=file.parsed_series,
        parsed_year=file.parsed_year,
        parsed_publisher=file.parsed_publisher,
        parsed_number=format_issue_number(file.parsed_issue_number)
        if file.parsed_issue_number is not None
        else None,
        has_comicinfo=file.has_comicinfo,
        assignment="primary"
        if file.issue_id is not None
        else "copy"
        if file.copy_issue_id is not None
        else "unmatched",
        confidence=file.match_confidence,
        issue=issue,
        revision=None if file.is_matched else match_revision(file),
    )


async def records(session: AsyncSession, files: list[LibraryFile]) -> list[LibraryRecord]:
    ids = {owner for file in files if (owner := file.issue_id or file.copy_issue_id)}
    summaries: dict[int, IssueSummary] = {}
    if ids:
        issues = list(await session.scalars(select(Issue).where(Issue.id.in_(ids))))
        summaries = {row.id: row for row in await issue_summaries(session, issues)}
    return [
        _record(file, summaries.get(file.issue_id or file.copy_issue_id or 0)) for file in files
    ]


def _document(data: EmbeddedMetadataValues) -> Document:
    return Document(
        series=data.series.title,
        number=data.issue.issue_number_text,
        year=data.series.year_start,
        publisher=data.series.publisher,
    )


def _evidence(source: MatchEvidence) -> Evidence:
    data = source.data
    ids = path_ids(source.path)
    raw = source.metadata.diagnostics.get("publication_evidence")
    editions = {}
    if isinstance(raw, dict):
        for origin in ("filename", "ComicInfo.xml", "MetronInfo.xml"):
            if isinstance(values := raw.get(origin), dict):
                editions[origin] = ImportFacts.model_validate(values)
    return Evidence(
        series=source.metadata.series_name,
        number=source.metadata.issue_number_text,
        comicinfo=_document(data.comicinfo)
        if data and data.files.comicinfo.payload is not None
        else None,
        metroninfo=_document(data.metroninfo)
        if data and data.files.metroninfo.payload is not None
        else None,
        claims=source.claims,
        releases=source.releases,
        filename_ids=ids.file,
        folder_ids=ids.series,
        editions=editions,
    )


def _signer(key: ApiPrincipal, file_id: int, issue_id: int) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        get_application_secret(),
        salt=f"api-v2-library-match:{key.user_id}:{key.key_id}:{file_id}:{issue_id}",
    )


async def _proposal(
    session: AsyncSession, file: LibraryFile, issue: Issue, inspected: InspectedFile
) -> tuple[MatchPreview, str]:
    target = (await rescan_targets(session, issue.series_id, issue_id=issue.id)).get(issue.id)
    if not target:
        raise changed()
    summary = (await issue_summaries(session, [issue]))[0]
    series_ids = await series_provider_ids(session, (issue.series_id,))
    preview = MatchPreview(
        file=_record(file, None),
        evidence=_evidence(inspected.evidence),
        issue=summary,
        series_provider_ids=series_ids[issue.series_id],
        series_year=target.series_year,
        publisher=target.publisher,
        publication=target.publication,
        ready=True,
    )
    # Include the actual bytes even when no historical checksum exists. Never send
    # the filesystem signature, checksum or private naming snapshot to the client.
    proof = (
        preview.model_dump(mode="json"),
        inspected.signature,
        inspected.digest,
        file.naming_snapshot,
        issue.comicvine_id,
        target.isbn,
        target.upc,
        target.alternative_number,
    )
    digest = hashlib.sha256(
        json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return preview, digest


async def preview_match(
    session: AsyncSession, file_id: int, body: MatchRequest, key: ApiPrincipal
) -> MatchPreview:
    file = await require_file(session, file_id)
    try:
        inspected = await inspect_file(session, file, revision=body.revision)
        if body.issue_id is None:
            issue = await find_candidate(session, inspected.evidence)
            if issue is None:
                return MatchPreview(
                    file=_record(file, None),
                    evidence=_evidence(inspected.evidence),
                    problem="No unique match. Choose a library issue and preview again.",
                )
        else:
            issue = await session.get(Issue, body.issue_id)
            if not issue:
                raise NotFoundError("Issue", body.issue_id)
        await check_selection(session, file, issue, inspected, manual=True)
    except ValidationError as exc:
        raise PullboxError(exc.message, "LIBRARY_MATCH_BLOCKED", 409) from exc
    preview, digest = await _proposal(session, file, issue, inspected)
    preview.confirmation = _signer(key, file_id, issue.id).dumps(digest)
    return preview


async def confirm_match(
    session: AsyncSession, file_id: int, body: ConfirmMatch, key: ApiPrincipal
) -> LibraryRecord:
    try:
        expected = _signer(key, file_id, body.issue_id).loads(body.confirmation, max_age=600)
    except BadData as exc:
        raise changed() from exc

    async def recheck(file: LibraryFile, issue: Issue, inspected: InspectedFile) -> None:
        _, current = await _proposal(session, file, issue, inspected)
        if current != expected:
            raise changed()

    try:
        file = await build_matching_service().manual_match(
            session,
            file_id,
            body.issue_id,
            revision=body.revision,
            review_guard=recheck,
        )
    except (ValidationError, NotFoundError) as exc:
        raise changed() from exc
    return (await records(session, [file]))[0]
