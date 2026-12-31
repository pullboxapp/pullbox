"""Evidence for correcting a stale physical binding, never for acquiring an edition."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import TYPE_CHECKING

from pullbox.core.archive_metadata_fields import (
    ARCHIVE_FORMATS,
    COMICINFO_FORMAT_ALIASES,
    canonical_archive_format,
)
from pullbox.core.import_publication import publication_hint
from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.core.metadata_xml import parse_metadata_xml
from pullbox.core.publication import normalize
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.services.manual_import_identity import verified_identities
from pullbox.services.metadata_baselines import load_metadata_baselines
from pullbox.services.publication_classification import classification, import_publications
from pullbox.services.rescan_checksums import current_digest
from pullbox.services.search_matching import release_identifiers
from pullbox.services.search_targets import load_issue_search_target

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.archive_metadata import ArchiveMetadataFiles
    from pullbox.schemas.issue_file_metadata import FileMetadataSource
    from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
    from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
    from pullbox.services.manual_import_identity import VerifiedIdentities
    from pullbox.services.search_targets import IssueSearchTarget

FORMAT_PATHS = {"ComicInfo/Format[1]", "MetronInfo/Series[1]/Format[1]"}
_BINDINGS = {"hardcover": "hardcover", "tpb": "trade_paperback"}
_LABELS = {
    label: value for key, value in _BINDINGS.items() for label in (key, ARCHIVE_FORMATS[key])
}
_PROTECTED = {
    "binding",
    "publication_binding",
    "edition_format",
    "series_type",
    "issue_type",
    "archive_format",
}
FORMAT_EVIDENCE = _PROTECTED | {
    "publication_type",
    "publishing_format",
    "publication_edition",
    "issue_designation",
}


async def verified_edition_source(
    session: AsyncSession, target: ArchiveMetadataTarget, archive: ArchiveMetadataReconciliation
) -> FileMetadataSource | None:
    """Keep a more specific format in the file only when the saved evidence agrees."""
    from pullbox.services.archive_series_metadata import verified_count_pair
    from pullbox.services.issue_file_metadata_review import identified_comicinfo
    from pullbox.services.series_metadata_propagation_preview import canonical_snapshot

    state = target.binding.metadata
    parent, member = state.series, state.issues[0]
    kind = parent.values.series_type
    ci = archive.comicinfo.series.series_type
    mi = archive.metroninfo.series.series_type
    if not ci or not mi or parent.values.archive_format or target.binding.publication_format:
        return None
    label = COMICINFO_FORMAT_ALIASES.get(ci, canonical_archive_format(ci))
    pair = kind, label, canonical_archive_format(mi)
    if pair not in {
        ("standard", "one_shot", "one_shot"),
        ("standard", "Limited Series", "standard"),
        ("volume", "tpb", "tpb"),
    }:
        return None
    for entity in (parent, member):
        if FORMAT_EVIDENCE.intersection(entity.overrides) or (
            entity.baseline
            and any(o.user_override and o.field in FORMAT_EVIDENCE for o in entity.baseline.origins)
        ):
            return None
    if not verified_count_pair(
        parent.identities, member.identities, archive
    ) or not identified_comicinfo(
        state, archive, canonical_snapshot(member, MetadataEntityKind.ISSUE)
    ):
        return None
    series = await session.get(Series, parent.local_id)
    if not series:
        return None
    # No legacy defaults: Standard/Volume is not proof of a format or binding.
    facts = await classification(session, series, member.local_id, issue_type=member.issue_type)
    if (
        facts.conflicts
        or facts.issue_designation not in (None, "regular")
        or facts.edition_types
        or any(
            facts.sources.get(k) == "import"
            for k in ("binding", "publication_type", "publishing_format")
        )
    ):
        return None
    if kind == "volume":
        if facts.publication_type == "collected_edition" and facts.binding in {
            "softcover",
            "trade_paperback",
        }:
            return "MetronInfo.xml"
    elif facts.publication_type == "single_issue":
        if (
            label == "one_shot"
            and facts.publishing_format == "one_shot"
            and parent.values.issue_count == 1
        ):
            return "MetronInfo.xml"
        if label == "Limited Series" and facts.publishing_format == "limited_series":
            return "ComicInfo.xml"
    return None


async def binding_proofs(
    session: AsyncSession,
    series: Series,
    targets: Iterable[IssueSearchTarget],
    index: VerifiedIdentities,
) -> dict[int, str]:
    """Batch the extra evidence only for provider-backed HC/TPB candidates."""
    kind = series.series_type
    wanted = _BINDINGS.get(kind)
    if not wanted:
        return {}
    candidates = {
        t.issue_id: t
        for t in targets
        if t.publication.binding == wanted
        and "binding" not in t.publication.conflicts
        and t.publication.sources.get("binding") not in {None, "legacy", "library", "import"}
    }
    if not candidates:
        return {}
    run = MetadataEntityKind.SERIES
    member = MetadataEntityKind.ISSUE
    shared = (await load_metadata_baselines(session, run, {series.id})).get(series.id)
    issues = await load_metadata_baselines(session, member, set(candidates))
    observations = await import_publications(session, set(candidates))
    proofs = {}
    for iid, target in candidates.items():
        values = {
            row["binding"] for row in observations.get(iid, {}).values() if row.get("binding")
        }
        locked = False
        for baseline in (shared, issues.get(iid)):
            if not baseline:
                continue
            snap = baseline.snapshot
            if snap.values.archive_format:
                locked = True
            for origin in snap.origins:
                if origin.field not in _PROTECTED:
                    continue
                if origin.user_override:
                    locked = True
                if origin.field not in {"binding", "edition_format", "publication_binding"}:
                    continue
                label = getattr(snap.values, origin.field)
                if not label:
                    continue
                binding = normalize(binding=label).binding
                if origin.managed_source:
                    provider = origin.managed_source.identity_namespace
                elif origin.provider_managed and origin.copied_from == "locg":
                    provider = IdentityNamespace.LOCG
                else:
                    locked = True
                    continue
                if binding and binding != wanted:
                    locked = True
                elif binding and any(
                    ref.namespace == provider and index.owners.get(ref) == baseline.local_id
                    for ref in snap.identities
                ):
                    values.add(binding)
        if locked or values != {wanted}:
            continue
        # A changed provider link or newly supplied barcode invalidates an old preview.
        ids = [
            (entity, ns, index.saved.get((entity, local, ns)))
            for entity, local in ((run, series.id), (member, iid))
            for ns in IdentityNamespace
        ]
        evidence = (series.id, iid, kind, target.isbn, target.upc, ids)
        proofs[iid] = hashlib.sha256(json.dumps(evidence).encode()).hexdigest()
    return proofs


def stale_binding(
    path: Path,
    target: IssueSearchTarget,
    archive: ArchiveMetadataReconciliation,
    index: VerifiedIdentities,
) -> bool:
    """Only plain, mutually consistent format labels may be corrected."""
    wanted = target.publication.binding
    if path.suffix.lower() != ".cbz" or archive.identity_conflicts:
        return False
    refs = {e.identity for e in archive.evidence}
    if not any(ref.entity_kind == MetadataEntityKind.ISSUE for ref in refs):
        return False
    for ref in refs:
        owner = target.issue_id if ref.entity_kind == MetadataEntityKind.ISSUE else target.series_id
        if index.owners.get(ref) != owner:
            return False
    if publication_hint(path.stem).facts.binding not in (None, wanted):
        return False
    # The matching engine normally ignores codes with no library counterpart.
    # Here even an unverified printed identifier needs review.
    markers = re.findall(r"\b(?:ISBN|UPC|GTIN)\b", path.stem.upper())
    codes = list(release_identifiers(target, {path.name}))
    if len(markers) != len(codes) or any(
        not code or code != expected for _, expected, _, code in codes
    ):
        return False
    labels = set()
    for doc, location in (
        (archive.files.comicinfo, "Format"),
        (archive.files.metroninfo, "Series/Format"),
    ):
        if doc.diagnostics or doc.entry_count > 1:
            return False
        if not doc.payload:
            continue
        root = parse_metadata_xml(doc.payload, root_name=doc.name.removesuffix(".xml"))
        nodes = root.findall(location)
        if len(nodes) > 1:
            return False
        if nodes:
            raw = (nodes[0].text or "").strip()
            kind = COMICINFO_FORMAT_ALIASES.get(raw, raw)
            labels.add(_LABELS.get(kind))
        for node in root.findall("GTIN"):
            for code in list(node) or [node]:
                literal = (code.text or "").strip()
                if not (
                    (target.isbn and barcode_gtin("isbn", literal) == target.isbn)
                    or (target.upc and exact_cover_code(literal) == target.upc)
                ):
                    return False
    return len(labels) == 1 and None not in labels and wanted not in labels


async def _current(
    session: AsyncSession, file: LibraryFile, issue_id: int
) -> tuple[IssueSearchTarget, VerifiedIdentities, str] | None:
    if (
        file.issue_id != issue_id
        or file.storage_mode != LibraryFileStorageMode.MANAGED
        or file.file_format != FileFormat.CBZ
        or (file.naming_snapshot or {}).get("publication")
    ):
        return None
    issue = await session.get(Issue, issue_id)
    if not issue or issue.status != IssueStatus.OWNED:
        return None
    series = await session.get(Series, issue.series_id, populate_existing=True)
    target = await load_issue_search_target(session, issue_id)
    if not series or not target:
        return None
    index = await verified_identities(session, series.id)
    proof = (await binding_proofs(session, series, [target], index)).get(issue_id)
    return (target, index, proof) if proof else None


async def still_verified(
    session: AsyncSession, file_id: int, issue_id: int, digest: str, proof: str
) -> bool:
    file = await session.get(LibraryFile, file_id, populate_existing=True)
    if not file or await current_digest(session, file) != digest:
        return False
    evidence = await _current(session, file, issue_id)
    return bool(evidence and evidence[2] == proof)


async def inspect_binding(
    session: AsyncSession, target: ArchiveMetadataTarget, files: ArchiveMetadataFiles
) -> str | None:
    from pullbox.services.archive_metadata_publication import verified_source_digest
    from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
    from pullbox.services.download_identity import FileIdentityError, embedded_matches

    bound = target.binding
    kind = bound.metadata.series.values.series_type
    if (
        kind not in _BINDINGS
        or bound.publication_format
        or bound.metadata.series.values.archive_format
    ):
        return None
    file = await session.get(LibraryFile, bound.library_file_id)
    if not file or not (digest := await current_digest(session, file)):
        return None
    evidence = await _current(session, file, bound.metadata.issues[0].local_id)
    if not evidence:
        return None
    book, index, proof = evidence
    if book.publication.binding != _BINDINGS[kind]:
        return None
    await session.commit()
    archive = await asyncio.to_thread(reconcile_archive_metadata, files)
    if not await asyncio.to_thread(stale_binding, target.path, book, archive, index):
        return None
    try:
        embedded_matches(book, archive, True, unchanged_managed=True, reconcile_binding=True)
    except FileIdentityError:
        return None
    return proof if await verified_source_digest(target) == digest else None
