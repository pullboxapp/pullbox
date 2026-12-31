"""A series link fills library gaps from verified catalog rows, not number guesses."""

import os
import sys
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import func, select

from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Issue, Series
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import (
    MetadataDomain,
    MetadataFetch,
    MetadataPage,
    SourceStatus,
)
from pullbox.services import metadata_enrichment
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    load_metadata_baseline,
)
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_links import confirmation, preview, url
from tests.api.test_series_metadata_links import link_target as _link_target
from tests.unit.test_metadata_discovery import row
from tests.unit.test_metadata_source_reads import issue_row

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]
provider_target = _link_target


@pytest.mark.parametrize(("available", "cleared"), [(True, False), (False, False), (True, True)])
async def test_series_link_fills_only_verified_gaps_once(
    authenticated_client, sec_db, provider_target, monkeypatch, available, cleared
):
    sid = provider_target
    sale = date(2025, 2, 4)
    async with sec_db.begin() as session:
        first = Issue(series_id=sid, issue_number=1, title="My title", store_date=sale)
        session.add_all([first, Issue(series_id=sid, issue_number=2)])
        if cleared:
            await session.flush()
            prior = MetadataSnapshot(
                identities=(),
                entity_kind=Kind.ISSUE,
                values=MetadataValues(issue_number_text="1", page_count=30),
                origins=(
                    FieldOrigin(
                        field="description",
                        domain=MetadataDomain.CORE,
                        observed_at=datetime.now(UTC),
                        user_override=True,
                    ),
                ),
            )
            session.add(
                IssueMetadataBaseline(
                    issue_id=first.id, revision=1, snapshot_json=prior.model_dump_json()
                )
            )

    calls = []

    async def profile(self, source, external_id):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=row(source, external_id).model_copy(
                update={"year_start": 2025, "publisher": "Image", "issue_count": 2}
            ),
        )

    async def catalog(self, source, external_id, *, page=1):
        calls.append(page)
        if not available:
            return MetadataFetch(status=SourceStatus.RATE_LIMITED)
        entries = [
            issue_row(
                external_id=str(100 + n),
                issue_number_text=str(n),
                issue_number_key=str(n),
                store_date=sale,
                title="Another title",
                description="Missing summary",
                page_count=32,
            )
            for n in (1, 2)
        ]
        return MetadataFetch(status=SourceStatus.OK, data=MetadataPage(results=entries, total=2))

    async def no_detail(*args, **kwargs):
        pytest.fail("Linking must not start per-issue lookups")

    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    monkeypatch.setattr(MetadataSourceRegistry, "issue", no_detail)
    review = await preview(authenticated_client, sid)
    assert review.status_code == 200, review.text
    for replay in (False, True):
        result = await authenticated_client.post(
            url(sid) + "/confirm",
            json=confirmation(review.json()),
            headers=csrf(authenticated_client),
        )
        assert result.status_code == 200, result.text
        assert result.json()["replayed"] is replay
        if not replay:
            receipt = result.json()
        else:
            assert not result.json().get("filled_fields")

    assert calls == [1]
    async with sec_db() as session:
        series = await session.get(Series, sid)
        assert series.title == "Existing series" and series.path == "/kept/original"
        assert series.year_start == (2025 if available else None)
        assert (series.publisher_id is not None) == available
        first, other = list(await session.scalars(select(Issue).order_by(Issue.issue_number)))
        assert first.title == "My title" and first.store_date == sale
        assert first.description == ("Missing summary" if available and not cleared else None)
        assert first.page_count == (32 if available and not cleared else None)
        assert other.title is other.description is other.page_count is other.store_date is None
        assert await load_metadata_baseline(session, Kind.ISSUE, other.id) is None
        saved = await load_metadata_baseline(session, Kind.ISSUE, first.id)
        if cleared:
            assert saved.revision == 2
            assert saved.snapshot == prior.model_copy(
                update={
                    "identities": (
                        ExternalIdentityRef(IdentityNamespace.METRON, Kind.ISSUE, "101"),
                    )
                }
            )
        elif available:
            assert saved.revision == 1
            assert {
                o.field for o in saved.snapshot.origins if o.source == MetadataSource.METRON_API
            } == {"description", "page_count"}
        else:
            assert saved is None
    assert receipt["filled_fields"] == (2 if cleared else 4 if available else 0)


@pytest.mark.parametrize("conflict", [False, True])
async def test_large_series_keeps_links_but_never_partial_fills(
    authenticated_client, sec_db, provider_target, monkeypatch, conflict
):
    sid = provider_target
    sale = date(2025, 2, 4)
    async with sec_db.begin() as session:
        session.add_all(
            Issue(series_id=sid, issue_number=n, store_date=sale) for n in range(1, 202)
        )

    async def catalog(self, source, external_id, *, page=1):
        rows = [
            issue_row(
                external_id=str(n),
                issue_number_text=str(n),
                issue_number_key=str(n),
                store_date=sale,
                page_count=32,
            )
            for n in range(100 * (page - 1) + 1, min(100 * page + 1, 202))
        ]
        return MetadataFetch(
            status=SourceStatus.OK,
            data=MetadataPage(results=rows, total=201, next_page=page + 1 if page < 3 else None),
        )

    sizes = []
    save = metadata_enrichment.save_metadata_baselines

    async def write(session, writes, *, workflow):
        assert workflow == "enrich"
        sizes.append(len(writes))
        if conflict and len(sizes) == 2:
            raise MetadataBaselineConflictError("Concurrent edit")
        return await save(session, writes, workflow=workflow)

    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    monkeypatch.setattr(metadata_enrichment, "save_metadata_baselines", write)
    review = await preview(authenticated_client, sid)
    result = await authenticated_client.post(
        url(sid) + "/confirm", json=confirmation(review.json()), headers=csrf(authenticated_client)
    )
    assert result.status_code == 200, result.text
    assert result.json()["issue_links"]["linked"] == 201
    assert len(sizes) == 2 and max(sizes) <= 200
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(IssueExternalIdentity)) == 201
        assert await session.scalar(select(func.count(Issue.page_count))) == (
            0 if conflict else 201
        )
        assert await session.scalar(select(func.count()).select_from(IssueMetadataBaseline)) == (
            0 if conflict else 201
        )
        assert (await session.get(Series, sid)).year_start == (None if conflict else 1986)
    assert result.json()["filled_fields"] == (0 if conflict else 203)
    assert result.json()["fill_skipped"] is conflict
