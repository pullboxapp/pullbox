"""Exact standalone evidence for GCD's unnumbered designation, never a number alias."""

from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import Issue
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry


def is_gcd_unnumbered(issue: ProviderIssueRead) -> bool:
    return (
        issue.source in {MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2}
        and issue.identity_namespace is IdentityNamespace.GCD
        and issue.issue_number_text == "[nn]"
    )


def _catalog(registry: MetadataSourceRegistry) -> GcdLocalSource:
    source = MetadataSource.GCD_LOCAL
    if not registry._unavailable(source):
        runtime = registry.runtime[source]
        if runtime.gcd_snapshot:
            return GcdLocalSource(runtime.gcd_snapshot)
    raise ValueError("To verify an unnumbered issue, enable a validated GCD Local catalog.")


def proof_token(registry: MetadataSourceRegistry) -> str | None:
    local = registry.runtime.get(MetadataSource.GCD_LOCAL)
    if not local or not local.gcd_snapshot or registry._unavailable(MetadataSource.GCD_LOCAL):
        return None
    snapshot = local.gcd_snapshot
    return f"{local.policy.revision}:{snapshot.sha256}:{snapshot.validated_at.isoformat()}"


async def recheck_standalone_issue(
    session: AsyncSession,
    registry: MetadataSourceRegistry,
    series_id: int,
    issue_id: int,
) -> None:
    if await session.scalar(
        select(Issue.id).where(Issue.series_id == series_id, Issue.id != issue_id).limit(1)
    ):
        raise ValueError(
            "This library series contains other issues. Review the series link "
            "before matching an unnumbered issue."
        )
    try:
        await _catalog(registry).cache_token()
    except MetadataSourceError as exc:
        raise ValueError("Revalidate GCD Local in Metadata settings, then preview again.") from exc


async def verify_unnumbered_issue(
    registry: MetadataSourceRegistry,
    candidate: ProviderIssueRead,
    local_number: str | None,
    series_year: int | None,
    *,
    store_date: date | None,
) -> None:
    catalog = _catalog(registry)
    if is_gcd_unnumbered(candidate) and local_number == "1" and series_year is not None:
        try:
            member_id = await catalog.unnumbered_issue_id(
                candidate.series_external_id,
                series_year,
                store_date=store_date if candidate.store_date in (None, store_date) else None,
            )
        except MetadataSourceError as exc:
            raise ValueError(
                "GCD Local could not verify this issue. Check the catalog in Metadata settings."
            ) from exc
        if member_id == candidate.external_id:
            return
    raise ValueError(
        "GCD lists this issue as unnumbered. To link it to library #1, GCD Local must "
        "verify the linked series as a standalone publication with this exact issue as its "
        "only base issue. Check the series link and year. If the years differ, the issue's "
        "Store date must match GCD Local's confirmed on-sale date in the GCD publication year."
    )
