"""Review competing ComicInfo documents or writer lists without choosing by position."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from pullbox.core.archive_metadata import (
    ArchiveMetadataFiles,
    MetadataFile,
    read_open_metadata_members,
)
from pullbox.core.archive_metadata_fields import normalize_comicinfo_aliases, plain_comicinfo_field
from pullbox.core.comicinfo_text import comicinfo_text_ids, descriptive_text
from pullbox.core.file_safety import FileSafetyError
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.core.metadata_xml import MetadataXmlError, parse_metadata_xml
from pullbox.schemas.issue_file_metadata import (
    ComicInfoCopies,
    ComicInfoDifference,
    ComicInfoWriterLists,
    FileMetadataPreview,
)
from pullbox.services.archive_metadata_preservation import (
    ArchiveMetadataRenderError,
    preserved_roots,
)
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_metadata_rendering import _identities

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from contextlib import AbstractContextManager
    from typing import IO
    from zipfile import ZipInfo

    from pullbox.schemas.issue_metadata_editor import ComicInfoMerge, ManagedIssueReview
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot
    from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
    from pullbox.services.issue_file_metadata import PreparedFileMetadata


def _verify_text_ids(root: ET.Element, series: MetadataSnapshot, issue: MetadataSnapshot) -> None:
    # The nested-comic reader also recognizes identifiers spanning adjacent elements.
    issue_ids, volume_ids = comicinfo_text_ids(" ".join(root.itertext()))
    for ids, entity in ((issue_ids, issue), (volume_ids, series)):
        verified = {
            i.external_id for i in entity.identities if i.namespace is IdentityNamespace.COMICVINE
        }
        if not ids <= verified:
            raise ArchiveMetadataRenderError("unverified_identity")


def _checked_root(
    files: ArchiveMetadataFiles, series: MetadataSnapshot, issue: MetadataSnapshot
) -> ET.Element:
    # Validate each original even if the user selects none of its values.
    root, _ = preserved_roots(files)
    archive = reconcile_archive_metadata(files, import_credits=issue.values.credits)
    _identities(series, issue, archive)
    if any(item.code != "unmapped_content" for item in archive.diagnostics):
        raise ArchiveMetadataRenderError("invalid_input", "ComicInfo")
    if any(not isinstance(node.tag, str) for node in root.iter()):
        raise ArchiveMetadataRenderError("unsupported_content", "ComicInfo")
    _verify_text_ids(root, series, issue)
    number = archive.comicinfo.issue.issue_number_text
    expected = issue.values.issue_number_text
    if number and (
        not expected or normalize_issue_number_text(number) != normalize_issue_number_text(expected)
    ):
        raise ArchiveMetadataRenderError("issue_number_conflict")
    return root


def _review_writer_lists(
    member: ZipInfo,
    files: ArchiveMetadataFiles,
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    merge: ComicInfoMerge | None,
) -> ComicInfoCopies | ArchiveMetadataFiles:
    payload = files.comicinfo.payload
    if not payload or files.comicinfo.diagnostics:
        raise ArchiveMetadataRenderError("invalid_input", "ComicInfo")
    signature = hashlib.sha256(b"ComicInfo.Writer")
    for data in (member.filename.encode(), payload, files.metroninfo.payload or b""):
        signature.update(hashlib.sha256(data).digest())
    digest = signature.hexdigest()
    if merge and merge.digest != digest:
        raise ArchiveMetadataRenderError("approval_changed")
    try:
        root = parse_metadata_xml(payload, root_name="ComicInfo", preserve_misc=True)
    except MetadataXmlError as exc:
        raise ArchiveMetadataRenderError("invalid_input", "ComicInfo") from exc
    _verify_text_ids(root, series, issue)
    normalize_comicinfo_aliases(root)
    writers = root.findall("Writer")
    if len(writers) != 2 or not all(plain_comicinfo_field(node) for node in writers):
        raise ArchiveMetadataRenderError("unsupported_content", "Writer")
    first, second = writers
    left, right = (first.text or "").strip(), (second.text or "").strip()
    names = dict.fromkeys(name.strip() for text in (left, right) for name in text.split(","))
    if "" in names:
        raise ArchiveMetadataRenderError("invalid_input", "Writer")
    options = {"first": left, "second": right, "combine": ", ".join(names)}
    root.remove(second)
    # Validate every alternative, including identities in the list that won't be kept.
    candidates = {}
    for key, text in options.items():
        try:
            first.text = descriptive_text(text, limit=4096)
        except ValueError as exc:
            raise ArchiveMetadataRenderError("invalid_input", "Writer") from exc
        candidate = replace(
            files, comicinfo=MetadataFile("ComicInfo.xml", 1, ET.tostring(root, encoding="utf-8"))
        )
        _checked_root(candidate, series, issue)
        candidates[key] = candidate
    if merge is None:
        return ComicInfoCopies(
            digest=digest,
            additions=[],
            conflicts=[ComicInfoWriterLists(first=left, second=right, combine=options["combine"])],
        )
    if set(merge.choices) != {"Writer"} or merge.choices["Writer"] not in candidates:
        raise ArchiveMetadataRenderError("invalid_choice")
    return candidates[merge.choices["Writer"]]


def reconcile_comicinfo_copies(
    entries: Sequence[ZipInfo],
    open_member: Callable[[ZipInfo], AbstractContextManager[IO[bytes]]],
    files: ArchiveMetadataFiles,
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    merge: ComicInfoMerge | None,
) -> ComicInfoCopies | ArchiveMetadataFiles:
    """Called on a validated ZIP at preview and again inside the staging worker."""
    docs = {}
    for entry in entries:
        name = entry.filename.replace("\\", "/")
        if name.rsplit("/", 1)[-1].casefold() != "comicinfo.xml":
            continue
        location = "nested" if "/" in name else "root"
        if (
            location in docs
            or entry.is_dir()
            or any(part in ("", ".", "..") for part in name.split("/"))
        ):
            raise ArchiveMetadataRenderError("comicinfo_layout")
        docs[location] = entry
    if files.metroninfo.entry_count > 1:
        raise ArchiveMetadataRenderError("comicinfo_layout")
    if len(docs) == files.comicinfo.entry_count == 1:
        return _review_writer_lists(next(iter(docs.values())), files, series, issue, merge)
    if set(docs) != {"root", "nested"}:
        raise ArchiveMetadataRenderError("comicinfo_layout")

    signature = hashlib.sha256()
    roots = []
    for source in ("root", "nested"):
        member = docs[source]
        single = read_open_metadata_members([member], open_member)
        roots.append(_checked_root(single, series, issue))
        signature.update(hashlib.sha256(member.filename.encode()).digest())
        signature.update(hashlib.sha256(single.comicinfo.payload or b"").digest())
    signature.update(hashlib.sha256(files.metroninfo.payload or b"").digest())
    digest = signature.hexdigest()
    if merge and merge.digest != digest:
        raise ArchiveMetadataRenderError("approval_changed")

    root, nested = roots
    additions = []
    conflicts = []
    for other in nested:
        current = root.find(other.tag)
        if current is None:
            root.append(other)
            additions.append(other.tag)
            continue
        if other.tag == "Pages":
            if [p.attrib for p in current] != [p.attrib for p in other]:
                raise ArchiveMetadataRenderError("unsupported_content", "Pages")
            continue
        left, right = (current.text or "").strip(), (other.text or "").strip()
        if left == right or not right:
            continue
        if not left:
            current.text = other.text
            additions.append(other.tag)
            continue
        if other.tag == "Number":
            # Both numbers have independently matched the exact bound issue.
            continue
        conflicts.append(ComicInfoDifference(field=other.tag, root=left, nested=right))
        if merge and merge.choices.get(other.tag) == "nested":
            current.text = other.text
    if merge is None:
        return ComicInfoCopies(
            digest=digest,
            nested_path=docs["nested"].filename,
            additions=additions,
            conflicts=conflicts,
        )
    if set(merge.choices) != {row.field for row in conflicts} or not set(
        merge.choices.values()
    ) <= {"root", "nested"}:
        raise ArchiveMetadataRenderError("invalid_choice")
    _verify_text_ids(root, series, issue)
    payload = ET.tostring(root, encoding="utf-8")
    return replace(files, comicinfo=MetadataFile("ComicInfo.xml", 1, payload))


def review_copies(
    target: ArchiveMetadataTarget,
    files: ArchiveMetadataFiles,
    editor: ManagedIssueReview,
    limit: int,
) -> PreparedFileMetadata | ArchiveMetadataFiles:
    from pullbox.services.archive_metadata_writing import validate_metadata_archive_members
    from pullbox.services.issue_file_metadata import PreparedFileMetadata
    from pullbox.services.issue_metadata_editor import issue_library_revision
    from pullbox.services.series_metadata_propagation_preview import canonical_snapshot

    bound = target.binding.metadata
    if editor.library_revision != issue_library_revision(bound):
        raise ArchiveMetadataRenderError("approval_changed")
    series = canonical_snapshot(bound.series, MetadataEntityKind.SERIES)
    issue = canonical_snapshot(bound.issues[0], MetadataEntityKind.ISSUE)
    with ZipFile(target.path) as archive:
        entries = archive.infolist()
        try:
            validate_metadata_archive_members(entries, limit, True)
        except FileSafetyError as exc:
            raise ArchiveMetadataRenderError("unsafe_comicinfo_archive") from exc
        result = reconcile_comicinfo_copies(
            entries, archive.open, files, series, issue, editor.comicinfo_merge
        )
    if isinstance(result, ArchiveMetadataFiles):
        return result
    if editor.edits or editor.file_revision or editor.series_choices:
        raise ArchiveMetadataRenderError("approval_changed")
    return PreparedFileMetadata(
        target,
        series,
        issue,
        None,
        FileMetadataPreview(
            file_id=target.binding.library_file_id,
            file_name=target.path.name,
            file_page_count=files.file_page_count,
            changes=[],
            review_key=result.digest,
            ready=False,
            unchanged=False,
            editor_direct_save=False,
            comicinfo_copies=result,
        ),
    )
