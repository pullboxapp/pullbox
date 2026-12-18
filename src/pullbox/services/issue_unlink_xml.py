"""Subtract exact issue evidence. Never rewrite the shared series or infer ownership by name."""

import re
from dataclasses import replace
from xml.etree import ElementTree as ET

from pullbox.core.archive_metadata import ArchiveMetadataFiles, MetadataFile
from pullbox.core.archive_metadata_fields import archive_issue_identities
from pullbox.core.issue_notes import document_notes
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
from pullbox.core.metadata_xml import parse_metadata_xml
from pullbox.core.metroninfo_schema import validate_metroninfo_xml
from pullbox.schemas.issue_metadata_editor import EDITOR_XML_FIELDS
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.archive_metadata_preservation import preserved_roots
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.archive_metadata_rendering import (
    _SOURCES,
    ArchiveMetadataRenderError,
    RenderedArchiveMetadata,
    _identities,
    render_archive_metadata,
)
from pullbox.services.issue_unlink_library import UnlinkBlockedError


def _projection(
    series: MetadataSnapshot, issue: MetadataSnapshot, changed: set[str]
) -> tuple[ET.Element, ET.Element]:
    # Render into blank documents only. XML-only fields normally require editor
    # authority; compare these projections with the actual element before any edit.
    reviewed = frozenset(
        key
        for key in EDITOR_XML_FIELDS
        if key in changed and key != "notes" and any(o.field == key for o in issue.origins)
    )
    origins = tuple(
        o.model_copy(
            update={
                "user_override": True,
                "provider_managed": False,
                "source": None,
                "source_updated_at": None,
            }
        )
        for o in issue.origins
        if o.field in reviewed
    )
    issue = issue.model_copy(update={"origins": origins, "reference_pages": ()})
    blank = ArchiveMetadataFiles(MetadataFile("ComicInfo.xml"), MetadataFile("MetronInfo.xml"))
    result = render_archive_metadata(
        series,
        issue,
        blank,
        reviewed_xml_fields=reviewed,
        primary_identity=next(iter(archive_issue_identities(issue.identities)), None),
    )
    return (
        parse_metadata_xml(result.comicinfo, root_name="ComicInfo"),
        parse_metadata_xml(result.metroninfo, root_name="MetronInfo"),
    )


def _same(left: ET.Element | None, right: ET.Element | None) -> bool:
    if left is None or right is None:
        return left is right
    return (
        left.tag == right.tag
        and left.attrib == right.attrib
        and (left.text or "").strip() == (right.text or "").strip()
        and len(left) == len(right)
        and all(
            _same(a, b) and (a.tail or "").strip() == (b.tail or "").strip()
            for a, b in zip(left, right, strict=True)
        )
    )


def _managed_fields(root: ET.Element, old: ET.Element, new: ET.Element) -> None:
    for tag in sorted(
        {node.tag for node in (*old, *new)} - {"IDS", "Web", "URLs", "Series", "Notes", "PageCount"}
    ):
        prior, following = old.find(tag), new.find(tag)
        if _same(prior, following):
            continue
        current = root.find(tag)
        if current is None or _same(current, following):
            continue
        if len(root.findall(tag)) != 1 or not _same(current, prior):
            raise UnlinkBlockedError(
                f"{root.tag} has a different {tag} value. Review the file before unlinking."
            )
        index = list(root).index(current)
        root.remove(current)
        if following is not None:
            following.tail = current.tail
            root.insert(index, following)


def _ids(
    mi: ET.Element,
    removed: set[ExternalIdentityRef],
    series: MetadataSnapshot,
    after: MetadataSnapshot,
) -> None:
    ids = mi.find("IDS")
    if ids is None:
        return
    primary = False
    names = {v.casefold(): k for k, v in _SOURCES.items()}
    names.update(
        {
            "locg": IdentityNamespace.LOCG,
            "league of comic geeks": IdentityNamespace.LOCG,
            "comicvine": IdentityNamespace.COMICVINE,
            "gcd": IdentityNamespace.GCD,
        }
    )
    for node in ids.findall("ID"):
        ns = names.get(node.get("source", "").strip().casefold())
        if not any(r.namespace == ns for r in removed):
            continue
        if not any(
            r.namespace == ns and r.external_id == (node.text or "").strip() for r in removed
        ):
            raise ArchiveMetadataRenderError("identity_conflict")
        primary |= node.get("primary") in ("true", "1")
        ids.remove(node)
    if not len(ids):
        mi.remove(ids)
    if primary:
        parent = mi.find("Series")
        if parent is not None:
            parent.attrib.pop("id", None)
        for child in ids.findall("ID"):
            ns = names.get(child.get("source", "").strip().casefold())
            if any(
                r.namespace == ns and r.external_id == (child.text or "").strip()
                for r in archive_issue_identities(after.identities)
            ):
                child.set("primary", "true")
                if parent is not None:
                    for r in series.identities:
                        if r.namespace == ns:
                            parent.set("id", r.external_id)
                break


def _references(
    ci: ET.Element,
    mi: ET.Element,
    before: MetadataSnapshot,
    after: MetadataSnapshot,
    removed: set[ExternalIdentityRef],
    parents: set[ExternalIdentityRef],
) -> None:
    def matches(url: str) -> bool:
        if any(
            ref.namespace == IdentityNamespace.COMICVINE
            and re.fullmatch(
                rf"https?://(?:www\.)?comicvine\.gamespot\.com/[^/]+/4050-{ref.external_id}/?", url
            )
            for ref in parents
        ):
            return True
        return any(
            p.matches(url) and any(p.namespace == r.namespace for r in removed)
            for p in before.reference_pages
        ) or any(
            r.namespace == IdentityNamespace.LOCG
            and re.fullmatch(
                rf"https://leagueofcomicgeeks\.com/comic/{r.external_id}/[\w-]+/?", url
            )
            for r in removed
        )

    notes = ci.find("Notes")
    if notes is not None and notes.text:
        for ref in removed | parents:
            if ref.namespace == IdentityNamespace.COMICVINE:
                marker = "(?:cv_vol_id|cvid)" if ref in parents else "cv_issue_id"
                text = re.sub(rf"\[{marker}:{ref.external_id}\]", "", notes.text or "", flags=re.I)
                if text != notes.text:
                    notes.text = text.strip()
        if not notes.text and not len(notes):
            ci.remove(notes)
    web = ci.find("Web")
    if web is not None and web.text:
        urls = web.text.split()
        keep = [u for u in urls if not matches(u)]
        if not keep:
            ci.remove(web)
        elif keep != urls:
            web.text = " ".join(keep)
    parent = mi.find("URLs")
    if parent is not None:
        primary = False
        for child in parent.findall("URL"):
            if matches((child.text or "").strip()):
                primary |= child.get("primary") in ("1", "true")
                parent.remove(child)
        if not len(parent):
            mi.remove(parent)
        elif primary:
            for child in parent.findall("URL"):
                if any(
                    p.primary and p.matches((child.text or "").strip())
                    for p in after.reference_pages
                ):
                    child.set("primary", "true")
                    break


def unlink_documents(
    series: MetadataSnapshot,
    before: MetadataSnapshot,
    after: MetadataSnapshot,
    files: ArchiveMetadataFiles,
    series_after: MetadataSnapshot | None = None,
) -> tuple[bytes | None, bytes | None]:
    removed = set(before.identities) - set(after.identities)
    updated_series = series_after or series
    parents = set(series.identities) - set(updated_series.identities)
    if (
        (not removed and not parents)
        or not set(after.identities) <= set(before.identities)
        or not set(updated_series.identities) <= set(series.identities)
    ):
        raise ArchiveMetadataRenderError("invalid_baseline")
    archive = reconcile_archive_metadata(files, story_baseline=before)
    _identities(series, before, archive)
    if any(d.code != "unmapped_content" for d in archive.diagnostics):
        raise UnlinkBlockedError("The embedded metadata needs review before unlinking.")
    for doc in (archive.comicinfo, archive.metroninfo):
        number = doc.issue.issue_number_text
        if number and normalize_issue_number_text(number) != normalize_issue_number_text(
            before.values.issue_number_text or ""
        ):
            raise UnlinkBlockedError(
                "The comic has a different issue number. Review the file before unlinking."
            )
    preserved_roots(files)
    ci, mi = (
        parse_metadata_xml(f.payload, root_name=name, preserve_misc=True)
        if f.payload
        else ET.Element(name)
        for f, name in ((files.comicinfo, "ComicInfo"), (files.metroninfo, "MetronInfo"))
    )
    original = ET.tostring(ci), ET.tostring(mi)
    if (before.values != after.values or series.values != updated_series.values) and (
        files.comicinfo.payload or files.metroninfo.payload
    ):
        changed = {
            k
            for k in type(before.values).model_fields
            if getattr(before.values, k) != getattr(after.values, k)
        }
        old, new = _projection(series, before, changed), _projection(updated_series, after, changed)
        for root, a, b in zip((ci, mi), old, new, strict=True):
            _managed_fields(root, a, b)
            if "notes" in changed and (node := root.find("Notes")) is not None:
                notes = document_notes(root)
                if notes.prose == before.values.notes:
                    node.text = notes.replace(after.values.notes)
                    if not node.text:
                        root.remove(node)
                elif notes.prose and notes.prose != after.values.notes:
                    raise UnlinkBlockedError(
                        "The file has different notes. Review them before unlinking."
                    )
    _ids(mi, removed, updated_series, after)
    _references(ci, mi, before, after, removed, parents)
    comic = (
        files.comicinfo.payload
        if original[0] == ET.tostring(ci)
        else ET.tostring(ci, encoding="utf-8", xml_declaration=True)
    )
    metron = (
        files.metroninfo.payload
        if original[1] == ET.tostring(mi)
        else ET.tostring(mi, encoding="utf-8", xml_declaration=True)
    )
    if (comic, metron) == (files.comicinfo.payload, files.metroninfo.payload):
        return comic, metron
    if comic is None or metron is None:
        raise UnlinkBlockedError(
            "This comic needs both XML documents to remove provider data. Sync the file first."
        )
    validate_metroninfo_xml(metron)
    updated = replace(
        files,
        comicinfo=replace(files.comicinfo, payload=comic),
        metroninfo=replace(files.metroninfo, payload=metron),
    )
    check = reconcile_archive_metadata(updated, story_baseline=after)
    _identities(updated_series, after, check)
    if any(d.code != "unmapped_content" for d in check.diagnostics) or any(
        d not in archive.differences for d in check.differences
    ):
        raise ArchiveMetadataRenderError("output_disagreement")
    return comic, metron


def unlink_pair(
    series: MetadataSnapshot,
    before: MetadataSnapshot,
    after: MetadataSnapshot,
    files: ArchiveMetadataFiles,
    series_after: MetadataSnapshot | None = None,
) -> RenderedArchiveMetadata:
    ci, mi = unlink_documents(series, before, after, files, series_after)
    if not ci or not mi:
        raise ArchiveMetadataRenderError("invalid_output")
    return RenderedArchiveMetadata(ci, mi)
