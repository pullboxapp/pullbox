"""Creator cards preserve library choices and present verified issue billing."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from pullbox.models import Creator, CreatorCredit, IssueCreator
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import LocgPriority, MetadataDomain
from pullbox.services import creator_presentation, creator_profiles
from pullbox.services.metadata_sources import read_source_policies
from tests.ui.test_creator_matches import credits

pytest_plugins = ["conftest_security"]


async def save_credit(db, name="Kurt Busiek", role="Writer", cv=None):
    person = Creator(name=name, comicvine_id=cv)
    db.add(person)
    await db.flush()
    db.add(IssueCreator(issue_id=1, creator_id=person.id, role=role))


async def test_verified_contributors_expand_cards_without_changing_saved_credits(
    authenticated_client, sec_db, monkeypatch
):
    fetch = AsyncMock(side_effect=AssertionError("local only"))
    monkeypatch.setattr(creator_profiles, "_fetch", fetch)
    async with sec_db.begin() as db:
        _, people = await credits(
            db,
            1,
            providers=("gcd", "locg", "metron", "comicvine"),
            names=("Jen Editor", "Andy Artist", "Joe Writer", "Pat Painter"),
            roles=("collection editor", "penciller", "writer", "colorist"),
        )
        await db.execute(
            update(CreatorCredit)
            .where(CreatorCredit.profile_id == people["locg"].id)
            .values(scope="cover")
        )
        await save_credit(db, "Jen Editor", "collection editor")
        await save_credit(db, "My Credit", "letterer")
    for url in ("/issues/1", "/htmx/issues/1/metadata"):
        page = (await authenticated_client.get(url)).text
        assert page.count('class="issue-domain-creator-card"') == 5
        assert "My Credit" in page and "cover penciller" in page
        for person in people.values():
            assert page.count(f'hx-get="/htmx/creators/{person.id}/issues"') == 1
    fetch.assert_not_awaited()
    async with sec_db.begin() as db:
        assert len((await db.scalars(select(IssueCreator))).all()) == 2
        await db.execute(
            update(Link).where(Link.identity_namespace == "locg").values(verification_state="stale")
        )
        assert len(await creator_presentation.issue_cards(db, 1)) == 4


async def test_priority_changes_confirmed_name_not_roles_or_identity(sec_db, monkeypatch):
    async with sec_db.begin() as db:
        _, people = await credits(
            db,
            providers=("metron", "locg"),
            names=("Kurt Busiek", "KURT BUSIEK"),
            roles=("writer", "writer, editor"),
        )
        policies = await read_source_policies(db)
        metron = next(p for p in policies if p.source.value == "metron_api")
        metron.enabled = True
        metron.priority = 10
        monkeypatch.setattr(
            creator_presentation, "read_source_policies", AsyncMock(return_value=policies)
        )
        monkeypatch.setattr(
            creator_presentation.creator_artwork,
            "cached_ids",
            AsyncMock(return_value={p.id for p in people.values()}),
        )
        for priority, name in [(5, "KURT BUSIEK"), (15, "Kurt Busiek")]:
            metron.locg_priority = LocgPriority(
                priority=25,
                domain_priorities={
                    MetadataDomain.CORE: priority,
                    MetadataDomain.ARTWORK: 20 - priority,
                },
            )
            cards = await creator_presentation.issue_cards(db, 1)
            assert len(cards) == 1
            assert (cards[0].name, cards[0].role, cards[0].profile_id) == (
                name,
                "editor, writer",
                people["metron"].id,
            )
            assert cards[0].portrait_id == people["metron" if priority == 5 else "locg"].id


async def protect(db, saved):
    snapshot = MetadataSnapshot(
        entity_kind="issue",
        identities=(),
        values=MetadataValues(credits=saved),
        origins=(
            FieldOrigin(
                field="credits", domain="core", observed_at=datetime.now(UTC), user_override=True
            ),
        ),
    )
    db.add(IssueMetadataBaseline(issue_id=1, revision=1, snapshot_json=snapshot.model_dump_json()))
    await db.flush()


@pytest.mark.parametrize("blank", [False, True])
async def test_protected_creator_list_is_separate_from_verified_contributors(sec_db, blank):
    async with sec_db.begin() as db:
        await credits(
            db,
            1,
            providers=("locg", "metron"),
            names=("My Credit", "New Name"),
            roles=("letterer, writer", "editor"),
        )
        if not blank:
            await save_credit(db, "My Credit", "letterer")
        await protect(db, () if blank else (dict(name="My Credit", role="letterer"),))
        cards = await creator_presentation.issue_cards(db, 1)
        assert [(card.name, card.role) for card in cards if not card.additional] == (
            [] if blank else [("My Credit", "letterer")]
        )
        assert [(card.name, card.role) for card in cards if card.additional] == (
            [("My Credit", "letterer, writer"), ("New Name", "editor")]
            if blank
            else [("New Name", "editor")]
        )
        assert len((await db.scalars(select(IssueCreator))).all()) == int(not blank)


async def test_protected_billing_does_not_merge_or_repeat_same_verified_role(
    authenticated_client, sec_db
):
    async with sec_db.begin() as db:
        _, people = await credits(
            db,
            1,
            providers=("comicvine", "locg", "metron"),
            names=("Scott Snyder", "Scott Snyder", "Greg Capullo"),
            roles=("writer", "writer", "penciller"),
        )
        await save_credit(db, "Scott Snyder", "writer", 71)
        await protect(db, (dict(name="Scott Snyder", role="writer"),))
    for path in ("/issues/1", "/htmx/issues/1/metadata"):
        page = (await authenticated_client.get(path)).text
        assert "Additional verified contributors" in page
        assert page.count('class="issue-domain-creator-card"') == 2
        assert f'hx-get="/htmx/creators/{people["comicvine"].id}/issues"' in page
        assert f'hx-get="/htmx/creators/{people["locg"].id}/issues"' not in page
        assert f'hx-get="/htmx/creators/{people["metron"].id}/issues"' in page
        assert "Review matches" in page


async def test_saved_creator_card_and_profile(authenticated_client, sec_db, monkeypatch):
    fetch = AsyncMock(side_effect=AssertionError("local only"))
    monkeypatch.setattr(creator_profiles, "_fetch", fetch)
    async with sec_db.begin() as db:
        _, people = await credits(db, providers=("metron", "locg", "comicvine", "gcd"))
        mid = people["metron"].id
        people["metron"].aliases = ["K. Busiek"]
        people["metron"].biography = "Writer <script>unsafe</script>"
        people["metron"].resource_url = "https://metron.cloud/creator/kurt-busiek/"
        people["locg"].resource_url = "https://leagueofcomicgeeks.com.evil.test/people/72/"
        await save_credit(db, "K. Busiek", "Writer, Cover")
        await save_credit(db, "Kurt Busiek", "Writer")
        await save_credit(db, "My Credit", "Inker")
    path = f"/htmx/creators/{mid}/issues"
    for url in ("/issues/1", "/htmx/issues/1/metadata"):
        response = await authenticated_client.get(url)
        assert response.status_code == 200
        assert response.text.count(f'hx-get="{path}"') == 1
        assert "K. Busiek" in response.text and "Kurt Busiek" in response.text
        assert "cover, writer" in response.text.lower()
        assert "My Credit" in response.text
        assert "/portrait" not in response.text
    response = await authenticated_client.get(path)
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    assert "2 library issues" in response.text
    assert response.text.count('href="/issues/1"') == 1
    assert "K. Busiek" in response.text and "Writer &lt;script&gt;" in response.text
    assert 'href="https://metron.cloud/creator/kurt-busiek/"' in response.text
    assert "evil.test" not in response.text
    assert all(name in response.text for name in ("Metron", "Comic Vine", "LOCG", "GCD"))
    fetch.assert_not_awaited()
    async with sec_db.begin() as db:
        assert len((await db.scalars(select(IssueCreator))).all()) == 3
        await db.execute(update(Link).values(verification_state="stale"))
    assert (await authenticated_client.get(path)).status_code == 404
    assert (await authenticated_client.get(path + "?page=0")).status_code == 422


async def test_multiple_candidates_review_instead_of_guess(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        sid, _ = await credits(db, 1, names=("Jason Aaron",) * 2)
        await save_credit(db, "Jason Aaron")
    page = (await authenticated_client.get("/issues/1")).text
    assert "Jason Aaron" in page
    assert 'hx-get="/htmx/creators/' not in page
    assert '<p class="issue-domain-creator-name">Jason Aaron</p>' in page
    assert page.count('class="issue-domain-creator-card"') == 1
    assert f'href="/utilities/enrich-metadata/creator-matches?series_id={sid}"' in page
    async with sec_db.begin() as db:
        await protect(db, (dict(name="Jason Aaron", role="writer"),))
    protected = (await authenticated_client.get("/issues/1")).text
    assert 'hx-get="/htmx/creators/' not in protected
    assert f'href="/utilities/enrich-metadata/creator-matches?series_id={sid}"' in protected


async def test_same_name_does_not_absorb_another_saved_creator(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(db, count=1, providers=("comicvine",))
        pid = people["comicvine"].id
        await save_credit(db, cv=71)
        await save_credit(db, role="writer, editor")
    page = (await authenticated_client.get("/htmx/issues/1/metadata")).text
    assert page.count(f'hx-get="/htmx/creators/{pid}/issues"') == 1
    assert page.count('class="issue-domain-creator-card"') == 2
    assert "editor, writer" in page


@pytest.mark.parametrize(
    "scope,role,cv",
    [
        ("preview", "writer", None),
        ("supplement", "writer", None),
        ("story", "artist", None),
        ("story", "writer", 111),
        ("cover", "writer", None),
    ],
)
async def test_no_navigation_on_name_alone(authenticated_client, sec_db, scope, role, cv):
    async with sec_db.begin() as db:
        _, people = await credits(db, 1, providers=("locg",), scope=scope)
        await save_credit(db, role=role, cv=cv)
    page = (await authenticated_client.get("/htmx/issues/1/metadata")).text
    assert '<p class="issue-domain-creator-name">Kurt Busiek</p>' in page
    if scope in ("preview", "supplement"):
        assert 'hx-get="/htmx/creators/' not in page
    else:
        assert page.count('class="issue-domain-creator-card"') == 2
        assert page.count(f'hx-get="/htmx/creators/{people["locg"].id}/issues"') == 1
        assert "View profile for Kurt Busiek (LOCG)" in page
    assert "Review matches" not in page
    async with sec_db.begin() as db:
        await protect(db, (dict(name="Kurt Busiek", role=role),))
    protected = (await authenticated_client.get("/htmx/issues/1/metadata")).text
    assert '<p class="issue-domain-creator-name">Kurt Busiek</p>' in protected
    saved, _, extra = protected.partition("Additional verified contributors")
    assert 'hx-get="/htmx/creators/' not in saved
    if scope not in ("preview", "supplement") and (role != "writer" or scope == "cover"):
        assert f'hx-get="/htmx/creators/{people["locg"].id}/issues"' in extra


async def test_explicit_id_and_distinct_cover_role(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(db, providers=("comicvine", "locg"), roles=("artist",) * 2)
        pid = people["comicvine"].id
        await db.execute(
            update(CreatorCredit).where(CreatorCredit.identity_id == 2).values(scope="cover")
        )
        await save_credit(db, "Saved artist", "Artist", 71)
    path = f"/htmx/creators/{pid}/issues"
    page = (await authenticated_client.get("/issues/1")).text
    assert f'hx-get="{path}"' in page and "Saved artist" in page
    response = await authenticated_client.get(path)
    assert "Cover: Artist" in response.text and "2 library issues" in response.text
    interior = (await authenticated_client.get(path + "?role=artist")).text
    assert 'href="/issues/1"' in interior and 'href="/issues/2"' not in interior
    cover = (await authenticated_client.get(path + "?role=cover%3A%20artist")).text
    assert 'href="/issues/1"' not in cover and 'href="/issues/2"' in cover


async def test_saved_issue_navigation_filters_before_paging(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(db, roles=("writer, editor", "writer"))
        await save_credit(db, "Kurt Busiek", "Writer")
        pid = people["metron"].id
    path = f"/htmx/creators/{pid}/issues"
    saved = (await authenticated_client.get(path + "?library=true")).text
    assert 'href="/issues/1"' in saved and 'href="/issues/2"' not in saved
    assert ">Writer<" in saved and ">Editor<" not in saved
    assert "Provider evidence" in saved
    assert 'href="/issues/2"' in (await authenticated_client.get(path)).text
    assert (
        'href="/issues/1"'
        not in (await authenticated_client.get(path + "?library=true&role=editor")).text
    )


async def test_character_navigation_keeps_suggestions_out_of_saved_issues(
    authenticated_client, sec_db
):
    from pullbox.models import IssueAppearance
    from tests.integration.metadata_identity.test_character_matches import roster

    async with sec_db.begin() as db:
        _, issues, lid, cid = await roster(db)
        db.add(
            IssueAppearance(
                issue_id=issues[0],
                kind="characters",
                position=0,
                name="Hero",
                source="comicvine_api",
                resource_id="1394",
            )
        )
        db.add(
            IssueAppearance(issue_id=issues[0], kind="characters", position=1, name="Manual name")
        )
    for pid in (lid, cid):
        path = f"/htmx/characters/{pid}/issues"
        saved = (await authenticated_client.get(path + "?library=true")).text
        assert f'href="/issues/{issues[0]}"' in saved
        assert f'href="/issues/{issues[1]}"' not in saved
        assert f'href="/issues/{issues[1]}"' in (await authenticated_client.get(path)).text
    for path in (f"/issues/{issues[0]}", f"/htmx/issues/{issues[0]}/metadata"):
        page = (await authenticated_client.get(path)).text
        assert "Hero" in page and "Manual name" in page
        assert "View issues for Manual name" not in page
        assert "library" in page and "View issues for Hero" in page
