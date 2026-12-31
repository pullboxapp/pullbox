"""The export is a projection of saved library data, not a new metadata refresh."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import (
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueCoverBrand
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_issue_prices import IssuePriceEntry
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.services.metadata_editions import write_editions
from pullbox.utilities.export_catalog import export_records, export_scope, field_groups


def test_export_inventory_separates_scopes_and_legacy_fields() -> None:
    fields = {f["key"]: f for g in field_groups() for f in g["fields"]}
    assert not {"series_type", "issue_type", "page_count", "issue_number"} & fields.keys()
    assert (
        export_scope(["series_type", "issue_type", "page_count", "issue_number"], None) == "issues"
    )
    for key in (
        "series_volume_count",
        "series_language",
        "series_imprint",
        "series_country",
        "series_publication_frequency",
        "series_monitored",
    ):
        assert "series" in fields[key]["scopes"]
    for key in (
        "issue_number_text",
        "catalog_page_count",
        "file_page_count",
        "issue_imprint",
        "prices",
        "isbn",
        "upc",
        "gtin",
        "volume_number",
        "publication_binding",
        "issue_designation",
        "cover_color",
        "interior_color",
        "issue_description",
    ):
        assert "series" not in fields[key]["scopes"]
    assert fields["series_title"]["provenance"]
    for fields_in_error in (
        ["issue_title", "issue_title_source"],
        ["series_title_source"],
        ["series_title", "file_path_source"],
    ):
        with pytest.raises(ValueError):
            export_scope(fields_in_error, "series")


@pytest.mark.asyncio
async def test_export_inheritance_protection_edition_and_exact_counts(
    db_session: AsyncSession,
) -> None:
    series = Series(
        title="Collected",
        sort_title="collected",
        language="English",
        country="United States",
        binding="hardcover",
        dimensions="Digest",
        volume_count=3,
    )
    db_session.add(series)
    await db_session.flush()
    first = Issue(
        series_id=series.id,
        issue_number=0.5,
        page_count_milli=32500,
        page_count_uncertain=True,
        legacy_number="007",
        title="A story",
        publication_date="May 2020",
    )
    other = Issue(
        series_id=series.id,
        issue_number=2,
        issue_number_text="2A",
        title="New title",
        description="From LOCG",
    )
    db_session.add_all([first, other])
    await db_session.flush()
    now = datetime.now(UTC)
    kind = MetadataEntityKind.ISSUE
    snapshot = MetadataSnapshot(
        entity_kind=kind,
        identities=(),
        values=MetadataValues(title="Previous title", description="From LOCG"),
        origins=(
            FieldOrigin(
                field="description",
                domain=field_domain(kind, "description"),
                observed_at=now,
                copied_from="locg",
                provider_managed=True,
            ),
            FieldOrigin(
                field="dimensions",
                domain=field_domain(kind, "dimensions"),
                observed_at=now,
                user_override=True,
            ),
            FieldOrigin(
                field="title",
                domain=field_domain(kind, "title"),
                observed_at=now,
                copied_from="locg",
                provider_managed=True,
            ),
        ),
    )
    db_session.add(
        IssueMetadataBaseline(
            issue_id=other.id, revision=1, snapshot_json=snapshot.model_dump_json()
        )
    )
    db_session.add(IssueCoverBrand(issue_id=first.id, position=1, name="Black Label"))
    await write_editions(
        db_session,
        {
            first.id: (
                {},
                {
                    "prices": (IssuePriceEntry(amount="3.99", currency="USD"),),
                    "isbn": "9781401238964",
                },
            )
        },
    )
    await db_session.flush()
    one, two = await export_records(
        db_session,
        [
            "series_language",
            "series_country",
            "series_volume_count",
            "issue_number_text",
            "alternative_number",
            "publication_date",
            "catalog_page_count",
            "cover_brands",
            "publication_binding",
            "dimensions",
            "dimensions_source",
            "issue_title",
            "issue_title_source",
            "issue_description",
            "issue_description_source",
            "prices",
            "isbn",
        ],
        "issues",
    )
    assert one["series_language"] == "en" and one["series_country"] == "US"
    assert one["series_volume_count"] == 3 and one["issue_number_text"] == "0.5"
    assert one["alternative_number"] == "007" and one["catalog_page_count"] == "32.5?"
    assert one["publication_date"] == "May 2020" and one["cover_brands"] == ["Black Label"]
    assert one["publication_binding"] == "Hardcover"
    assert one["dimensions"] == "Digest" and one["dimensions_source"].startswith("Series")
    assert one["prices"] == ["3.99 USD"] and one["isbn"] == "9781401238964"
    from pullbox.utilities.executors.export_library import ExportLibraryExecutor

    legacy = await ExportLibraryExecutor().build_job_context(
        db_session,
        {"scope": "issues", "fields": ["prices", "cover_brands"], "multi_value_fields": []},
    )
    assert legacy["records"][0] == {"prices": "3.99 USD", "cover_brands": "Black Label"}
    assert legacy["records"][1] == {"prices": None, "cover_brands": None}
    assert not two.get("dimensions") and two["dimensions_source"] == "Protected blank"
    assert two["issue_number_text"] == "2A"
    assert two["issue_title_source"] == "Library"
    assert two["issue_description_source"] == "LOCG"
    from pullbox.services.issue_library_editor import read_issue_library

    reopened = await read_issue_library(db_session, other.id)
    assert reopened.source_labels["title"] == two["issue_title_source"]
    assert reopened.source_labels["description"] == two["issue_description_source"]
    assert not db_session.dirty


@pytest.mark.asyncio
async def test_unlocked_custom_issue_attribution_survives_export(db_session: AsyncSession) -> None:
    from pullbox.services.issue_library_editor import read_issue_library

    series = Series(title="Test", sort_title="Test")
    db_session.add(series)
    await db_session.flush()
    issue = Issue(series_id=series.id, issue_number=1, title="My title")
    db_session.add(issue)
    await db_session.flush()
    kind = MetadataEntityKind.ISSUE
    snapshot = MetadataSnapshot(
        entity_kind=kind,
        identities=(),
        values=MetadataValues(title=issue.title),
        origins=(
            FieldOrigin(
                field="title",
                domain=field_domain(kind, "title"),
                observed_at=datetime.now(UTC),
                provider_managed=True,
            ),
        ),
    )
    db_session.add(
        IssueMetadataBaseline(
            issue_id=issue.id,
            revision=1,
            snapshot_json=snapshot.model_dump_json(),
        )
    )
    await db_session.flush()
    editor = await read_issue_library(db_session, issue.id)
    (record,) = await export_records(db_session, ["issue_title", "issue_title_source"], "issues")
    assert "title" not in editor.protected_fields
    assert editor.source_labels["title"] == record["issue_title_source"] == "Custom"


@pytest.mark.asyncio
async def test_links_require_verified_ownership_and_public_addresses(
    db_session: AsyncSession,
) -> None:
    series = Series(title="Test", sort_title="test", comicvine_id=123)
    db_session.add(series)
    await db_session.flush()
    issue = Issue(series_id=series.id, issue_number=1)
    db_session.add(issue)
    await db_session.flush()
    verified = IdentityVerificationState.VERIFIED
    reason = IdentityEvidenceKind.USER_SELECTION
    db_session.add_all(
        [
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id="123",
                verification_state=IdentityVerificationState.STALE,
                evidence_kind=reason,
            ),
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace=IdentityNamespace.GCD,
                external_id="754",
                verification_state=verified,
                evidence_kind=reason,
            ),
            IssueExternalIdentity(
                issue_id=issue.id,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id="456",
                verification_state=verified,
                evidence_kind=reason,
            ),
            IssueExternalIdentity(
                issue_id=issue.id,
                identity_namespace=IdentityNamespace.METRON,
                external_id="98",
                verification_state=verified,
                evidence_kind=reason,
                resource_url="https://metron.cloud/issue/test/?token=private",
            ),
        ]
    )
    await db_session.flush()
    rows = await export_records(
        db_session,
        [
            "series_comicvine_id",
            "series_gcd_url",
            "issue_comicvine_id",
            "issue_comicvine_url",
            "issue_metron_id",
            "issue_metron_url",
        ],
        "issues",
    )
    assert rows == [
        {
            "series_gcd_url": "https://www.comics.org/series/754/",
            "issue_comicvine_id": "456",
            "issue_comicvine_url": "https://comicvine.gamespot.com/issue/4000-456/",
            "issue_metron_id": "98",
        }
    ]
    assert await export_records(db_session, ["series_comicvine_id", "issue_comicvine_id"]) == [
        {"issue_comicvine_id": "456"}
    ]
