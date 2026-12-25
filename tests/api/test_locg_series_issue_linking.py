"""Only a complete LOCG catalog plus independent evidence may link existing issues."""

import json
from datetime import date
from unittest.mock import call

import pytest
from sqlalchemy import select, update

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
)
from pullbox.providers.metadata.locg import CatalogPage, LocgPausedError, Publication
from tests.api.test_locg_links import post, release, search, seed_releases
from tests.api.test_locg_links import target as target
from tests.api.test_metadata_sources_api import csrf

pytest_plugins = ["conftest_security"]

DAY = date(2011, 2, 9)


@pytest.mark.parametrize(
    "problem",
    [None, "date", "parent", "slug", "variant", "number", "no_catalog_date", "other_id", "title"],
)
def test_incomplete_weekly_release_is_not_an_identity_veto_or_proof(problem):
    from pullbox.providers.metadata.locg import SeriesHit
    from pullbox.services.locg_issue_linking import _Library, _proof
    from pullbox.services.locg_releases import ReleaseIndex
    from pullbox.services.series_issue_linking import LibraryMember

    parent = SeriesHit(id=42, title="Book", year=2011)
    row = Publication(
        id=74,
        title="Book #1A",
        store_date=None if problem == "no_catalog_date" else DAY,
        slug="book-1a",
    )
    saved = LibraryMember(1, "1A", None, None, None, DAY, IssueType.ISSUE)
    library = _Library((1, 1), {"locg": "42"}, [saved], {1: {"metron": "78"}})
    overrides = {
        "date": {"store_date": "2011-02-10"},
        "slug": {"locg_url": "https://leagueofcomicgeeks.com/comic/74/other-1a"},
        "variant": {"is_variant": True},
        "number": {"issue_number": "2"},
        "other_id": {"metron_issue_id": 79},
        "title": {"title": "Another Book #1A"},
    }
    partial = release(
        locg_series_id=None,
        series={"title": "Book", "locg_series_id": 43 if problem == "parent" else None},
        **overrides.get(problem, {}),
    )
    index = ReleaseIndex(parent, [partial])
    assert index.base("1A") is None
    assert bool(_proof(library, saved, row, index)) is (problem is None)


async def prepare(db):
    async with db.begin() as session:
        series = await session.scalar(select(Series).where(Series.title == "Existing"))
        first = await session.scalar(select(Issue).where(Issue.series_id == series.id))
        first.store_date = DAY
        sibling = Issue(
            series_id=series.id,
            issue_number=1,
            issue_number_text="1",
            title="Keep me",
            status=IssueStatus.SKIPPED,
        )
        session.add(sibling)
        await session.flush()
        return first.id, sibling.id


async def test_series_link_pauses_and_resumes_after_restart_without_partial_matches(
    target, authenticated_client, sec_db, sec_app
):
    from pullbox.providers.metadata.locg import LocgDiscovery
    from pullbox.services.locg_cache import LocgStore

    reader, series, _ = target
    reader.spacing_remaining = 18
    first, _ = await prepare(sec_db)
    await seed_releases(sec_db, release())
    client = authenticated_client
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=LocgStore(sec_db))
    choice = await search(client, series)
    result = await client.post(
        series + "/locg/confirm",
        json=choice,
        headers={**csrf(client), "X-Pullbox-Catalog-Steps": "1"},
    )
    assert result.status_code == 200
    progress = result.json()["catalog_progress"]
    assert progress["wait_seconds"] == 18
    assert (progress["checked"], progress["total"], progress["parent_id"]) == (2, 3, "42")
    reader.catalog.assert_awaited_once_with(42, 0)
    async with sec_db() as db:
        assert await db.scalar(select(SeriesExternalIdentity.external_id)) == "42"
        assert await db.scalar(select(IssueExternalIdentity)) is None

    sec_app.state.locg_discovery = LocgDiscovery(reader, store=LocgStore(sec_db))
    wrong = await post(client, series, action="continue", parent_id="43")
    assert wrong.status_code == 409
    reader.catalog.assert_awaited_once()
    result = await post(client, series, action="continue", parent_id="42")
    assert result.status_code == 200
    assert result.json()["issue_links"]["linked"] == 1
    assert reader.catalog.await_args_list == [call(42, 0), call(42, 2)]
    reader.issue_details.assert_not_awaited()
    async with sec_db() as db:
        assert await db.scalar(select(IssueExternalIdentity.issue_id)) == first


async def test_series_confirm_checks_all_pages_once_and_links_only_exact_release(
    target, authenticated_client, sec_db
):
    reader, series, _ = target
    first, sibling = await prepare(sec_db)
    await seed_releases(sec_db, release())
    client = authenticated_client
    choice = await search(client, series)
    reader.catalog.assert_not_awaited()
    response = await post(client, series, action="confirm", **choice)
    assert response.status_code == 200, response.text
    summary = response.json()["issue_links"]
    assert (summary["linked"], summary["unmatched"], summary["examples"]) == (1, 1, ["1"])
    assert response.json()["review_issues"] == [{"id": sibling, "number": "1"}]
    assert (await post(client, series, action="confirm", **choice)).status_code == 409
    assert reader.catalog.await_args_list == [call(42, 0), call(42, 2)]
    reader.issue_details.assert_not_awaited()
    reader.publications.assert_not_awaited()
    async with sec_db() as db:
        link = (await db.scalars(select(IssueExternalIdentity))).one()
        assert (link.issue_id, link.external_id, link.verification_state) == (
            first,
            "74",
            "verified",
        )
        assert link.resource_url == release()["locg_url"]
        event = (await db.scalars(select(IssueIdentityEvent))).one()
        evidence = json.loads(event.request_json)
        assert evidence["action"] == "verify" and evidence["actor"] == "automation"
        assert link.evidence_kind == "provider_result"
        local = await db.get(Issue, sibling)
        assert local.title == "Keep me" and local.status is IssueStatus.SKIPPED
        assert (await db.get(Issue, first)).title == "My title"


@pytest.mark.parametrize("problem", ["limit", "wrong_parent", "malformed", "changed"])
async def test_incomplete_or_stale_catalog_never_links_a_subset(
    target, authenticated_client, sec_db, problem
):
    reader, series, _ = target
    _, sibling = await prepare(sec_db)
    await seed_releases(sec_db, release())

    async def pages(parent, offset):
        if offset == 0:
            return CatalogPage(
                series_id=parent,
                offset=0,
                more=True,
                total=2,
                items=(Publication(id=74, title="Book #1A", slug="book-1a"),),
            )
        if problem == "limit":
            raise LocgPausedError(60)
        if problem == "changed":
            async with sec_db.begin() as db:
                await db.execute(update(Issue).where(Issue.id == sibling).values(title="Changed"))
        return CatalogPage(
            series_id=43 if problem == "wrong_parent" else parent,
            offset=1,
            total=2,
            items=(Publication(id=74 if problem == "malformed" else 72, title="Book #1"),),
        )

    reader.catalog.side_effect = pages
    client = authenticated_client
    response = await post(client, series, action="confirm", **await search(client, series))
    assert response.status_code == 200
    assert response.json()["issue_links"]["unavailable"]
    assert reader.catalog.await_count == 2
    reader.issue_details.assert_not_awaited()
    async with sec_db() as db:
        assert await db.scalar(select(SeriesExternalIdentity.external_id)) == "42"
        assert await db.scalar(select(IssueExternalIdentity)) is None


@pytest.mark.parametrize(
    "problem",
    [
        "wrong_id",
        "date",
        "variant",
        "different_parent",
        "owner",
        "duplicate",
        "annual",
        "rejected",
        "stale",
        "cover_only",
    ],
)
async def test_conflict_is_not_outvoted_by_number_or_date(
    target, authenticated_client, sec_db, problem
):
    reader, series, _ = target
    first, sibling = await prepare(sec_db)
    changes = {
        "wrong_id": {
            "locg_issue_id": 9,
            "locg_url": "https://leagueofcomicgeeks.com/comic/9/book-1a",
        },
        "date": {"store_date": "2011-02-10"},
        "variant": {"is_variant": True},
        "different_parent": {"locg_series_id": 333},
    }
    await seed_releases(sec_db, release(**changes.get(problem, {})))
    async with sec_db.begin() as db:
        if problem == "owner":
            db.add(
                IssueExternalIdentity(
                    issue_id=sibling,
                    identity_namespace="locg",
                    external_id="74",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
        elif problem == "duplicate":
            await db.execute(
                update(Issue).where(Issue.id == sibling).values(issue_number_text="01A")
            )
        elif problem == "annual":
            await db.execute(
                update(Issue).where(Issue.id == first).values(issue_type=IssueType.ANNUAL)
            )
        elif problem == "cover_only":
            await db.execute(
                update(Issue).where(Issue.id == first).values(store_date=None, release_date=DAY)
            )
        elif problem == "rejected":
            db.add(
                IssueIdentityEvent(
                    issue_id=first,
                    identity_namespace="locg",
                    external_id="74",
                    verification_state="rejected",
                    evidence_kind="user_selection",
                    event_key="1" * 64,
                    request_fingerprint="2" * 64,
                    request_json="{}",
                )
            )
        elif problem == "stale":
            from datetime import UTC, datetime, timedelta

            from pullbox.models.whats_new import WhatsNewReleaseCache

            await db.execute(
                update(WhatsNewReleaseCache).values(
                    fetched_at=datetime.now(UTC) - timedelta(days=2)
                )
            )
    response = await post(
        authenticated_client, series, action="confirm", **await search(authenticated_client, series)
    )
    assert response.status_code == 200, response.text
    assert response.json()["issue_links"]["linked"] == 0
    reader.issue_details.assert_not_awaited()
    async with sec_db() as db:
        assert (
            await db.scalar(
                select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == first)
            )
            is None
        )


@pytest.mark.parametrize("mode", ["verified", "other_parent", "wrong_issue", "contradictory_day"])
async def test_confirmed_crosswalk_must_agree_with_both_claims_and_any_known_dates(
    target, authenticated_client, sec_db, mode
):
    reader, series, issue = target
    iid = int(issue.split("/")[4])
    async with sec_db.begin() as db:
        local = await db.get(Issue, iid)
        if mode == "contradictory_day":
            local.store_date = date(2011, 2, 8)
        attrs = dict(
            identity_namespace="metron",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(SeriesExternalIdentity(series_id=local.series_id, external_id="87", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="91", **attrs))
    await seed_releases(
        sec_db,
        release(
            series={
                "title": "Book",
                "locg_series_id": 42,
                "metron_series_id": 88 if mode == "other_parent" else 87,
            },
            metron_issue_id=99 if mode == "wrong_issue" else 91,
        ),
    )
    response = await post(
        authenticated_client, series, action="confirm", **await search(authenticated_client, series)
    )
    assert response.status_code == 200, response.text
    assert response.json()["issue_links"]["linked"] == int(mode == "verified")
    reader.issue_details.assert_not_awaited()


async def test_catalog_dates_isolate_owned_and_ambiguous_matches(
    target, authenticated_client, sec_db
):
    reader, series, _ = target
    first, sibling = await prepare(sec_db)
    async with sec_db.begin() as db:
        await db.execute(update(Issue).where(Issue.id == sibling).values(store_date=DAY))
        owner = Series(title="Unrelated", sort_title="Unrelated")
        db.add(owner)
        await db.flush()
        owned = Issue(series_id=owner.id, issue_number=1)
        db.add(owned)
        await db.flush()
        db.add(
            IssueExternalIdentity(
                issue_id=owned.id,
                identity_namespace="locg",
                external_id="72",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            total=3,
            items=(
                Publication(id=74, title="Book #1A", store_date=DAY, slug="book-1a"),
                Publication(id=72, title="Book #1", store_date=DAY, slug="book-1"),
                Publication(id=73, title="Book #1A", store_date=DAY, variant_of=74),
            ),
        )
    ]
    response = await post(
        authenticated_client, series, action="confirm", **await search(authenticated_client, series)
    )
    assert response.status_code == 200, response.text
    assert response.json()["issue_links"]["linked"] == 1
    assert response.json()["review_issues"] == [{"id": sibling, "number": "1"}]
    async with sec_db() as db:
        assert (
            await db.scalar(
                select(IssueExternalIdentity.issue_id).where(
                    IssueExternalIdentity.external_id == "74"
                )
            )
            == first
        )
    reader.issue_details.assert_not_awaited()
