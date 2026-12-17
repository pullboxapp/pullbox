"""Interactive refresh only: verified LOCG issues and complete series catalogs."""

from datetime import date
from unittest.mock import call

import pytest
from sqlalchemy import select, update

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import (
    CatalogPage,
    IssueDetails,
    LocgPausedError,
    Publication,
    SeriesHit,
    SeriesPage,
)
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from tests.api.test_locg_editor import linked as linked
from tests.api.test_metadata_sources_api import csrf, policy

pytest_plugins = ["conftest_security"]
DAY = date(2026, 3, 11)


@pytest.fixture
async def book(linked, sec_db):
    reader, editor = linked
    iid = int(editor.split("/")[4])
    async with sec_db.begin() as db:
        sid = (await db.get(Issue, iid)).series_id
        series = await db.get(Series, sid)
        series.issue_count = 1
        series.monitored = False
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=178012, title="Absolute Batman", publisher="DC", year=2024),),
        total=1,
    )
    return reader, sid, iid


async def refresh(client, sid):
    return await client.post(f"/api/v1/series/{sid}/refresh", headers=csrf(client))


async def refresh_issue(client, iid):
    return await client.post(f"/api/v1/issues/{iid}/refresh-metadata", headers=csrf(client))


def pages(reader):
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=178012,
            offset=0,
            total=4,
            more=True,
            items=(
                Publication(id=1511525, title="Absolute Batman #18", store_date=DAY),
                Publication(id=1511526, title="Absolute Batman #18", variant_of=1511525),
            ),
        ),
        CatalogPage(
            series_id=178012,
            offset=2,
            total=4,
            items=(
                Publication(
                    id=19,
                    title="Absolute Batman #19",
                    slug="batman-19",
                    store_date=date(2026, 4, 8),
                ),
                Publication(id=20, title="Absolute Batman Annual #1"),
            ),
        ),
    ]


async def test_refresh_resumes_catalog_before_refreshing_metadata(
    book, authenticated_client, sec_db
):
    reader, sid, iid = book
    pages(reader)
    url = f"/api/v1/series/{sid}/refresh"
    headers = {**csrf(authenticated_client), "X-Pullbox-Catalog-Steps": "1"}
    result = await authenticated_client.post(url, headers=headers)
    assert result.status_code == 202
    progress = result.json()["catalog_progress"]
    assert (progress["checked"], progress["total"], progress["parent_id"]) == (2, 4, "178012")
    reader.catalog.assert_awaited_once_with(178012, 0)
    reader.series.assert_not_awaited()
    async with sec_db() as db:
        assert (await db.get(Series, sid)).issue_count == 1
        assert (await db.get(Issue, iid)).store_date is None
    result = await authenticated_client.post(url, headers=headers)
    assert result.status_code == 200 and result.json()["issue_count"] == 2
    assert reader.catalog.await_args_list == [call(178012, 0), call(178012, 2)]
    reader.series.assert_awaited_once()
    reader.issue_details.assert_not_awaited()


async def test_refresh_complete_catalog_is_idempotent_without_issue_requests(
    book, authenticated_client, sec_db
):
    reader, sid, iid = book
    for _ in range(2):
        pages(reader)
        result = await refresh(authenticated_client, sid)
        assert result.status_code == 200, result.text
        assert result.json()["issue_count"] == 2
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert state.series.values.publisher == "DC"
        assert state.series.values.year_start == 2024
        original = await db.get(Issue, iid)
        assert original.store_date == DAY and original.status == IssueStatus.OWNED
        assert original.title == "Keep me"
        new = (await db.scalars(select(Issue).where(Issue.series_id == sid, Issue.id != iid))).one()
        assert (new.issue_number_text, new.status) == ("19", IssueStatus.SKIPPED)
        assert new.store_date == date(2026, 4, 8)
        identity = (
            await db.scalars(
                select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == new.id)
            )
        ).one()
        assert identity.external_id == "19" and identity.verification_state == "verified"
        assert identity.resource_url.endswith("/comic/19/batman-19")
    reader.issue_details.assert_not_awaited()
    assert reader.catalog.await_args_list == [call(178012, 0), call(178012, 2)] * 2
    assert reader.series.await_count == 2


async def test_issue_refresh_checks_upstream_even_with_a_cached_verified_pair(
    book, authenticated_client, sec_db
):
    reader, sid, iid = book
    url = f"/api/v1/issues/{iid}/metadata-links"
    assert (await authenticated_client.get(url)).json()["can_refresh"]
    for _ in range(2):
        result = await refresh_issue(authenticated_client, iid)
        assert result.status_code == 200, result.text
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        member = state.issues[0]
        assert member.values.page_count == 28 and member.values.store_date == DAY
        assert (
            member.values.title == "Keep me"
            and (await db.get(Issue, iid)).status == IssueStatus.OWNED
        )
        assert {o.field for o in member.baseline.origins if o.copied_from == "locg"} == {
            "store_date",
            "page_count",
        }
    assert reader.issue_details.await_count == 2
    reader.series.assert_not_awaited()


async def test_no_lookup_when_every_eligible_field_has_local_data(
    book, authenticated_client, sec_db
):
    reader, _, iid = book
    async with sec_db.begin() as db:
        issue = await db.get(Issue, iid)
        issue.page_count = 48
        issue.store_date = DAY
        issue.description = "My summary"
    result = await refresh_issue(authenticated_client, iid)
    assert result.status_code == 200, result.text
    assert not reader.mock_calls


async def test_denied_issue_refresh_never_falls_back_to_expired_comparison(
    book, authenticated_client, sec_db, sec_app
):
    from datetime import UTC, datetime, timedelta

    from pullbox.models.metadata_identity import IssueProviderObservation
    from pullbox.providers.metadata.locg import LocgDeniedError, LocgDiscovery
    from tests.api.test_locg_editor import fetch

    reader, _, iid = book
    editor = f"/api/v1/issues/{iid}/metadata-editor"
    assert (await fetch(authenticated_client, editor))["values"]["page_count"] == "28"
    async with sec_db.begin() as db:
        old = await db.scalar(select(IssueProviderObservation))
        old.checked_at = datetime.now(UTC) - timedelta(days=31)
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    reader.issue_details.side_effect = LocgDeniedError(403, "LOCG returned HTTP 403.")
    result = await refresh_issue(authenticated_client, iid)
    assert result.status_code == 409 and "403" in result.text, result.text
    async with sec_db() as db:
        issue = await db.get(Issue, iid)
        assert issue.page_count is None and issue.store_date is None


@pytest.mark.parametrize(
    "problem", ["paused", "missing", "renumbered", "duplicate", "unlinked", "stale"]
)
async def test_incomplete_or_inconsistent_series_never_appends(
    book, authenticated_client, sec_db, problem
):
    reader, sid, iid = book
    pages(reader)
    first, last = list(reader.catalog.side_effect)
    if problem == "unlinked":
        async with sec_db.begin() as db:
            await db.execute(
                update(IssueExternalIdentity)
                .where(IssueExternalIdentity.issue_id == iid)
                .values(verification_state="stale")
            )
    if problem == "stale":

        async def changed(parent, offset):
            if offset:
                async with sec_db.begin() as db:
                    (await db.get(Issue, iid)).title = "Changed while loading"
            return last if offset else first

        reader.catalog.side_effect = changed
    elif problem == "paused":
        reader.catalog.side_effect = [first, LocgPausedError(450)]
    else:
        current = first.items[0]
        if problem == "renumbered":
            current = current.model_copy(update={"title": "Absolute Batman #17"})
        if problem == "duplicate":
            current = current.model_copy(update={"title": "Absolute Batman #19"})
        if problem == "missing":
            current = current.model_copy(update={"id": 901})
        reader.catalog.side_effect = [
            first.model_copy(
                update={
                    "items": (current, first.items[1].model_copy(update={"variant_of": current.id}))
                }
            ),
            last,
        ]
    result = await refresh(authenticated_client, sid)
    assert result.status_code == 409, result.text
    assert "LOCG" in result.text or "changed" in result.text
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert len(state.issues) == 1 and state.series.values.publisher is None
        assert state.issues[0].values.store_date is None
    reader.issue_details.assert_not_awaited()


async def test_disabled_reader_never_uses_locg(book, authenticated_client, sec_app):
    reader, sid, iid = book
    sec_app.state.locg_discovery = None
    url = f"/api/v1/issues/{iid}/metadata-links"
    assert not (await authenticated_client.get(url)).json()["can_refresh"]
    assert (await refresh(authenticated_client, sid)).status_code == 409
    assert (await refresh_issue(authenticated_client, iid)).status_code == 409
    assert not reader.mock_calls


async def test_noninteractive_calls_never_request_locg(
    book, sec_db, unauthenticated_client, sec_api_key
):
    from pullbox.services.metadata_scheduled_refresh import refresh_scheduled_series
    from pullbox.services.metadata_series_refresh import SeriesRefreshError

    reader, sid, _ = book
    result = await unauthenticated_client.post(
        f"/api/v1/series/{sid}/refresh", headers={"X-API-Key": sec_api_key}
    )
    assert result.status_code == 409, result.text
    async with sec_db() as db:
        with pytest.raises(SeriesRefreshError, match="complete issue catalog"):
            await refresh_scheduled_series(db, sid)
    assert not reader.mock_calls


async def test_equal_number_is_not_a_link_and_never_duplicates(book, authenticated_client, sec_db):
    reader, sid, _ = book
    pages(reader)
    async with sec_db.begin() as db:
        db.add(Issue(series_id=sid, issue_number=19, issue_number_text="19", title="My issue"))
    result = await refresh(authenticated_client, sid)
    assert result.status_code == 200, result.text
    assert "#19" in str(result.json()["notices"])
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid)
        assert len(state.issues) == 2
        same = next(i for i in state.issues if i.values.issue_number_text == "19")
        assert (
            not same.identities and same.values.title == "My issue" and not same.values.store_date
        )
    reader.issue_details.assert_not_awaited()


async def test_preserve_locked_blanks_and_do_not_refresh_edition_choices(
    book, authenticated_client, sec_db
):
    reader, sid, iid = book
    client = authenticated_client
    url = f"/api/v1/issues/{iid}/metadata-editor/library"
    original = (await client.get(url)).json()
    edited = await client.patch(
        url,
        json={
            "library_revision": original["revision"],
            "edits": {
                "page_count": {"source": "custom", "value": "32", "protect": True},
                "store_date": {"source": "clear", "protect": True},
            },
        },
        headers=csrf(client),
    )
    assert edited.status_code == 200, edited.text
    reader.issue_details.return_value = IssueDetails(
        description="Summary",
        page_count=48,
        release_date="2026-03-11",
        edition_format="Digital",
        price="$2.99",
    )
    result = await refresh_issue(client, iid)
    assert result.status_code == 200, result.text
    pages(reader)
    assert (await refresh(client, sid)).status_code == 200
    async with sec_db() as db:
        item = (await read_series_refresh_state(db, sid, issue_ids=(iid,))).issues[0]
        assert item.values.page_count == 32 and item.values.store_date is None
        assert item.values.description == "Summary" and item.values.edition_format is None
        assert not item.values.prices


async def test_changed_issue_link_rolls_back(book, authenticated_client, sec_db):
    reader, _, iid = book

    async def relink(*args):
        async with sec_db.begin() as db:
            link = await db.scalar(select(IssueExternalIdentity))
            link.revision += 1
        return IssueDetails(page_count=48)

    reader.issue_details.side_effect = relink
    result = await refresh_issue(authenticated_client, iid)
    assert result.status_code == 409 and "changed" in result.text, result.text
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).page_count is None


@pytest.fixture
async def mixed(book, authenticated_client, sec_db):
    _, sid, iid = book
    enabled = await authenticated_client.put(
        "/api/v1/metadata/sources/metron_api",
        json=policy(credential="synthetic-token"),
        headers=csrf(authenticated_client),
    )
    assert enabled.status_code == 200
    async with sec_db.begin() as db:
        attrs = dict(
            identity_namespace="metron",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="42", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="123", **attrs))
    return book


async def test_no_eligible_locg_detail_cannot_hide_another_providers_failure(
    mixed, authenticated_client, sec_db, monkeypatch
):
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry

    reader, _, iid = mixed
    async with sec_db.begin() as db:
        issue = await db.get(Issue, iid)
        issue.description, issue.page_count, issue.store_date = "Existing", 32, DAY

    async def offline(self, source, external_id):
        return MetadataFetch(status=SourceStatus.TIMEOUT)

    monkeypatch.setattr(MetadataSourceRegistry, "issue", offline)
    result = await refresh_issue(authenticated_client, iid)
    assert result.status_code == 409 and "Metron" in result.text
    assert not reader.mock_calls


@pytest.mark.parametrize("paused", [True, False])
async def test_prefer_metron_keep_working_when_locg_paused(
    mixed, authenticated_client, sec_db, monkeypatch, paused
):
    from pullbox.schemas.metadata_sources import MetadataFetch, MetadataPage, SourceStatus
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import row
    from tests.unit.test_metadata_source_reads import issue_row

    reader, sid, iid = mixed
    client = authenticated_client

    data = issue_row(issue_number_text="18", issue_number_key="18", page_count=36)

    async def metron(self, source, external_id):
        return MetadataFetch(status=SourceStatus.OK, data=data)

    async def catalog(self, source, external_id, *, page=1):
        return MetadataFetch(status=SourceStatus.OK, data=MetadataPage(results=[data], total=1))

    async def profile(self, source, external_id):
        return MetadataFetch(
            status=SourceStatus.OK,
            data=row(source).model_copy(update={"publisher": "Metron publisher", "issue_count": 1}),
        )

    monkeypatch.setattr(MetadataSourceRegistry, "issue", metron)
    monkeypatch.setattr(MetadataSourceRegistry, "issues", catalog)
    monkeypatch.setattr(MetadataSourceRegistry, "series", profile)
    if paused:
        reader.catalog.side_effect = LocgPausedError(200)
    else:
        pages(reader)
    result = await refresh(client, sid)
    assert result.status_code == 200, result.text
    assert ("paused" in str(result.json()["notices"])) == paused
    reader.issue_details.assert_not_awaited()
    result = await refresh_issue(client, iid)
    assert result.status_code == 200, result.text
    assert ("paused" in str(result.json()["notices"])) == paused
    async with sec_db() as db:
        state = await read_series_refresh_state(db, sid, issue_ids=(iid,))
        assert state.series.values.publisher == "Metron publisher"
        assert state.issues[0].values.page_count == 36
        assert (state.issues[0].values.store_date == DAY) == (not paused)
