"""Bind a publisher correction to this comic's Metron document and GCD Local issue."""

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.publisher_names import PublisherNames
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.issue_file_metadata import FileMetadataConflict, PublisherIdRemoval
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.archive_series_metadata import verified_publisher_pair
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState
from pullbox.services.publisher_registry import publisher_names


def _gcd_id(entity: RefreshEntityState) -> str | None:
    ids = [ref.external_id for ref in entity.identities if ref.namespace == IdentityNamespace.GCD]
    return ids[0] if len(ids) == 1 else None


async def verified_publisher_change(
    session: AsyncSession, state: SeriesRefreshState, archive: ArchiveMetadataReconciliation
) -> PublisherIdRemoval | None:
    metron = archive.metroninfo.metron
    publisher = state.series.values.publisher
    if (
        not metron
        or not metron.publisher_id
        or not metron.publisher
        or not publisher
        or metron.publisher == publisher
        or not verified_publisher_pair(state.series, state.issues[0], archive)
    ):
        return None
    series_id, issue_id = _gcd_id(state.series), _gcd_id(state.issues[0])
    policy = next((p for p in state.policies if p.source == MetadataSource.GCD_LOCAL), None)
    if not (
        series_id and issue_id and policy and policy.enabled and not policy.configuration_status
    ):
        return None
    try:
        snapshot = await active_snapshot(session)
        if not snapshot or snapshot.path != policy.settings.database_path:
            return None
        names = await publisher_names(session)
        await session.commit()
        if await GcdLocalSource(snapshot).verified_cover_brand(
            series_id, issue_id, metron.publisher, publisher, names
        ):
            return PublisherIdRemoval(
                id=metron.publisher_id, brand=metron.publisher, publisher=publisher
            )
    except (MetadataSourceError, ValidationError):
        return None
    return None


def describe_publisher_choices(
    conflicts: list[FileMetadataConflict],
    archive: ArchiveMetadataReconciliation,
    change: PublisherIdRemoval | None,
    names: PublisherNames,
) -> None:
    metron = archive.metroninfo.metron
    row = next((c for c in conflicts if c.key == "series.publisher"), None)
    if not row:
        return
    row.label = "Publisher"
    library = next((o.value for o in row.options if o.source == "library"), "")
    if library and (change or not metron or not metron.publisher_id):
        for option in row.options:
            if (
                option.source != "library"
                and option.value
                and names.same(library, option.value)
                and names.split(library)[1] == names.split(option.value)[1]
                and not (change and option.value == change.brand)
            ):
                option.equivalent_to = "library"
    if not metron or not metron.publisher_id or not metron.publisher:
        return
    for option in row.options:
        if option.value != metron.publisher and not (change and option.value == change.publisher):
            option.selectable = False
    if change:
        row.recommended_source = "library"
        row.note = (
            f"GCD Local lists {change.brand} as a cover brand of {change.publisher}. "
            f"Choosing {change.publisher} requires confirmation to remove {change.brand} "
            f"publisher ID {change.id} from MetronInfo.xml."
        )
    else:
        row.note = (
            "The embedded publisher has an ID. Pullbox could not verify a matching cover brand "
            "and parent publisher. Check the Metron and GCD links and the GCD Local catalog."
        )
