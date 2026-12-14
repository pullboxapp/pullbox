"""Explicit correction of one MetronInfo issue ID, not an identity attachment."""

import hashlib
from dataclasses import replace
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metadata_xml import parse_metadata_xml
from pullbox.core.metroninfo_schema import validate_metroninfo_xml
from pullbox.schemas.issue_file_metadata import (
    FileMetadataChange,
    FileMetadataPreview,
    ProviderIdDifference,
)
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_metadata_rendering import (
    _SOURCES,
    ArchiveMetadataRenderError,
    RenderedArchiveMetadata,
    _identities,
)
from pullbox.services.issue_metadata_editor import issue_library_revision

if TYPE_CHECKING:
    from pullbox.services.issue_file_metadata import PreparedFileMetadata


def differences(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    files: ArchiveMetadataFiles,
) -> list[ProviderIdDifference]:
    archive = reconcile_archive_metadata(files, story_baseline=issue)
    verified = set(series.identities + issue.identities)
    embedded = {item.identity for item in archive.evidence}
    if (
        archive.identity_conflicts
        or any(d.code != "unmapped_content" for d in archive.diagnostics)
        or not embedded.intersection(issue.identities)
    ):
        return []
    numbers = (
        archive.comicinfo.issue.issue_number_text,
        archive.metroninfo.issue.issue_number_text,
    )
    if any(n and normalize_issue_number_text(n) != issue.values.issue_number_text for n in numbers):
        return []
    unknown = embedded - verified
    rows = []
    for ref in sorted(unknown, key=lambda x: (x.namespace, x.entity_kind)):
        parent = next(
            (r.external_id for r in series.identities if r.namespace == ref.namespace), None
        )
        linked = next(
            (
                r.external_id
                for r in verified
                if r.namespace == ref.namespace and r.entity_kind == ref.entity_kind
            ),
            None,
        )
        is_issue = ref.entity_kind is MetadataEntityKind.ISSUE
        rows.append(
            ProviderIdDifference(
                namespace=ref.namespace.value,
                entity="issue" if is_issue else "series",
                embedded=ref.external_id,
                linked=linked,
                parent=parent,
                correctable=bool(
                    len(unknown) == 1
                    and is_issue
                    and linked
                    and parent
                    and all(numbers)
                    and ref.namespace in _SOURCES
                    and files.comicinfo.payload
                    and files.metroninfo.payload
                    and any(item.identity == ref for item in archive.metroninfo.evidence)
                    and not any(item.identity == ref for item in archive.comicinfo.evidence)
                ),
            )
        )
    return rows


def corrected_pair(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    files: ArchiveMetadataFiles,
) -> RenderedArchiveMetadata:
    rows = differences(series, issue, files)
    ci, mi = files.comicinfo.payload, files.metroninfo.payload
    if len(rows) != 1 or not rows[0].correctable or not rows[0].linked or not ci or not mi:
        raise ArchiveMetadataRenderError("identity_conflict")
    row = rows[0]
    root = parse_metadata_xml(mi, root_name="MetronInfo", preserve_misc=True)
    source = next(name for ns, name in _SOURCES.items() if ns.value == row.namespace)
    nodes = [node for node in root.findall("IDS/ID") if node.get("source") == source]
    # Keep comments, whitespace, primary flags and every unrelated byte. Reparse
    # the result and prove the only edit was to this exact, single IDS child.
    old = f">{row.embedded}</ID>".encode()
    if len(nodes) != 1 or nodes[0].text != row.embedded or mi.count(old) != 1:
        raise ArchiveMetadataRenderError("identity_conflict")
    nodes[0].text = row.linked
    output = mi.replace(old, f">{row.linked}</ID>".encode(), 1)
    actual = parse_metadata_xml(output, root_name="MetronInfo", preserve_misc=True)
    if ET.tostring(root) != ET.tostring(actual):
        raise ArchiveMetadataRenderError("identity_conflict")
    validate_metroninfo_xml(output)
    corrected = replace(files, metroninfo=replace(files.metroninfo, payload=output))
    archive = reconcile_archive_metadata(corrected, story_baseline=issue)
    _identities(series, issue, archive)
    if any(d.code != "unmapped_content" for d in archive.diagnostics):
        raise ArchiveMetadataRenderError("invalid_output")
    return RenderedArchiveMetadata(ci, output)


def prepare_id_review(
    target: ArchiveMetadataTarget, files: ArchiveMetadataFiles, editor: ManagedIssueReview
) -> "PreparedFileMetadata":
    from pullbox.services.issue_file_metadata import PreparedFileMetadata
    from pullbox.services.series_metadata_propagation_preview import (
        canonical_snapshot,
        stable_propagation_evidence,
    )

    bound = target.binding.metadata
    if (
        editor.library_revision != issue_library_revision(bound)
        or editor.edits
        or editor.series_choices
        or target.path.suffix.casefold() != ".cbz"
    ):
        raise ArchiveMetadataRenderError("approval_changed")
    series = canonical_snapshot(bound.series, MetadataEntityKind.SERIES)
    issue = canonical_snapshot(bound.issues[0], MetadataEntityKind.ISSUE)
    rows = differences(series, issue, files)
    if not rows:
        raise ArchiveMetadataRenderError("identity_conflict")
    signature = hashlib.sha256(stable_propagation_evidence(target))
    for payload in (files.comicinfo.payload, files.metroninfo.payload):
        signature.update(hashlib.sha256(payload or b"").digest())
    revision = signature.hexdigest()
    changes = []
    if editor.correct_provider_id:
        if editor.file_revision != revision:
            raise ArchiveMetadataRenderError("approval_changed")
        output = corrected_pair(series, issue, files)
        signature.update(output.metroninfo)
        row = rows[0]
        changes.append(
            FileMetadataChange(
                document="MetronInfo.xml",
                field=f"{row.namespace.upper()} issue ID",
                before=row.embedded,
                after=row.linked,
            )
        )
    return PreparedFileMetadata(
        target,
        series,
        issue,
        None,
        FileMetadataPreview(
            file_id=target.binding.library_file_id,
            file_name=target.path.name,
            file_page_count=files.file_page_count,
            changes=changes,
            review_key=signature.hexdigest(),
            ready=bool(changes),
            unchanged=not changes,
            editor_changed=bool(changes),
            editor_file_revision=revision,
            editor_direct_save=False,
            provider_ids=rows,
        ),
        effective_editor=editor,
    )
