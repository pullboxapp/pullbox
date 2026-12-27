"""Read-only identity checks on the actual comic, before publication or registration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.core.archive import ArchiveError, ArchiveReader
from pullbox.core.archive_format import archive_format
from pullbox.core.archive_metadata import MAX_METADATA_BYTES, read_archive_metadata
from pullbox.core.file_safety import get_archive_size_limit_bytes
from pullbox.core.import_publication import publication_hint
from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.languages import language_code
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metadata_xml import parse_metadata_xml
from pullbox.core.name_matcher import NameMatcher
from pullbox.core.release_year_matching import match_release_year
from pullbox.core.source_metadata import SourceMetadataExtractor
from pullbox.core.type_semantics import TypeFamily, issue_type_family
from pullbox.models.issue import IssueType
from pullbox.models.library import MatchConfidence
from pullbox.services.archive_metadata_reconciliation import (
    ArchiveMetadataReconciliation,
    reconcile_archive_metadata,
)
from pullbox.services.manual_import_identity import (
    ManualIssueIdentityConflictError,
    check_identity_claims,
)
from pullbox.services.search_matching import (
    binding_agrees,
    compare_release,
    expected_binding,
    matching_type,
)
from pullbox.services.search_targets import IssueSearchTarget, load_issue_search_target

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.release_parser import ParsedRelease
    from pullbox.models.issue import Issue


class FileIdentityError(RuntimeError):
    """The download must be retained for review, not registered or re-submitted."""

    def __init__(self, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason or message


@dataclass(frozen=True)
class VerifiedComic:
    confidence: MatchConfidence
    signature: dict[str, int | str]

    async def recheck(self, path: Path) -> None:
        if await asyncio.to_thread(build_file_identity_signature, path) != self.signature:
            raise FileIdentityError("The comic changed after verification. Retry post-processing.")


def series_names(target: IssueSearchTarget) -> tuple[str, ...]:
    return (target.series_title, *target.search_aliases)


def same_series(name: str, target: IssueSearchTarget) -> bool:
    key = NameMatcher.normalize(name)
    return bool(key) and any(key == NameMatcher.normalize(n) for n in series_names(target))


def compatible_year(
    parsed: ParsedRelease, target: IssueSearchTarget, *, proven: bool = False
) -> bool:
    context = target.matching_year_context
    if parsed.volume_year and context.series_year and parsed.volume_year != context.series_year:
        return False
    if parsed.year and parsed.year == context.series_year:
        return True
    evidence = match_release_year(
        parsed.year,
        wanted_year=target.search_year,
        volume_year=parsed.volume_year,
        context=context,
        issue_type=target.issue_type,
    )
    if target.multiple_series_runs and not proven:
        return evidence.matches is True and not evidence.weak
    return evidence.matches is not False


def _reject(target: IssueSearchTarget, source: str, reason: str) -> FileIdentityError:
    return FileIdentityError(
        f"#{target.effective_issue_number_text} · {source}: {reason} "
        "Check the retained comic and issue link before retrying post-processing.",
        reason=f"{source}: {reason}",
    )


def _number_matches(number: str, target: IssueSearchTarget) -> bool:
    return number.casefold() == target.effective_issue_number_text.casefold()


def _check_kind(target: IssueSearchTarget, actual: IssueType, source: str) -> None:
    kind = matching_type(target)
    if kind == actual or (actual == IssueType.ISSUE and kind == IssueType.ONE_SHOT):
        return
    if issue_type_family(kind) == issue_type_family(actual) == TypeFamily.COLLECTION:
        return  # Specific binding, volume and edition are checked independently.
    raise _reject(target, source, "The issue designation or publication type differs.")


def filename_matches(
    target: IssueSearchTarget, name: str, *, proven: bool = False, saved_edition: bool = False
) -> bool:
    """Return False for opaque names. Positive contradictions always require review."""
    source = "Filename"
    metadata = SourceMetadataExtractor().from_release_title(
        name, expected_series=series_names(target)
    )
    parsed = metadata.parsed_release
    if not parsed:
        return False
    if parsed.is_pack:
        raise _reject(target, source, "A combined pack cannot verify an individual issue.")
    kind = matching_type(target)
    evidence = compare_release(target, metadata, kind, None)
    if evidence.rejection or evidence.review:
        raise _reject(target, source, evidence.rejection or evidence.review or "")
    if evidence.publisher_mismatch:
        raise _reject(target, source, "The publisher differs.")
    number = metadata.issue_number_text
    if not number and metadata.issue_type == IssueType.ISSUE:
        return False
    if not same_series(metadata.series_name or "", target):
        raise _reject(target, source, "The series does not match.")
    if not compatible_year(parsed, target, proven=proven):
        raise _reject(target, source, "The series run or publication year is not verified.")
    if not (saved_edition and metadata.issue_type == IssueType.ISSUE):
        _check_kind(target, metadata.issue_type, source)
    if (
        number
        and not _number_matches(number, target)
        and not evidence.alternative
        and not evidence.book_number
    ):
        raise _reject(target, source, "The issue number differs.")
    return bool(
        number
        or evidence.book_number
        or (target.series_issue_count == 1 and kind != IssueType.ISSUE)
    )


def read_comic_identity(
    path: Path, limit: int, size_approved: bool = False
) -> ArchiveMetadataReconciliation | None:
    kind = archive_format(path)
    if kind == "pdf":
        return None
    if kind == "epub":
        kind = "cbz"  # EPUB uses a ZIP container.
    if size_approved and kind in {"cbr", "cb7"}:
        # Only after the existing safety gate checked this exact approved archive.
        members = ArchiveReader(path).list_members()
        limit = max(limit, sum(member.size for member in members) + 2 * MAX_METADATA_BYTES)
    files = read_archive_metadata(path, kind, max_solid_scan_bytes=limit)
    if files.comicinfo.diagnostics or files.metroninfo.diagnostics:
        raise FileIdentityError("Cannot verify the embedded metadata. Check the root XML files.")
    return reconcile_archive_metadata(files)


def _check_xml_fields(target: IssueSearchTarget, data: ArchiveMetadataReconciliation) -> None:
    for member in (data.files.comicinfo, data.files.metroninfo):
        if not member.payload:
            continue
        root = parse_metadata_xml(member.payload, root_name=member.name.removesuffix(".xml"))
        # The descriptive parser omits ambiguous fields. They are not absent evidence.
        numbers = root.findall("Number")
        if len(numbers) > 1 and not all(
            _number_matches(normalize_issue_number_text(node.text or ""), target)
            for node in numbers
        ):
            raise _reject(target, member.name, "The embedded issue numbers disagree.")
        titles = root.findall("Series" if member.name == "ComicInfo.xml" else "Series/Name")
        if len(titles) > 1 and not all(same_series(node.text or "", target) for node in titles):
            raise _reject(target, member.name, "The embedded series names disagree.")
        for path, scheme, expected in (
            ("GTIN/ISBN", "ISBN", target.isbn),
            ("GTIN/UPC", "UPC", target.upc),
            ("GTIN", "ISBN", target.isbn),
            ("GTIN", "UPC", target.upc),
        ):
            if not expected:
                continue
            for node in root.findall(path):
                raw = (node.text or "").strip()
                if not raw:
                    continue
                code = exact_cover_code(raw) if scheme == "UPC" else barcode_gtin("isbn", raw)
                if code and code != expected:
                    raise _reject(
                        target, member.name, f"The {scheme} differs from the library edition."
                    )


def embedded_matches(
    target: IssueSearchTarget,
    data: ArchiveMetadataReconciliation,
    exact: bool,
    *,
    unchanged_managed: bool = False,
    reviewed_edition: bool = False,
    reconcile_binding: bool = False,
) -> bool:
    """Check both root documents, even when ownership is already established."""
    kind = matching_type(target)
    binding = expected_binding(target, kind)
    series = number = False
    run = exact or not target.multiple_series_runs
    if data.identity_conflicts:
        raise _reject(target, "Embedded metadata", "The provider IDs disagree.")
    for source, values in (("ComicInfo.xml", data.comicinfo), ("MetronInfo.xml", data.metroninfo)):
        book = values.series
        if book.title:
            if not unchanged_managed and not same_series(book.title, target):
                raise _reject(target, source, "The series does not match.")
            series = True
        if book.year_start and target.series_year:
            if book.year_start != target.series_year:
                raise _reject(target, source, "The series start year differs.")
            run = True
        if (
            book.publisher
            and target.publisher
            and not unchanged_managed
            and not target.publisher_names.same(target.publisher, book.publisher)
        ):
            raise _reject(target, source, "The publisher differs.")
        language = language_code(book.language)
        if language and target.language and language != target.language:
            raise _reject(target, source, "The language differs.")
        if book.series_type and not reviewed_edition:
            hint = publication_hint(book.series_type, label=True)
            if (
                binding
                and hint.facts.binding
                and not binding_agrees(binding, hint.facts.binding)
                and not (reconcile_binding and unchanged_managed and exact)
            ):
                raise _reject(target, source, "The binding differs from the library edition.")
            if (
                hint.facts.volume_number
                and target.publication.volume_number
                and hint.facts.volume_number != target.publication.volume_number
            ):
                raise _reject(target, source, "The book number differs from the library edition.")
            # A generic series format can predate publication classification.
            # Specific designations, bindings and editions still identify a different copy.
            if hint.issue_type and (
                not unchanged_managed
                or hint.issue_type in {IssueType.ANNUAL, IssueType.SPECIAL}
                or kind in {IssueType.ANNUAL, IssueType.SPECIAL}
            ):
                _check_kind(target, hint.issue_type, source)
            if (
                hint.facts.edition_types
                and target.publication.edition_types
                and not set(hint.facts.edition_types).intersection(target.publication.edition_types)
            ):
                raise _reject(target, source, "The edition format differs.")
        if actual := values.issue.issue_number_text:
            if not _number_matches(actual, target) and not (
                target.verified_alternative
                and target.alternative_number
                and normalize_issue_number_text(target.alternative_number) == actual
                and (
                    exact
                    or values.publication_date_parts[0]
                    in target.matching_year_context.publication_years
                )
            ):
                raise _reject(target, source, "The issue number differs.")
            number = True
    _check_xml_fields(target, data)
    return exact or (series and number and run)


async def verify_comic(
    session: AsyncSession,
    issue: Issue,
    path: Path,
    *,
    name: str | None = None,
    direct_title: str | None = None,
    size_approved: bool = False,
) -> VerifiedComic:
    """Use file evidence, not the requested download title, as the default authority."""
    target = await load_issue_search_target(session, issue.id)
    if not target or target.series_id != issue.series_id:
        raise FileIdentityError("The library issue changed. Review the download before retrying.")
    signature = await asyncio.to_thread(build_file_identity_signature, path)
    limit = (
        await get_archive_size_limit_bytes(session)
        if path.suffix.lower() in {".cb7", ".cbr"}
        else MAX_METADATA_BYTES
    )
    embedded = False
    try:
        data = await asyncio.to_thread(read_comic_identity, path, limit, size_approved)
        if data:
            refs = tuple(dict.fromkeys(item.identity for item in data.evidence))
            matched = await check_identity_claims(session, issue, refs)
            embedded = embedded_matches(target, data, MetadataEntityKind.ISSUE in matched)
    except ManualIssueIdentityConflictError as exc:
        raise FileIdentityError(exc.detail) from exc
    except (ArchiveError, ValueError) as exc:
        raise _reject(target, "Archive", "Cannot verify the embedded identity.") from exc
    filename = filename_matches(target, name or path.name, proven=embedded)
    confidence = MatchConfidence.HIGH
    if not filename and not embedded:
        if not direct_title or not filename_matches(target, direct_title):
            raise _reject(target, "File", "Cannot verify the series and issue number.")
        confidence = MatchConfidence.MEDIUM
    proof = VerifiedComic(confidence, signature)
    await proof.recheck(path)
    return proof
