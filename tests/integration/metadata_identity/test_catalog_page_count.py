"""Page count provenance, refresh protection and portable XML boundaries."""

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
from pullbox.services.issue_metadata_editor import (
    IssueMetadataEditError,
    custom_issue_value,
    display_editor_value,
)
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


@pytest.mark.parametrize("text", ["-1", "32.9999", "1e2", "32??", "1000000.001", "NaN", "?"])
def test_no_rounding_or_guessing_in_editor(text):
    with pytest.raises(IssueMetadataEditError):
        custom_issue_value("page_count", text)


@pytest.mark.parametrize(
    ("text", "label"), [("0", "0"), ("0.001", "0.001"), ("32.000", "32"), ("0?", "0?")]
)
def test_page_count_round_trip(text, label):
    assert display_editor_value(custom_issue_value("page_count", text)) == label


@pytest.mark.parametrize("source", [MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2])
async def test_page_count_selection_and_clear_preserve_precision(
    identity_probe_db, monkeypatch, source
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    profile = gcd_api_normalization.issue_detail(
        {
            "id": 9000,
            "series": {"id": 2999},
            "number": "1",
            "page_count": "32.125",
            "page_count_uncertain": True,
        }
    ).model_copy(update={"source": source})

    async def runtimes(*args, **kwargs):
        return [runtime(source, revision=1)]

    async def detail(self, requested, external_id):
        assert requested == source and external_id == profile.external_id
        return MetadataFetch(status=SourceStatus.OK, data=profile)

    original = await read(factory, issue_id)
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
        "value": row.values["page_count"],
        "selection": {"source": source.value, "proof": row.proofs["page_count"]},
    }
    async with factory.begin() as session:
        await save_issue_library(session, issue_id, review(original, page_count=selection))
    async with factory() as session:
        await refresh_issue_from_sources(
            session,
            issue_id,
            gcd_api_enabled=True,
            registry=reader(
                IssueAdapter(
                    profile.model_copy(update={"page_count": 40, "page_count_choice": None})
                ),
                gcd_api_enabled=True,
            ),
        )
        await session.commit()
    result = await read(factory, issue_id)
    assert result.source_labels["page_count"] == row.label
    assert "page_count" in result.protected_fields
    assert result.values["page_count"] == "32.125?"
    async with factory.begin() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.page_count is None and issue.page_count_milli == 32125
        assert issue.page_count_uncertain is True
        await save_issue_library(
            session, issue_id, review(result, page_count=dict(source="clear", protect=True))
        )
    async with factory() as session:
        issue = await session.get(Issue, issue_id)
        assert issue.page_count_milli is None and issue.page_count_uncertain is None
        assert issue.page_count is None


@pytest.mark.parametrize("value", ["32", "32.5", "32?", "0.125?"])
async def test_special_count_mixed_save_preserves_xml_and_pages(identity_probe_db, tmp_path, value):
    _, factory, _ = identity_probe_db
    xml = "<ComicInfo><Number>50-X</Number><PageCount>30</PageCount></ComicInfo>"
    async with prepared(factory, tmp_path, comicinfo=xml) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        before = await read(factory, issue_id)
        request = review(
            before,
            title=dict(source="custom", value="New title", protect=True),
            page_count=dict(source="custom", value=value, protect=True),
        )
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue_id, editor=request)).preview
        assert preview.ready
        assert all(field.key != "page_count" for field in preview.editor_fields)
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
        assert stored.values["page_count"] == value
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert b"<PageCount>1</PageCount>" in archive.read(name)
            assert b"New title" in archive.read("MetronInfo.xml")
        async with factory() as session:
            assert (await prepare_file_metadata(session, issue_id)).preview.ready
