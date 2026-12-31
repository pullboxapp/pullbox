"""Character discovery must distinguish checked empties from unverified omissions."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models import Issue, IssueContent, LibraryCharacter
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueProviderObservation,
    SeriesExternalIdentity,
)
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local_database import validate_candidate
from pullbox.providers.metadata.locg import IssueDetails
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services import character_discovery as discovery
from pullbox.services import editor_observations
from pullbox.services.character_registry import cast
from pullbox.services.gcd_local_activation import activate_snapshot
from tests.integration.metadata_identity.test_character_providers import linked_catalog
from tests.integration.metadata_identity.test_character_registry import story
from tests.ui.test_character_discovery import PATH
from tests.ui.test_enrichment_jobs import forbid_online
from tests.ui.test_utilities_enrichment import seed

pytest_plugins = ["conftest_security"]


async def gcd_case(factory, path, case):
    sid = await seed(factory)
    linked_catalog(path)
    with closing(sqlite3.connect(path)) as catalog, catalog:
        if case in ("empty", "no_stories"):
            catalog.execute("DELETE FROM gcd_story_character")
        if case == "no_stories":
            catalog.execute("DELETE FROM gcd_story")
        if case == "invalid":
            catalog.execute("UPDATE gcd_story_character SET character_id=99999")
    snapshot = await validate_candidate(str(path))
    async with factory.begin() as db:
        await db.execute(
            update(SeriesExternalIdentity).values(
                identity_namespace="gcd", external_id="2999" if case != "wrong" else "3000"
            )
        )
        await db.execute(
            update(IssueExternalIdentity).values(
                identity_namespace="gcd", external_id="9000" if case != "absent" else "99999"
            )
        )
        db.add(
            MetadataSourceConfig(
                source="gcd_local", enabled=True, priority=1, settings={"database_path": str(path)}
            )
        )
        await activate_snapshot(db, snapshot)
    return sid


@pytest.mark.parametrize(
    "case", ["empty", "no_stories", "absent", "wrong", "invalid", "missing", "cast"]
)
async def test_catalog_check_requires_verified_evidence(sec_db, tmp_path, monkeypatch, case):
    path = tmp_path / "gcd.db"
    sid = await gcd_case(sec_db, path, case)
    forbid_online(monkeypatch)
    async with sec_db() as db:
        plan = await discovery.preview(db, sid, 1, source="gcd_local")
        assert plan.missing == 1 and not plan.online
        if case == "missing":
            path.unlink()
        status, count = await discovery.discover(db, plan.targets[0])
    async with sec_db() as db:
        again = await discovery.preview(db, sid, 1, source="gcd_local")
        if case in ("wrong", "invalid", "missing"):
            assert status not in (SourceStatus.OK, SourceStatus.EMPTY)
            assert again.missing == 1
        elif case == "cast":
            assert status == SourceStatus.OK and count == 3
            assert not again.missing and not again.checked_empty
        else:
            assert status == (SourceStatus.NOT_FOUND if case == "absent" else SourceStatus.EMPTY)
            assert not again.missing and not again.token
            assert again.checked_empty == int(case != "absent")
            assert again.not_in_catalog == int(case == "absent")
            assert await discovery.discover(db, plan.targets[0]) == (SourceStatus.NOT_QUERIED, 0)
        if case != "cast":
            assert not await db.scalar(select(LibraryCharacter))
        assert set(await db.scalars(select(IssueContent.external_id))) == (
            {"101", "102", "103"} if case in ("cast", "empty") else set()
        )


@pytest.mark.parametrize("change", ["dump", "issue", "parent", "number", "policy"])
async def test_checked_empty_expires_with_its_evidence(sec_db, tmp_path, change):
    sid = await gcd_case(sec_db, tmp_path / "gcd.db", "empty")
    async with sec_db() as db:
        plan = await discovery.preview(db, sid, 1, source="gcd_local")
        assert await discovery.discover(db, plan.targets[0]) == (SourceStatus.EMPTY, 0)
    async with sec_db.begin() as db:
        assert not (await discovery.preview(db, sid, 1, source="gcd_local")).missing
        if change == "dump":
            other = linked_catalog(tmp_path / "replacement.db")
            await activate_snapshot(db, await validate_candidate(str(other)))
            await db.execute(
                update(MetadataSourceConfig).values(settings={"database_path": str(other)})
            )
        elif change == "number":
            await db.execute(update(Issue).values(issue_number_text="2", issue_number=2))
        else:
            model = {
                "issue": IssueExternalIdentity,
                "parent": SeriesExternalIdentity,
                "policy": MetadataSourceConfig,
            }[change]
            await db.execute(update(model).values(revision=7))
    async with sec_db() as db:
        again = await discovery.preview(db, sid, 1, source="gcd_local")
        assert again.missing == 1 and again.digest != plan.digest
        assert await discovery.discover(db, plan.targets[0]) == (SourceStatus.NOT_QUERIED, 0)


async def locg_case(factory, monkeypatch, detail, *, days=0):
    monkeypatch.setattr(discovery, "locg_enabled", lambda: True)
    monkeypatch.setattr(discovery, "locg_cache_enabled", lambda: True)
    sid = await seed(factory)
    async with factory.begin() as db:
        await db.execute(update(SeriesExternalIdentity).values(identity_namespace="locg"))
        await db.execute(update(IssueExternalIdentity).values(identity_namespace="locg"))
        iid = await db.scalar(select(Issue.id))
        links = await editor_observations.issue_bindings(db, iid, sid)
        await editor_observations.store(
            db,
            IssueProviderObservation,
            links[IdentityNamespace.LOCG],
            "locg",
            dict(
                issue_id="101",
                parent_id="42",
                number="1",
                detail=detail.model_dump(mode="json", exclude_none=True),
            ),
            datetime.now(UTC) - timedelta(days=days),
        )
    return sid, iid


async def test_saved_locg_ids_survive_transport_cache_eviction(sec_db, monkeypatch):
    sid, iid = await locg_case(
        sec_db, monkeypatch, IssueDetails(contents=(story(1, "745"), story(2, "1", "preview")))
    )
    forbid_online(monkeypatch)
    async with sec_db() as db:
        plan = await discovery.preview(db, sid, 1)
        assert plan.missing == 1 and not plan.online
        assert await discovery.discover(db, plan.targets[0]) == (SourceStatus.OK, 2)
        assert [p.universe_id for p in await cast(db, iid)] == ["745"]
        assert not (await discovery.preview(db, sid, 1)).missing


@pytest.mark.parametrize("change", ["link", "parent", "number", "facts", "expired"])
async def test_locg_discovery_rechecks_saved_facts(sec_db, monkeypatch, change):
    sid, _ = await locg_case(sec_db, monkeypatch, IssueDetails(contents=(story(1, "745"),)))
    async with sec_db() as db:
        plan = await discovery.preview(db, sid, 1)
        assert plan.missing == 1
    async with sec_db.begin() as db:
        if change == "link":
            await db.execute(update(IssueExternalIdentity).values(revision=5))
        elif change == "parent":
            await db.execute(update(SeriesExternalIdentity).values(revision=5))
        elif change == "number":
            await db.execute(update(Issue).values(issue_number_text="3", issue_number=3))
        elif change == "expired":
            await db.execute(
                update(IssueProviderObservation).values(
                    checked_at=datetime.now(UTC) - timedelta(days=31)
                )
            )
        else:
            row = await db.scalar(select(IssueProviderObservation))
            row.values_json = {**row.values_json, "issue_id": "999"}
    async with sec_db() as db:
        assert not (await discovery.preview(db, sid, 1)).missing
        assert await discovery.discover(db, plan.targets[0]) == (SourceStatus.NOT_QUERIED, 0)


async def test_locg_names_are_visible_but_never_guessed(authenticated_client, sec_db, monkeypatch):
    sid, iid = await locg_case(sec_db, monkeypatch, IssueDetails(characters=("Superman",)))
    forbid_online(monkeypatch)
    response = await authenticated_client.get(PATH + f"?series_id={sid}")
    assert "Names without character IDs: 1" in response.text
    assert "Refresh LOCG" in response.text and f'/issues/{iid}"' in response.text
    assert 'name="preview_token"' not in response.text
    async with sec_db() as db:
        assert not await db.scalar(select(LibraryCharacter))


async def test_gcd_missing_mount_is_not_a_completed_check(authenticated_client, sec_db, tmp_path):
    path = tmp_path / "gcd.db"
    sid = await gcd_case(sec_db, path, "empty")
    async with sec_db() as db:
        plan = await discovery.preview(db, sid, 1, source="gcd_local")
        assert await discovery.discover(db, plan.targets[0]) == (SourceStatus.EMPTY, 0)
    url = PATH + f"?series_id={sid}&source=gcd_local"
    assert "1 without character IDs" in (await authenticated_client.get(url)).text
    path.unlink()
    response = await authenticated_client.get(url)
    assert "1 without character IDs" not in response.text
    assert "Revalidate GCD Local" in response.text
    assert 'name="preview_token"' not in response.text


async def test_locg_review_pages_never_add_targets(authenticated_client, sec_db, monkeypatch):
    sid, _ = await locg_case(sec_db, monkeypatch, IssueDetails(page_count=32))
    forbid_online(monkeypatch)
    async with sec_db.begin() as db:
        for number in range(2, 27):
            issue = Issue(series_id=sid, issue_number=number)
            db.add(issue)
            await db.flush()
            db.add(
                IssueExternalIdentity(
                    issue_id=issue.id,
                    identity_namespace="locg",
                    external_id=str(100 + number),
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    url = PATH + f"?series_id={sid}"
    first = await authenticated_client.get(url)
    assert "No story data: 1" in first.text and "No cached details: 25" in first.text
    assert "Page 1 of 2" in first.text and "Gap Finder #26" not in first.text
    assert "review_page=2" in first.text and 'name="preview_token"' not in first.text
    last = await authenticated_client.get(url + "&review_page=2")
    assert "Page 2 of 2" in last.text and "Gap Finder #26" in last.text
    assert "Estimated online lookups: 0" in last.text and 'name="preview_token"' not in last.text
    assert (
        await authenticated_client.get(url + "&source=metron_api&review_page=1")
    ).status_code == 422
