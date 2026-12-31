"""Project embedded publication formats without changing library classification."""

from pullbox.core.archive_metadata_fields import canonical_archive_format
from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
from pullbox.models.series import SeriesStatus, SeriesType
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation


def verified_count_pair(
    series: tuple[ExternalIdentityRef, ...],
    issue: tuple[ExternalIdentityRef, ...],
    archive: ArchiveMetadataReconciliation,
) -> bool:
    """Require a series and issue from the same provider, not a number or two unrelated IDs."""
    embedded = {item.identity for item in archive.evidence}
    if archive.identity_conflicts or not embedded.issubset((*series, *issue)):
        return False
    namespaces = {ref.namespace for ref in series if ref in embedded}
    return any(ref in embedded and ref.namespace in namespaces for ref in issue)


def verified_metron_pair(
    series: tuple[ExternalIdentityRef, ...],
    issue: tuple[ExternalIdentityRef, ...],
    archive: ArchiveMetadataReconciliation,
) -> bool:
    document = archive.metroninfo
    if (
        archive.identity_conflicts
        or not document.metron
        or document.metron.primary_source != IdentityNamespace.METRON
    ):
        return False
    embedded = {row.identity for row in document.evidence}
    return all(
        any(ref.namespace == IdentityNamespace.METRON and ref in embedded for ref in links)
        for links in (series, issue)
    )


def file_series_values(
    series: MetadataSnapshot, issue: MetadataSnapshot, archive: ArchiveMetadataReconciliation
) -> MetadataSnapshot:
    """Preserve local values only for this verified pair, never as a shared series edit."""
    if not verified_metron_pair(series.identities, issue.identities, archive):
        return series
    changes = {}
    if (
        series.values.volume is None
        and archive.series.volume
        and not any(o.field == "volume" and not o.embedded_documents for o in series.origins)
    ):
        changes["volume"] = archive.series.volume
    # The ID and label are a pair. Never rename Skybound or transplant a resource ID.
    metron = archive.metroninfo.metron
    if (
        series.values.publisher == "Image"
        and not any(o.field == "publisher" and o.user_override for o in series.origins)
        and metron
        and metron.publisher_id == "4"
        and metron.publisher == "Image Comics"
        and archive.comicinfo.series.publisher in {"Image", "Image Comics"}
    ):
        changes["publisher"] = metron.publisher
    if not changes:
        return series
    return series.model_copy(update={"values": series.values.model_copy(update=changes)})


def project_archive_series(snapshot: MetadataSnapshot, current: MetadataValues) -> MetadataSnapshot:
    """Validate database enums before publication; also accept pre-fix journals."""
    values = snapshot.values.model_dump()
    origins = list(snapshot.origins)
    format_value = values["series_type"]
    if format_value in {"Limited Series", "Digital Chapter"}:
        values["archive_format"] = format_value
        values["series_type"] = current.series_type
        origins = [
            origin.model_copy(update={"field": "archive_format"})
            if origin.field == "series_type"
            else origin
            for origin in origins
            if origin.field != "archive_format"
        ]
    elif format_value is not None:
        values["series_type"] = canonical_archive_format(format_value)
    try:
        if values["series_type"] is not None:
            SeriesType(values["series_type"])
        if values["status"] is not None:
            SeriesStatus(values["status"])
    except ValueError as exc:
        raise ArchiveMetadataRenderError("invalid_database_metadata") from exc
    return MetadataSnapshot.model_validate(
        {**snapshot.model_dump(), "values": values, "origins": origins}
    )


def archive_render_series(snapshot: MetadataSnapshot) -> MetadataSnapshot:
    """Use the retained embedded format only when rendering XML, never in the ORM."""
    if snapshot.values.archive_format is None:
        return snapshot
    return snapshot.model_copy(
        update={
            "values": snapshot.values.model_copy(
                update={"series_type": snapshot.values.archive_format}
            ),
            "origins": tuple(
                origin.model_copy(update={"field": "series_type"})
                if origin.field == "archive_format"
                else origin
                for origin in snapshot.origins
                if origin.field != "series_type"
            ),
        }
    )
