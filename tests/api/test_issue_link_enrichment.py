"""Fill only library gaps for the individual issue the operator confirms."""

import sys
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.providers.metadata.metron import MetronSource
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
from pullbox.services.character_registry import cast
from pullbox.services.metadata_baselines import load_metadata_baseline
from tests.api.test_issue_metadata_links import preview, url
from tests.api.test_metadata_sources_api import csrf, policy
from tests.api.test_series_metadata_links import confirmation
from tests.unit.test_metadata_source_reads import issue_row

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]


@pytest.mark.parametrize("change", [None, "expired", "wrong_parent", "wrong_number", "other_issue"])
async def test_individual_link_reuses_only_exact_detail_without_another_api_request(
    authenticated_client, sec_db, monkeypatch, change
):
    client = authenticated_client
    configured = await client.put(
        "/api/v1/metadata/sources/metron_api",
        json=policy(credential="synthetic-token"),
        headers=csrf(client),
    )
    assert configured.status_code == 200
    async with sec_db.begin() as session:
        series = Series(title="Existing", sort_title="existing")
        session.add(series)
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace="metron",
                external_id="42",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        issue = Issue(
            series_id=series.id,
            issue_number=50,
            issue_number_text="50-X",
            title="Keep title",
            status=IssueStatus.OWNED,
            manual_skip=True,
        )
        sibling = Issue(series_id=series.id, issue_number=51)
        session.add_all([issue, sibling])
        await session.flush()
        pk, sibling_id, sid = issue.id, sibling.id, series.id

    calls = []

    async def detail(self, external_id, *, validator=None):
        calls.append(external_id)
        return MetadataFetch(
            status=SourceStatus.OK,
            data=issue_row(
                title="Provider title",
                description="A new summary",
                page_count=32,
                cover_date=date(2025, 2, 1),
                content_rating="Teen",
                list_choices={"characters": ("Jor-El",)},
                resource_ids={"characters": ("100",)},
            ),
        )

    monkeypatch.setattr(MetronSource, "issue", detail)
    review = await preview(client, pk)
    assert review.status_code == 200, review.text
    async with sec_db.begin() as session:
        assert (await session.get(Issue, pk)).description is None
        cached = await session.scalar(
            select(MetadataProviderCacheEntry).where(
                MetadataProviderCacheEntry.provider_name == "metron_api"
            )
        )
        assert cached is not None
        if change == "expired":
            await session.delete(cached)
        elif change:
            replacement = {
                "wrong_parent": {"series_external_id": "999"},
                "wrong_number": {"issue_number_text": "50-B"},
                "other_issue": {"external_id": "999"},
            }[change]
            cached.payload = {**cached.payload, "data": {**cached.payload["data"], **replacement}}

    for replayed in (False, True):
        result = await client.post(
            url(pk) + "/confirm", json=confirmation(review.json()), headers=csrf(client)
        )
        assert result.status_code == 200, result.text
        assert result.json()["replayed"] is replayed
        if not replayed:
            receipt = result.json()
        else:
            assert not result.json().get("filled_fields")
    assert calls == ["123"]
    async with sec_db() as session:
        linked = await session.scalar(select(IssueExternalIdentity))
        assert (linked.issue_id, linked.external_id) == (pk, "123")
        assert [c.external_id for c in await cast(session, pk)] == (["100"] if not change else [])
        assert (await session.get(Series, sid)).description is None
        assert (await session.get(Issue, sibling_id)).description is None
        saved = await session.get(Issue, pk)
        assert (saved.title, saved.issue_number_text) == ("Keep title", "50-X")
        assert saved.manual_skip and saved.status == IssueStatus.OWNED
        assert saved.content_rating is None
        snapshot = await load_metadata_baseline(session, Kind.ISSUE, pk)
        if change is None:
            assert (saved.description, saved.page_count, saved.release_date) == (
                "A new summary",
                32,
                date(2025, 2, 1),
            )
            assert snapshot.revision == 1
            assert {
                o.field for o in snapshot.snapshot.origins if o.source == MetadataSource.METRON_API
            } == {"description", "cover_date", "page_count"}
        else:
            assert saved.description is saved.page_count is saved.release_date is snapshot is None
    assert receipt["filled_fields"] == (0 if change else 3)
    assert receipt["fill_skipped"] is bool(change)
