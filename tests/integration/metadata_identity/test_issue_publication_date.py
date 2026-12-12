"""The printed publication date is neither an XML cover date nor a store date."""

from uuid import uuid4
from zipfile import ZipFile

import pytest

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue
from pullbox.providers.metadata import gcd_api_normalization
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
from pullbox.services import issue_editor_sources
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_refresh import (
    IssueAdapter,
    reader,
    seed_gcd_link,
)
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_metadata_discovery import runtime


@pytest.mark.parametrize("source", [MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2])
async def test_publication_date_selection_and_clear_preserve_other_dates(
    identity_probe_db, monkeypatch, source
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    profile = gcd_api_normalization.issue_detail(
        {
            "id": 9000,
            "series": {"id": 2999},
            "number": "1",
            "key_date": "2009-12-00",
            "publication_date": "December 2009",
            "on_sale_date": "2009-10-21",
        }
    ).model_copy(update={"source": source})

    async def runtimes(*args, **kwargs):
        return [runtime(source, revision=1)]

    async def detail(self, requested, external_id):
        assert requested == source and external_id == profile.external_id
        return MetadataFetch(status=SourceStatus.OK, data=profile)

    initial = await read(factory, issue_id)
    async with factory.begin() as session:
        original = await save_issue_library(
            session,
            issue_id,
            review(
                initial,
                cover_date=dict(source="custom", value="2009-12-01", protect=True),
                store_date=dict(source="custom", value="2009-10-21", protect=True),
            ),
        )
    with monkeypatch.context() as patch:
        patch.setattr(issue_editor_sources, "load_source_runtime", runtimes)
        patch.setattr(issue_editor_sources.MetadataSourceRegistry, "issue", detail)
        async with factory() as session:
            comparison = await issue_editor_sources.compare_issue_sources(
                session, issue_id, remote=source == MetadataSource.GCD_API_V2, gcd_api_enabled=True
            )
    row = comparison.sources[0]
    selection = {
        "source": "custom",
        "protect": True,
        "value": row.values["publication_date"],
        "selection": {"source": source.value, "proof": row.proofs["publication_date"]},
    }
    async with factory.begin() as session:
        await save_issue_library(session, issue_id, review(original, publication_date=selection))
    async with factory() as session:
        await refresh_issue_from_sources(
            session,
            issue_id,
            gcd_api_enabled=True,
            registry=reader(IssueAdapter(profile), gcd_api_enabled=True),
        )
        await session.commit()
    result = await read(factory, issue_id)
    assert result.source_labels["publication_date"] == row.label
    assert "publication_date" in result.protected_fields
    assert result.values["cover_date"] == "2009-12-01"
    assert result.values["store_date"] == "2009-10-21"
    async with factory.begin() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.publication_date == "December 2009"
        assert issue.publication_date_iso == "2009-12"
        assert issue.publication_date_precision == "month"
        assert issue.publication_date_uncertain is False
        await save_issue_library(
            session, issue_id, review(result, publication_date=dict(source="clear", protect=True))
        )
    async with factory() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.publication_date is None and issue.publication_date_iso is None
        assert issue.publication_date_precision is None and issue.publication_date_uncertain is None


async def test_publication_date_mixed_save_does_not_project_to_xml(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        before = await read(factory, issue_id)
        request = review(
            before,
            title=dict(source="custom", value="New title", protect=True),
            publication_date=dict(source="custom", value="Winter 2009", protect=True),
        )
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue_id, editor=request)).preview
        assert preview.ready
        await write_file_metadata(
            factory,
            issue_id,
            preview.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=request,
        )
        stored = await read(factory, issue_id)
        assert stored.values["publication_date"] == "Winter 2009"
        assert "publication_date" in stored.protected_fields
        with ZipFile(path) as archive:
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                xml = archive.read(name)
                assert b"Winter 2009" not in xml and b"New title" in xml
