"""Evidence for a standalone GCD edition when the local catalog cannot answer."""

from datetime import date
from hashlib import sha256

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderSeriesRead, SourceStatus
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry

API = MetadataSource.GCD_API_V2
LOCAL_MISSES = frozenset(
    {
        SourceStatus.UNAVAILABLE,
        SourceStatus.INVALID_CONFIG,
        SourceStatus.TIMEOUT,
        SourceStatus.NOT_FOUND,
        SourceStatus.UNCONFIGURED,
        SourceStatus.DISABLED,
        SourceStatus.FEATURE_DISABLED,
        SourceStatus.EMPTY,
    }
)


class MissingEditionEvidenceError(ValueError):
    """No proof is available. Skip this source, not the other providers."""

    def __init__(self, status: SourceStatus, retry_after_seconds: int | None = None):
        self.status = status
        self.retry_after_seconds = retry_after_seconds
        super().__init__(
            "GCD could not confirm a single base printing. Check GCD access in Metadata "
            "settings or review the edition under Link provider."
        )


async def local_can_verify(catalog: GcdLocalSource | None, issue: ProviderIssueRead) -> bool:
    """A readable but disagreeing catalog is not a reason to try a weaker match."""
    if not catalog:
        return False
    try:
        result = await catalog.series(issue.series_external_id)
        if result.status is SourceStatus.NOT_FOUND:
            # Missing parent plus a known child could mean a different parent.
            # Do not bypass the local identity merely because this parent is absent.
            return (await catalog.issue(issue.external_id)).status is not SourceStatus.NOT_FOUND
    except MetadataSourceError as exc:
        if exc.status in LOCAL_MISSES:
            return False
        raise ValueError("GCD Local could not verify the linked series.") from exc
    return result.status not in LOCAL_MISSES


def verify_api_edition(
    profile: ProviderSeriesRead, issue: ProviderIssueRead, year: int, sale: date | None
) -> None:
    """Positive evidence from both endpoints, never just a filtered list of one."""
    catalog, printing = profile.edition_catalog, issue.edition_printing
    if (
        profile.source is not API
        or issue.source is not API
        or profile.identity_namespace is not IdentityNamespace.GCD
        or issue.identity_namespace is not IdentityNamespace.GCD
        or profile.external_id != issue.series_external_id
        or profile.issue_count not in (1, None)
        or profile.year_start not in (year, None)
        or profile.year_end not in (year, None)
        or (catalog and (catalog.member_id not in (issue.external_id, None)))
        or (
            printing
            and (
                printing.base_printing is False
                or printing.first_volume is False
                or printing.year not in (year, None)
            )
        )
        or (sale and issue.store_date and sale != issue.store_date)
        or (
            sale
            and issue.gcd_store_date_partial
            and not sale.isoformat().startswith(issue.gcd_store_date_partial)
        )
    ):
        raise ValueError(
            "GCD API series, issue or printing differs. Review the edition before linking."
        )
    if (
        not catalog
        or not printing
        or profile.issue_count != 1
        or catalog.member_count != 1
        or catalog.member_id != issue.external_id
        or not any(
            term.strip()
            in {"one-shot", "one shot", "graphic novel", "collected edition", "omnibus"}
            for term in (catalog.publication or "").split(";")
        )
        or profile.year_start != year
        or profile.year_end != year
        or profile.publication_choices.get("year_start_uncertain")
        or profile.publication_choices.get("year_end_uncertain")
        or printing.base_printing is not True
        or printing.first_volume is not True
        or printing.year != year
        or issue.gcd_store_date_unverified
    ):
        raise MissingEditionEvidenceError(SourceStatus.INCOMPATIBLE_RESPONSE)
    # Carry only a short-lived fingerprint through the write recheck. Cached
    # facts must pass verification again, including on link confirmation.
    facts = (
        profile.external_id,
        issue.external_id,
        issue.issue_number_text,
        year,
        catalog,
        printing,
        issue.store_date,
        issue.gcd_store_date_partial,
    )
    issue._gcd_api_proof = sha256(repr(facts).encode()).hexdigest()


async def api_parent(
    registry: MetadataSourceRegistry, identifier: str, *, cache_only: bool
) -> ProviderSeriesRead:
    unavailable = registry._unavailable(API)
    if unavailable and not (cache_only and unavailable == SourceStatus.NOT_QUERIED):
        raise MissingEditionEvidenceError(unavailable)
    if registry.read_cache and (cache_only or not registry.revalidate_reads):
        hit = await registry.read_cache.peek_series(
            API, registry.runtime[API].policy.cache_revision, identifier
        )
        if hit and hit[1].edition_catalog:
            return hit[1]
    if cache_only:
        raise MissingEditionEvidenceError(SourceStatus.NOT_QUERIED)
    result = await registry.series(API, identifier)
    if result.status is SourceStatus.INCOMPATIBLE_RESPONSE:
        raise ValueError("GCD returned a different series. Review the provider link.")
    if result.status is not SourceStatus.OK or result.data is None:
        raise MissingEditionEvidenceError(result.status, result.retry_after_seconds)
    return result.data
