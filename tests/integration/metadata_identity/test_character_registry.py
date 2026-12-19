"""Character identities are provider-scoped and portraits are strictly on demand."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import LibraryCharacter
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.metron_normalization import character
from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.schemas.metadata_sources import IndexedAppearance, LocgPriority, MetadataDomain
from pullbox.services import character_artwork as art
from pullbox.services import character_profiles as profiles
from pullbox.services import character_registry as registry
from pullbox.services import cover_resolver, library_artwork
from pullbox.services.character_presentation import Preferences
from pullbox.services.metadata_issue_collection import save_issue_catalog
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.metadata_sources import default_policy
from pullbox.services.provider_artwork import ProviderArtworkClient
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed
from tests.unit.test_library_artwork import jpeg


def test_display_priorities_are_independent_of_identity_resolution(monkeypatch):
    # Exercise display choices in isolation. There is no LOCG identity crosswalk.
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    policy = default_policy(MetadataSource.METRON_API)
    policy.enabled = True
    policy.locg_priority = LocgPriority(priority=5, domain_priorities={MetadataDomain.ARTWORK: 55})
    profiles = (
        LibraryCharacter(
            id=1,
            name="Metron name",
            source="metron_api",
            external_id="61",
            image_url="https://static.metron.cloud/media/character/2025/01/02/person.jpg",
        ),
        LibraryCharacter(
            id=2,
            name="LOCG name",
            source="locg",
            external_id="77",
            image_url="https://s3.amazonaws.com/comicgeeks/characters/avatars/medium-77.jpg",
        ),
    )
    display = Preferences([policy]).display(profiles)
    assert display["name"] == "LOCG name"
    assert display["portrait_url"] == "/api/v1/characters/1/portrait"
    policy.locg_priority = LocgPriority(priority=5, domain_priorities={MetadataDomain.CORE: 55})
    display = Preferences([policy]).display(profiles)
    assert display["name"] == "Metron name"
    assert display["portrait_url"] == "/api/v1/characters/2/portrait"
    profiles[1].image_url = "https://s3.amazonaws.com/comicgeeks/characters/avatars/medium-78.jpg"
    assert (
        Preferences([policy]).display(profiles)["portrait_url"] == "/api/v1/characters/1/portrait"
    )


def story(n, world, kind="story", role="Main"):
    return LocgContent(
        external_id=str(n),
        sequence_number=n,
        content_kind=kind,
        content_type=kind,
        title_inferred=False,
        page_count_uncertain=False,
        appearances=(
            IndexedAppearance(
                kind="characters",
                name="Superman",
                alternate_name="Kal-El",
                role=role,
                external_id="94241",
                resource_external_id="94241",
                universe_external_id=world,
                image_url="https://s3.amazonaws.com/comicgeeks/characters/avatars/medium-94241.jpg",
            ),
        ),
    )


@pytest.fixture
async def cast(identity_probe_db, tmp_path, monkeypatch):
    _, factory, _ = identity_probe_db
    sid, iid, data = await seed(factory)
    attrs = dict(
        identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
    )
    async with factory.begin() as db:
        db.add(SeriesExternalIdentity(series_id=sid, external_id="402", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="123", **attrs))
        await db.flush()
        await save_index(
            db,
            iid,
            "locg",
            "123",
            "402",
            (
                story(1, "745"),
                story(2, "745", role="Cameo"),
                story(3, "1", "preview"),
            ),
        )
        issue = data.issues[0].model_copy(
            update={
                "list_choices": {"characters": ("Superman",)},
                "resource_ids": {"characters": ("94241",)},
            }
        )
        await save_issue_catalog(db, iid, [issue])
    monkeypatch.setattr(cover_resolver, "resolve_covers_dir", AsyncMock(return_value=tmp_path))
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    return factory, sid, iid, tmp_path, issue


async def test_incomplete_refresh_cannot_create_an_uncredited_profile(cast):
    factory, _, iid, _, issue = cast
    partial = issue.model_copy(
        update={
            "resource_ids": {"characters": ("9999",)},
            "list_choices": {"characters": ("Other",)},
        }
    )
    async with factory.begin() as db:
        await registry.index_issue_cast(db, iid, partial)
        assert not await db.scalar(
            select(LibraryCharacter).where(LibraryCharacter.external_id == "9999")
        )
        assert any(p.source == "metron_api" for p in await registry.cast(db, iid))


async def test_clarified_universe_retires_only_the_unscoped_profile(cast):
    factory, _, iid, _, _ = cast
    base = (story(1, "745"), story(2, "745", role="Cameo"), story(3, "1", "preview"))
    for world in (None, "12345"):
        async with factory.begin() as db:
            await save_index(db, iid, "locg", "123", "402", (*base, story(4, world)))
            worlds = await db.scalars(
                select(LibraryCharacter.universe_id).where(LibraryCharacter.source == "locg")
            )
            assert set(worlds) == {"745", "1", world or ""}


@pytest.mark.parametrize("evidence", ["saved", "cache", "changed"])
async def test_appearance_discovery_preserves_story_scope(cast, monkeypatch, evidence):
    from pullbox.models import CharacterOccurrence, IssueContent
    from pullbox.providers.metadata.locg import IssueDetails
    from pullbox.services import character_discovery as discovery

    factory, sid, iid, _, _ = cast
    monkeypatch.setattr(discovery, "locg_cache_enabled", lambda: True)
    async with factory.begin() as db:
        await db.execute(
            delete(CharacterOccurrence).where(CharacterOccurrence.appearance_id.is_not(None))
        )
        if evidence != "saved":
            await db.execute(delete(IssueContent).where(IssueContent.source == "locg"))
    details = IssueDetails(contents=(story(1, "745"), story(2, "1", "preview")))
    hits = AsyncMock(return_value={"123": (None, details)})
    monkeypatch.setattr(discovery.locg_cache, "peek_details", hits)
    async with factory() as db:
        plan = await discovery.preview(db, sid, 1)
        assert plan.missing == 1 and not plan.online
        target = plan.targets[0]
        assert target["mode"] == ("saved" if evidence == "saved" else "cache")
        if evidence == "changed":
            hits.return_value = {
                "123": (None, IssueDetails(contents=(story(1, "9"), story(2, "1", "preview"))))
            }
        _, count = await discovery.discover(db, target)
        assert count == {"saved": 3, "cache": 2, "changed": 0}[evidence]
        main = [p for p in await registry.cast(db, iid) if p.source == "locg"]
        assert {p.universe_id for p in main} == (set() if not count else {"745"})
        assert (
            len(
                [
                    p
                    for p in await registry.cast(db, iid, include_supplemental=True)
                    if p.source == "locg"
                ]
            )
            == count
        )


async def test_registry_retains_occurrences_and_scopes(cast):
    factory, _, iid, _, profile = cast
    async with factory.begin() as db:
        await save_issue_catalog(db, iid, [profile, profile])
        main = await registry.cast(db, iid)
        assert len(main) == 3
        rows = await registry.cast(db, iid, include_supplemental=True)
        assert len(rows) == 4
        people = [x for x in rows if x.source == "locg"]
        assert len({x.id for x in rows}) == 3
        assert {x.role for x in people if x.universe_id == "745"} == {"Main", "Cameo"}
        assert {x.universe_id for x in people} == {"745", "1"}
        assert all(x.alternate_name == "Kal-El" for x in people)
        assert not any(x.source == "metron_api" and x.role for x in main)
        await db.execute(
            delete(IssueExternalIdentity).where(IssueExternalIdentity.identity_namespace == "locg")
        )
        assert len(await registry.cast(db, iid, include_supplemental=True)) == 1


async def test_permanent_shared_portrait_and_repair(cast):
    factory, sid, iid, root, _ = cast
    fetch = AsyncMock(return_value=jpeg())
    async with factory() as db:
        people = await registry.cast(db, iid)
        assert people
        key = next(x.id for x in people if x.source == "locg")

    async def view(thumb=False):
        async with factory() as db:
            return await art.portrait(db, key, fetch, thumbnail=thumb)

    worker = library_artwork.CoverQueue(factory, portrait_fetch=fetch)
    assert not [x for x in (await worker.preview(sid)).items if "Portrait:" in x.label]
    image, thumb = await asyncio.gather(view(), view(True))
    assert image and thumb and thumb != image
    assert image == await view()
    fetch.assert_awaited_once_with(94241)
    (path,) = list((root / "characters").glob("*.jpg"))
    assert path.read_bytes() == image
    assert (root / "characters" / "thumbnails" / path.name).read_bytes() == thumb
    path.unlink()
    repairs = [x for x in (await worker.preview(sid)).repairs if "Portrait:" in x.label]
    assert len(repairs) == 1
    await worker.enqueue(library_artwork.Plan(sid, "Test", tuple(repairs)))
    await worker.drain()
    assert path.is_file() and fetch.await_count == 2
    async with factory.begin() as db:
        await db.execute(
            delete(IssueExternalIdentity).where(IssueExternalIdentity.identity_namespace == "locg")
        )
    assert await view() is None


async def test_disabled_and_unlinked_mid_request_never_save_portrait(cast, monkeypatch):
    factory, _, iid, root, _ = cast
    async with factory() as db:
        cid = next(x.id for x in await registry.cast(db, iid) if x.source == "locg")

    async def unlink(_):
        async with factory.begin() as db:
            await db.execute(
                delete(IssueExternalIdentity).where(
                    IssueExternalIdentity.identity_namespace == "locg"
                )
            )
        return jpeg()

    fetch = AsyncMock(side_effect=unlink)
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", False)
    async with factory() as db:
        assert await art.portrait(db, cid, fetch) is None
    fetch.assert_not_awaited()
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    async with factory() as db:
        assert await art.portrait(db, cid, fetch) is None
    fetch.assert_awaited_once()
    assert not list((root / "characters").glob("*.jpg"))


async def test_cast_routes_are_local_until_a_profile_is_requested(cast, monkeypatch):
    from pullbox.api.v1 import covers

    factory, _, iid, _, _ = cast
    load = AsyncMock(return_value=None)
    monkeypatch.setattr(profiles, "load_metron", load)
    async with factory() as db:
        rows = await covers.get_characters(iid, None, db)
        assert len(rows) == 2
        member = next(x for x in rows if x.source == "locg")
        assert member.universe_id == "745"
        assert member.roles == ("Main", "Cameo")
        assert [x.role for x in member.credits] == ["Main", "Cameo"]
        assert member.alternate_name == "Kal-El"
        assert member.field_sources["portrait_url"] == "locg"
        assert next(x for x in rows if x.source == "metron_api").portrait_url is None
        assert len(await covers.get_characters(iid, None, db, grouped=False)) == 3
        extended = await covers.get_characters(iid, None, db, include_supplemental=True)
        assert len(extended) == 3
        assert {x.universe_id for x in extended if x.source == "locg"} == {"745", "1"}
        key = member.id
        local = await covers.get_character(key, None, db)
        assert local["alternate_name"] == "Kal-El"
        assert local["portrait_url"] == f"/api/v1/characters/{key}/portrait"
        assert (await covers.get_portrait(9999999, None, db)).status_code == 404
    load.assert_not_awaited()


async def test_profile_enrichment_and_manual_open_share_one_lookup(cast, monkeypatch):
    from pullbox.core.encryption import encrypt_secret
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.providers.metadata.metron import MetronSource
    from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
    from pullbox.services.character_enrichment import preview

    factory, sid, _, _, _ = cast
    async with factory.begin() as db:
        source = await db.scalar(
            select(MetadataSourceConfig).where(MetadataSourceConfig.source == "metron_api")
        )
        source.credential_secret = encrypt_secret("fixture-token")
    async with factory() as db:
        plan = await preview(db, sid, 1)
        assert plan.missing == 1 and plan.cached == 0 and plan.token
        (target,) = plan.targets
        assert target["external_id"] == "94241"

    started, release = asyncio.Event(), asyncio.Event()

    async def metron(key):
        started.set()
        await release.wait()
        return MetadataFetch(
            status=SourceStatus.OK, data=character({"id": int(key), "name": "Superman"})
        )

    read = AsyncMock(side_effect=metron)
    monkeypatch.setattr(MetronSource, "character", read)
    cid = target["id"]
    async with factory() as queued, factory() as opened, asyncio.timeout(10):
        worker = asyncio.create_task(
            profiles.enrich_profile(queued, cid, "94241", sid, plan.revision)
        )
        await started.wait()
        manual = asyncio.create_task(profiles.details(opened, cid))
        await asyncio.sleep(0)
        release.set()
        assert await worker == SourceStatus.OK
        assert (await manual).checked_at is not None
    read.assert_awaited_once_with("94241")
    async with factory() as db:
        library = await preview(db, None, 1)
        assert library.cached == 1 and not library.targets and not library.token


async def test_metron_only_on_demand(cast, monkeypatch):
    factory, _, iid, _, _ = cast
    async with factory() as db:
        people = await registry.cast(db, iid)
        assert people
        key = next(x.id for x in people if x.source == "metron_api")
    profile = character(
        {
            "id": 94241,
            "name": "Superman",
            "alias": ["Kal-El"],
            "image": "https://static.metron.cloud/media/character/2025/01/02/person.jpg",
            "universes": [{"id": 20, "name": "Earth"}],
            "teams": [],
            "creators": [],
            "attribution": [],
        }
    )
    load = AsyncMock(return_value=profile)
    monkeypatch.setattr(profiles, "load_metron", load)
    async with factory() as db:
        assert (await profiles.details(db, key)).aliases == ["Kal-El"]
    async with factory() as db:
        assert (await profiles.details(db, key)).aliases == ["Kal-El"]
    assert load.await_count == 1
    fetch = AsyncMock(return_value=jpeg())
    monkeypatch.setattr(ProviderArtworkClient, "fetch_cover", fetch)
    async with factory() as db:
        full = await art.portrait(db, key, None)
        assert full and await art.portrait(db, key, None, thumbnail=True) != full
    fetch.assert_awaited_once_with(profile.image_url)
    async with factory.begin() as db:
        link = await db.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == "metron"
            )
        )
        await db.delete(link)
    async with factory() as db:
        assert await profiles.details(db, key) is None
    assert load.await_count == 1
