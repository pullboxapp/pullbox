"""Explicit correction of one MetronInfo issue ID, not an identity attachment."""

import hashlib
import re
from dataclasses import replace
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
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


def _without_id(payload: bytes, source: str, value: str, *, primary: bool) -> bytes | None:
    """Remove one simple ID without reserializing any other part of the document."""
    root = parse_metadata_xml(payload, root_name="MetronInfo", preserve_misc=True)
    groups = root.findall("IDS")
    if len(groups) != 1:
        return None
    ids = groups[0]
    nodes = ids.findall("ID")
    matches = [node for node in nodes if node.get("source") == source]
    if len(matches) != 1:
        return None
    node = matches[0]
    if node.text != value or len(node) or node.attrib.keys() - {"source", "primary"}:
        return None
    # Resource IDs implicitly belong to the primary source. Never orphan them
    # or choose a new primary on the user's behalf.
    if primary and (len(nodes) != 1 or any("id" in child.attrib for child in root.iter())):
        return None
    spans = list(re.finditer(rb"<ID\s[^<>]*>" + re.escape(value.encode()) + rb"</ID\s*>", payload))
    if len(spans) != 1:
        return None
    span = spans[0]
    output = payload[: span.start()] + payload[span.end() :]
    index = list(ids).index(node)
    if node.tail:
        if index:
            previous = ids[index - 1]
            previous.tail = (previous.tail or "") + node.tail
        else:
            ids.text = (ids.text or "") + node.tail
    ids.remove(node)
    try:
        actual = parse_metadata_xml(output, root_name="MetronInfo", preserve_misc=True)
        if ET.tostring(root) != ET.tostring(actual):
            return None
        validate_metroninfo_xml(output)
    except MetadataXmlError:
        return None
    return output


def differences(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    files: ArchiveMetadataFiles,
) -> list[ProviderIdDifference]:
    return _review_ids(series, issue, files)[0]


def _review_ids(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    files: ArchiveMetadataFiles,
) -> tuple[list[ProviderIdDifference], bytes | None]:
    archive = reconcile_archive_metadata(files, story_baseline=issue)
    verified = set(series.identities + issue.identities)
    embedded = {item.identity for item in archive.evidence}
    if (
        archive.identity_conflicts
        or any(d.code != "unmapped_content" for d in archive.diagnostics)
        or not embedded.intersection(issue.identities)
    ):
        return [], None
    numbers = (
        archive.comicinfo.issue.issue_number_text,
        archive.metroninfo.issue.issue_number_text,
    )
    if any(n and normalize_issue_number_text(n) != issue.values.issue_number_text for n in numbers):
        return [], None
    unknown = embedded - verified
    verified_pair = any(
        parent.namespace == member.namespace and parent in embedded and member in embedded
        for parent in series.identities
        for member in issue.identities
    )
    removal = None
    mi = files.metroninfo.payload
    metron = archive.metroninfo.metron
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
        isolated = (
            len(unknown) == 1
            and is_issue
            and all(numbers)
            and ref.namespace in _SOURCES
            and bool(files.comicinfo.payload and mi)
            and any(item.identity == ref for item in archive.metroninfo.evidence)
            and not any(item.identity == ref for item in archive.comicinfo.evidence)
        )
        primary = bool(metron and metron.primary_source == ref.namespace and is_issue)
        if isolated and linked is None and verified_pair and mi and metron:
            removal = _without_id(mi, _SOURCES[ref.namespace], ref.external_id, primary=primary)
        rows.append(
            ProviderIdDifference(
                namespace=ref.namespace.value,
                entity="issue" if is_issue else "series",
                embedded=ref.external_id,
                linked=linked,
                parent=parent,
                correctable=bool(isolated and linked and parent),
                removable=removal is not None,
                primary=primary,
            )
        )
    return rows, removal


def corrected_pair(
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    files: ArchiveMetadataFiles,
    *,
    remove: bool = False,
) -> RenderedArchiveMetadata:
    rows, removal = _review_ids(series, issue, files)
    ci, mi = files.comicinfo.payload, files.metroninfo.payload
    if len(rows) != 1 or not ci or not mi:
        raise ArchiveMetadataRenderError("identity_conflict")
    if remove:
        if removal is None:
            raise ArchiveMetadataRenderError("identity_conflict")
        output = removal
    else:
        output = _replace_id(mi, rows[0])
    corrected = replace(files, metroninfo=replace(files.metroninfo, payload=output))
    archive = reconcile_archive_metadata(corrected, story_baseline=issue)
    _identities(series, issue, archive)
    if any(d.code != "unmapped_content" for d in archive.diagnostics):
        raise ArchiveMetadataRenderError("invalid_output")
    return RenderedArchiveMetadata(ci, output)


def _replace_id(mi: bytes, row: ProviderIdDifference) -> bytes:
    if not row.correctable or not row.linked:
        raise ArchiveMetadataRenderError("identity_conflict")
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
    return output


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
    if editor.identity_write:
        if editor.file_revision != revision:
            raise ArchiveMetadataRenderError("approval_changed")
        output = corrected_pair(series, issue, files, remove=editor.remove_provider_id)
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
