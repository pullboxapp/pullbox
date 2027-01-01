"""Explicit descriptive choices from inspected values, never identity overrides."""

from datetime import UTC, date, datetime
from typing import cast

from pullbox.core.archive_metadata_fields import (
    COMICINFO_FORMAT_ALIASES,
    archive_issue_title,
    archive_language_code,
    canonical_archive_format,
    comicinfo_credits,
    comicinfo_credits_match,
    xml_credits,
)
from pullbox.core.languages import language_label
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.core.metadata_plain_text import plain_description
from pullbox.core.publisher_names import PublisherNames
from pullbox.core.publisher_relationships import is_brand_label, is_imprint_label
from pullbox.schemas.issue_file_metadata import (
    FileMetadataChoices,
    FileMetadataConflict,
    FileMetadataField,
    FileMetadataOption,
    FileMetadataSource,
)
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.services.archive_metadata_binding import ArchiveMetadataBinding
from pullbox.services.archive_metadata_preservation import (
    ArchiveMetadataRenderError,
    preserved_roots,
)
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.archive_metadata_rendering import series_title_matches
from pullbox.services.archive_series_metadata import project_archive_series, verified_count_pair
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState

_FIELDS = {
    "series": (
        "title",
        "sort_title",
        "publisher",
        "language",
        "year_start",
        "volume",
        "series_type",
        "issue_count",
    ),
    "issue": ("title", "description", "cover_date", "store_date", "credits"),
}


def _display(value: object) -> str:
    if value is None:
        return "Not set"
    if isinstance(value, tuple):
        return "\n".join(f"{item.name} ({item.role})" for item in value)
    return value.isoformat() if isinstance(value, date) else str(value)


def _equal(
    field: str,
    source: FileMetadataSource,
    old: object,
    new: object,
    archive: ArchiveMetadataReconciliation,
) -> bool:
    if field == "language" and isinstance(new, str):
        new = archive_language_code(new) or new
    if field == "series_type":
        old = canonical_archive_format(str(old)) if old is not None else None
        new = canonical_archive_format(str(new)) if new is not None else None
    if field == "credits" and source == "ComicInfo.xml" and isinstance(new, tuple):
        return isinstance(old, tuple) and comicinfo_credits_match(
            old,
            new,
            legacy_artist=archive.files.legacy_artist_projection,
            unpaired=not archive.files.metroninfo.payload,
        )
    if field == "credits" and source == "MetronInfo.xml" and isinstance(new, tuple):
        return old == xml_credits(new)
    return old == new


def _verified_source(
    state: RefreshEntityState, proposed: MetadataSnapshot, field: str
) -> MetadataSource | None:
    baseline = state.baseline
    value = getattr(state.values, field)
    if (
        baseline is None
        or value is None
        or field in state.overrides
        or value != getattr(baseline.values, field)
        or value != getattr(proposed.values, field)
    ):
        return None
    source = next((o.source for o in baseline.origins if o.field == field), None)
    if source is None or not any(o.field == field and o.source == source for o in proposed.origins):
        return None
    return (
        source
        if any(
            ref.namespace == source.identity_namespace and ref in baseline.identities
            for ref in state.identities
        )
        else None
    )


def _billing(credits: tuple[MetadataCredit, ...] | None) -> set[tuple[str, str]]:
    return {(c.name, role) for c in credits or () for role in c.role.split(", ")}


def _credit_labels(pairs: set[tuple[str, str]]) -> list[str]:
    return [f"{name} ({role})" if role else name for name, role in sorted(pairs)]


def identified_comicinfo(
    metadata: SeriesRefreshState, archive: ArchiveMetadataReconciliation, issue: MetadataSnapshot
) -> bool:
    """Bind descriptive repairs to the exact file issue, parent and designation."""
    member = metadata.issues[0]
    title = metadata.series.values.title
    ci, mi = archive.comicinfo, archive.metroninfo
    if not title or not member.values.issue_number_text or archive.identity_conflicts:
        return False
    evidence = {item.identity for item in ci.evidence}
    if not any(
        ref in evidence and parent in evidence and ref.namespace == parent.namespace
        for ref in member.identities
        for parent in metadata.series.identities
    ):
        return False
    for document in (ci, mi) if archive.files.metroninfo.entry_count else (ci,):
        if (
            document.issue.issue_number_text != member.values.issue_number_text
            or not document.series.title
            or not series_title_matches(document.series.title, title, issue, archive)
            or not any(item.identity in member.identities for item in document.evidence)
        ):
            return False
    return True


def identified_paired_summary(
    metadata: SeriesRefreshState, archive: ArchiveMetadataReconciliation, issue: MetadataSnapshot
) -> bool:
    """Allow matching summaries to share an issue ID only under the same verified parent."""
    member = metadata.issues[0]
    title = metadata.series.values.title
    ci, mi = archive.comicinfo, archive.metroninfo
    if (
        not ci.issue.description
        or ci.issue.description != mi.issue.description
        or not title
        or not member.values.issue_number_text
        or not verified_count_pair(metadata.series.identities, member.identities, archive)
    ):
        return False
    for document in (ci, mi):
        if (
            document.issue.issue_number_text != member.values.issue_number_text
            or not document.series.title
            or not series_title_matches(document.series.title, title, issue, archive)
        ):
            return False
    left = {item.identity for item in ci.evidence}
    right = {item.identity for item in mi.evidence}
    return any(
        parent in left and parent in right and parent.namespace == ref.namespace
        for parent in metadata.series.identities
        for ref in member.identities
        if ref in left or ref in right
    )


def has_unconfirmed_billing(
    metadata: SeriesRefreshState, archive: ArchiveMetadataReconciliation, issue: MetadataSnapshot
) -> bool:
    """Route extra ComicInfo roles to the issue registry check, not a series-only write."""
    saved, embedded = issue.values.credits, archive.comicinfo.issue.credits
    return bool(
        saved
        and embedded
        and identified_comicinfo(metadata, archive, issue)
        and _billing(embedded) - _billing(comicinfo_credits(saved, existing=embedded))
    )


def comicinfo_credit_additions(
    metadata: SeriesRefreshState, archive: ArchiveMetadataReconciliation, issue: MetadataSnapshot
) -> list[str]:
    """Only extend a ComicInfo-only roster from the saved, authoritative roster."""
    member = metadata.issues[0]
    ci = archive.comicinfo
    source = _verified_source(member, issue, "credits")
    embedded, saved = ci.issue.credits, issue.values.credits
    if (
        not embedded
        or not saved
        or archive.files.legacy_artist_projection
        or not identified_comicinfo(metadata, archive, issue)
        or not member.baseline
        or saved != member.values.credits
        or saved != member.baseline.values.credits
        or not (
            source or any(o.field == "credits" and o.user_override for o in member.baseline.origins)
        )
    ):
        return []
    if archive.files.metroninfo.entry_count:
        # A second document needs its own verified issue anchor. Never replace
        # an existing credit container, even one with no readable names.
        mi = archive.metroninfo
        if (
            not source
            or mi.issue.credits
            or preserved_roots(archive.files)[1].find("Credits") is not None
        ):
            return []
    projected = comicinfo_credits(saved, existing=embedded)
    existing, current = _billing(embedded), _billing(xml_credits(saved))
    if (
        not existing
        or not existing <= _billing(projected)
        or not current - existing
        or len({c.name.casefold() for c in saved}) != len(saved)
        or any(not c.role or "," in c.name for c in (*saved, *embedded))
    ):
        return []
    return _credit_labels(current - existing)


def additive_credits(
    metadata: SeriesRefreshState, archive: ArchiveMetadataReconciliation, issue: MetadataSnapshot
) -> list[str]:
    """Compare whole credited names and roles, not the positions of XML elements."""
    member = metadata.issues[0]
    source = _verified_source(member, issue, "credits")
    saved = issue.values.credits
    ci = archive.comicinfo.issue.credits
    mi = archive.metroninfo.issue.credits
    previous, current = _billing(mi), _billing(xml_credits(saved or ()))
    if (
        not source
        or not saved
        or not mi
        or not ci
        or archive.identity_conflicts
        or any(o.field == "credits" and o.user_override for o in issue.origins)
        or not any(r.namespace == source.identity_namespace for r in metadata.series.identities)
        or archive.comicinfo.issue.issue_number_text != member.values.issue_number_text
        or archive.metroninfo.issue.issue_number_text != member.values.issue_number_text
        or not comicinfo_credits_match(ci, mi, legacy_artist=False)
        or len({c.name.casefold() for c in saved}) != len(saved)
        or not previous < current
    ):
        return []
    evidence = {e.identity for e in archive.metroninfo.evidence}
    if not any(
        parent in evidence and ref in evidence and parent.namespace == ref.namespace
        for parent in metadata.series.identities
        for ref in member.identities
    ):
        return []
    _, root = preserved_roots(archive.files)
    container = root.find("Credits")
    if (
        container is None
        or len(container.findall("Credit")) != len(mi)
        or any("id" in node.attrib for node in container.iter())
    ):
        return []
    return _credit_labels(current - previous)


def review_credit_losses(
    member: RefreshEntityState,
    archive: ArchiveMetadataReconciliation,
    issue: MetadataSnapshot,
    conflicts: list[FileMetadataConflict],
) -> list[str]:
    """Use full typed values; preview paths shift whenever an earlier name is added."""
    library = member.values.credits
    ci = archive.comicinfo.issue.credits
    mi = archive.metroninfo.issue.credits

    def losses(chosen: tuple[MetadataCredit, ...] | None) -> list[str]:
        visible = comicinfo_credits(
            chosen or (), existing=ci, legacy_artist=archive.files.legacy_artist_projection
        )
        # XML projection aliases do not delete a file credit. Keep the library
        # comparison exact so replacing a specific database role still warns.
        existing = (
            _billing(library) | _billing(ci) | (_billing(mi) - _billing(xml_credits(chosen or ())))
        )
        return _credit_labels(existing - _billing(chosen) - _billing(visible))

    for row in conflicts:
        if row.key != "issue.credits":
            continue
        sources = {"library": library, "ComicInfo.xml": ci, "MetronInfo.xml": mi}
        for option in row.options:
            option.credit_removals = losses(sources[option.source])
        # A narrow suggestion, not a selection: keep a separately billed editor
        # when the rest of ComicInfo matches the old Artist projection exactly.
        if row.combined_value and library and ci and not mi:
            projected = _billing(comicinfo_credits(library, legacy_artist=True, existing=ci))
            extra = _billing(ci) - projected
            names = {c.name.casefold() for c in library}
            row.suggest_combine = (
                bool(projected)
                and projected < _billing(ci)
                and all(role == "editor" and name.casefold() not in names for name, role in extra)
            )
        return []
    return losses(issue.values.credits)


PUBLISHER_PATHS = frozenset({"ComicInfo/Publisher[1]", "MetronInfo/Publisher[1]/Name[1]"})


def verified_publisher_alias(
    metadata: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    proposed: MetadataSnapshot,
    issue: MetadataSnapshot,
    names: PublisherNames,
) -> bool:
    """Normalize verified spellings and previously accepted publisher relationships."""
    parent, member = metadata.series, metadata.issues[0]
    value = parent.values.publisher
    baseline = parent.baseline
    ci, mi = archive.comicinfo, archive.metroninfo
    if (
        not value
        or not baseline
        or baseline.values.publisher != value
        or proposed.values.publisher != value
        or "publisher" in parent.overrides
        or any(o.field == "publisher" and o.user_override for o in baseline.origins)
        or not ci.series.title
        or not parent.values.title
        or (
            ci.series.title != parent.values.title
            and not series_title_matches(ci.series.title, parent.values.title, issue, archive)
        )
        or not ci.issue.issue_number_text
        or ci.issue.issue_number_text != member.values.issue_number_text
        or archive.identity_conflicts
        or not any(
            ref in baseline.identities and ref.namespace == issue_ref.namespace
            for ref in parent.identities
            for issue_ref in member.identities
        )
        or (mi.metron and mi.metron.publisher_id and mi.series.publisher != value)
    ):
        return False
    # A compound label can carry imprint information even when the parent matches.
    labels = {label for label in (ci.series.publisher, mi.series.publisher) if label}
    if not labels - {value} or any(names.split(label)[1] for label in labels | {value}):
        return False
    root, metron = preserved_roots(archive.files)
    # An accepted parent/label relationship applies only to this identified
    # comic. Never make an imprint or a cover brand a global publisher alias.
    different = {label for label in labels if not names.same(label, value)}
    if different:
        if _verified_source(
            parent, proposed, "publisher"
        ) != MetadataSource.GCD_LOCAL or not identified_comicinfo(metadata, archive, issue):
            return False
        brands = next((o.publisher_brands for o in baseline.origins if o.field == "publisher"), ())
        if not all(is_brand_label(value, brands, label) for label in different):
            imprint = parent.values.imprint
            if (
                not imprint
                or imprint != baseline.values.imprint
                or not all(is_imprint_label(names, value, imprint, label) for label in different)
            ):
                return False
            for existing in (
                member.values.imprint,
                root.findtext("Imprint"),
                metron.findtext("Publisher/Imprint"),
            ):
                if existing and existing != imprint and names.split(existing) != (value, imprint):
                    return False
    volume = root.findtext("Volume")
    return volume is None or volume.strip() in {
        str(v) for v in (parent.values.volume, parent.values.year_start) if v
    }


def verified_comicinfo_corrections(
    metadata: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
) -> frozenset[str]:
    """Recognize known projections in an otherwise identified, unpaired ComicInfo."""
    ci = archive.comicinfo
    parent, member = metadata.series, metadata.issues[0]
    if (
        archive.files.metroninfo.payload is not None
        or not ci.series.title
        or ci.series.title != parent.values.title
        or not ci.issue.issue_number_text
        or ci.issue.issue_number_text != member.values.issue_number_text
        or not any(
            ref.namespace == parent_ref.namespace
            for ref in member.identities
            for parent_ref in parent.identities
        )
        or archive.identity_conflicts
    ):
        return frozenset()
    fields = set()
    if (
        ci.issue.cover_date is not None
        and ci.issue.cover_date == member.values.store_date
        and ci.issue.cover_date != member.values.cover_date
        and (source := _verified_source(member, issue, "store_date")) is not None
        and source == _verified_source(member, issue, "cover_date")
        and any(ref.namespace == source.identity_namespace for ref in parent.identities)
    ):
        fields.add("issue.cover_date")
    if {ci.series.publisher, parent.values.publisher} == {"DC", "DC Comics"} and _verified_source(
        parent, series, "publisher"
    ) is not None:
        fields.add("series.publisher")
    if fields:
        root, _ = preserved_roots(archive.files)
        volume = root.findtext("Volume")
        if volume is not None and volume.strip() not in {
            str(v) for v in (parent.values.volume, parent.values.year_start) if v
        }:
            return frozenset()
    return frozenset(fields)


def review_metadata_fields(
    binding: ArchiveMetadataBinding | SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    choices: FileMetadataChoices,
    *,
    managed_format_choice: bool = False,
) -> tuple[MetadataSnapshot, MetadataSnapshot, list[FileMetadataConflict]]:
    """A choice names a source; its actual value comes only from this bound read."""
    conflicts: list[FileMetadataConflict] = []
    snapshots = {"series": series, "issue": issue}
    seen: set[str] = set()
    metadata = binding.metadata if isinstance(binding, ArchiveMetadataBinding) else binding
    for kind, fields in _FIELDS.items():
        current = metadata.series if kind == "series" else metadata.issues[0]
        snapshot = snapshots[kind]
        values = snapshot.values.model_dump()
        origins = {item.field: item for item in snapshot.origins}
        for field in fields:
            key = cast("FileMetadataField", f"{kind}.{field}")
            options: dict[FileMetadataSource, object] = {"library": getattr(current.values, field)}
            if kind == "series" and field == "series_type" and current.values.archive_format:
                options["library"] = current.values.archive_format
            for source, document in (
                ("ComicInfo.xml", archive.comicinfo),
                ("MetronInfo.xml", archive.metroninfo),
            ):
                old = getattr(getattr(document, kind), field)
                if old is not None:
                    options[cast("FileMetadataSource", source)] = old
            proposed = getattr(snapshot.values, field)
            if kind == "issue" and field == "title":
                proposed = archive_issue_title(snapshot.values.title)
            if kind == "issue" and field == "description":
                if field not in current.overrides:
                    options["library"] = plain_description(
                        current.baseline, current.values.description
                    )
                proposed = plain_description(snapshot, snapshot.values.description)
            if kind == "series" and field == "series_type" and snapshot.values.archive_format:
                proposed = snapshot.values.archive_format
            disagrees = any(
                source != "library" and not _equal(field, source, old, proposed, archive)
                for source, old in options.items()
            )
            # Partial ComicInfo dates are evidence, but not a selectable complete date.
            parts = archive.comicinfo.publication_date_parts
            if kind == "issue" and field == "cover_date" and any(p is not None for p in parts):
                new = (
                    (proposed.year, proposed.month, proposed.day)
                    if isinstance(proposed, date)
                    else (None, None, None)
                )
                disagrees = disagrees or (
                    proposed is not None
                    and any(
                        old is not None and old != value
                        for old, value in zip(parts, new, strict=True)
                    )
                )
            if (
                kind == "series"
                and field in {"title", "sort_title"}
                and isinstance(proposed, str)
                and all(
                    isinstance(old, str)
                    and (
                        old.strip() == proposed.strip()
                        or (
                            field == "title" and series_title_matches(old, proposed, issue, archive)
                        )
                    )
                    for source, old in options.items()
                    if source != "library"
                )
            ):
                disagrees = False
            if not disagrees:
                continue
            seen.add(key)
            selected = choices.get(key)
            allowed = {
                source for source in options if field != "issue_count" or source == "library"
            }
            if kind == "series" and field in {"title", "sort_title"}:
                allowed = {source for source in allowed if options[source]}
            if selected is not None and selected not in allowed:
                raise ArchiveMetadataRenderError("invalid_choice", field)
            display = [
                FileMetadataOption(
                    source=source,
                    value=language_label(value)
                    if field == "language" and isinstance(value, str)
                    else _display(value),
                    selectable=source in allowed,
                )
                for source, value in options.items()
            ]
            if (
                kind == "issue"
                and field == "cover_date"
                and "ComicInfo.xml" not in options
                and any(p is not None for p in parts)
            ):
                display.append(
                    FileMetadataOption(
                        source="ComicInfo.xml",
                        value="-".join(str(p) if p is not None else "?" for p in parts),
                        selectable=False,
                    )
                )
            conflicts.append(
                FileMetadataConflict(
                    key=key,
                    label="Embedded format"
                    if field == "series_type"
                    else f"{kind.title()} {field.replace('_', ' ')}",
                    options=display,
                    selected=selected,
                    note="Issue count comes from the library catalog; file counts cannot change it."
                    if field == "issue_count"
                    else (
                        "Choose the format for this comic file. This does not change "
                        "the library's publication type or binding."
                    )
                    if field == "series_type"
                    else "",
                )
            )
            if selected is not None:
                values[field] = options[selected]
                if kind == "series" and field == "series_type":
                    if managed_format_choice and selected == "ComicInfo.xml":
                        raw = str(options[selected])
                        values[field] = COMICINFO_FORMAT_ALIASES.get(raw, raw)
                    values["archive_format"] = None
                    origins.pop("archive_format", None)
                origins[field] = FieldOrigin(
                    field=field,
                    domain=field_domain(snapshot.entity_kind, field),
                    observed_at=datetime.now(UTC),
                    user_override=True,
                )
        snapshots[kind] = MetadataSnapshot.model_validate(
            {
                **snapshot.model_dump(),
                "values": values,
                "origins": tuple(origins.values()),
            }
        )
    if {key for key in choices if not key.startswith("xml.")} - seen:
        raise ArchiveMetadataRenderError("choices_changed")
    assert snapshots["series"].entity_kind is MetadataEntityKind.SERIES
    return (
        project_archive_series(snapshots["series"], metadata.series.values),
        snapshots["issue"],
        conflicts,
    )
