"""A provider billing index is not authority to edit the user's selected credits."""

import pytest
from sqlalchemy import select

from pullbox.models import Base, IssueCreator
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services.metadata_issue_collection import save_issue_catalog
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed
from tests.unit.test_locg_contents import detail, story
from tests.unit.test_metadata_credits import CV, METRON, candidate


def test_identical_names_are_not_one_person():
    for source, rows in (
        (
            CV,
            [
                {"provider_id": "71", "name": "Alex Example", "role": "Writer, Inker"},
                {"provider_id": "72", "name": "Alex Example", "role": "Cover"},
            ],
        ),
        (
            METRON,
            [
                {
                    "id": 71,
                    "creator": "Alex Example",
                    "role": [{"id": 1, "name": "Writer"}, {"id": 2, "name": "Inker"}],
                },
                {"id": 72, "creator": "Alex Example", "role": [{"id": 3, "name": "Cover"}]},
            ],
        ),
    ):
        result = candidate(source, rows)
        assert len(result.credits) == 1
        assert "creator_credits" not in result.model_dump()
        observations = getattr(result, "creator_credits", ())
        assert [(c.person_id, c.role, c.scope) for c in observations] == [
            ("71", "writer", "issue"),
            ("71", "inker", "issue"),
            ("72", "cover", "cover"),
        ]
        if source == METRON:
            assert [c.role_id for c in observations] == ["1", "2", "3"]


def test_locg_distinguishes_scope_and_persists_billing():
    from pullbox.providers.metadata.locg import IssueDetails

    data = detail(
        '<section id="stories">'
        + story(1, "Story", "First")
        + story(2, "Story Excerpt", "Next")
        + '</section><section id="cover-artists"><div class="col-auto">'
        '<div class="role">Cover Artist</div>'
        '<div class="name"><a href="/people/1/name">Writer 1</a></div></div></section>'
        '<section id="credits-production"><div class="col-auto"><div class="role">Designer</div>'
        '<div class="name"><a href="/people/3/name">Designer</a></div></div></section>'
    )
    restored = IssueDetails.model_validate_json(data.model_dump_json(exclude_none=True))
    assert [(c.person_id, c.scope) for c in getattr(restored, "creator_credits", ())] == [
        ("1", "cover"),
        ("3", "production"),
    ]


async def test_existing_comicvine_person_is_linked_only_by_id(identity_probe_db):
    from pullbox.models import Creator, CreatorProfile

    _, factory, _ = identity_probe_db
    sid, iid, _ = await seed(factory)
    attrs = dict(
        identity_namespace="comicvine",
        verification_state="verified",
        evidence_kind="user_selection",
    )
    url = "https://comicvine.gamespot.com/artist/4040-71/"
    profile = candidate(
        CV,
        [
            {"provider_id": "71", "name": "Alias", "role": "Artist", "comicvine_url": url},
            {"provider_id": "72", "name": "Alias", "role": "Writer", "comicvine_url": url},
        ],
    )
    async with factory.begin() as db:
        db.add(SeriesExternalIdentity(series_id=sid, external_id="42", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="100", **attrs))
        saved = Creator(comicvine_id=71, name="Printed Name")
        db.add_all([saved, Creator(name="Alias")])
        await db.flush()
        await save_issue_catalog(db, iid, [profile])
        people = (
            await db.scalars(select(CreatorProfile).order_by(CreatorProfile.external_id))
        ).all()
        assert [(p.creator_id, p.resource_url) for p in people] == [(saved.id, url), (None, None)]
        assert saved.name == "Printed Name"
        assert not await db.scalar(select(IssueCreator.creator_id))


async def test_issue_registry_keeps_roles_and_ignores_stale_or_partial_reads(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, iid, bundle = await seed(factory)
    assert {"creator_profiles", "creator_credits"} <= set(Base.metadata.tables)
    from pullbox.models import CreatorCredit as Credit
    from pullbox.models import CreatorProfile as Person
    from pullbox.services.character_lifecycle import removing_links

    rows = [
        {
            "id": 71,
            "creator": "Alex",
            "role": [{"id": 1, "name": "Writer"}, {"id": 2, "name": "Inker"}],
        },
        {"id": 72, "creator": "Alex", "role": [{"id": 3, "name": "Cover"}]},
    ]
    profile = bundle.issues[0].model_copy(
        update={"creator_credits": candidate(METRON, rows).creator_credits}
    )
    async with factory.begin() as db:
        await save_issue_catalog(
            db, iid, [profile.model_copy(update={"series_external_id": "999999"})]
        )
        assert not await db.scalar(select(Person.id))
        await save_issue_catalog(db, iid, [profile])
        original = (await db.scalars(select(Credit.id).order_by(Credit.id))).all()
        assert len(original) == 3
        await save_issue_catalog(db, iid, [profile])
        await save_issue_catalog(
            db, iid, [profile.model_copy(update={"creator_credits": profile.creator_credits[:1]})]
        )
        assert (await db.scalars(select(Credit.id).order_by(Credit.id))).all() == original
        assert sorted(await db.scalars(select(Person.external_id))) == ["71", "72"]
        assert not await db.scalar(select(IssueCreator.creator_id))
        links = select(IssueExternalIdentity.id).where(IssueExternalIdentity.issue_id == iid)
        async with removing_links(db, links):
            await db.delete(
                await db.scalar(
                    select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == iid)
                )
            )
        assert not await db.scalar(select(Credit.id))
        assert not await db.scalar(select(Person.id))


async def test_story_billing_is_provider_scoped_and_previews_are_not_issue_credits(
    identity_probe_db,
):
    from pullbox.services.metadata_issue_contents import save_index

    _, factory, _ = identity_probe_db
    sid, iid, bundle = await seed(factory)
    data = detail(
        '<section id="stories">'
        + story(1, "Story", "First")
        + story(2, "Story Excerpt", "Next")
        + "</section>"
    )
    attrs = dict(
        identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
    )
    async with factory.begin() as db:
        db.add(SeriesExternalIdentity(series_id=sid, external_id="402", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="123", **attrs))
        await db.flush()
        await save_index(db, iid, "locg", "123", "402", data.contents)
        assert "creator_profiles" in Base.metadata.tables
        from pullbox.models import CreatorCredit, CreatorProfile

        profile = candidate(
            METRON, [{"id": 1, "creator": "Writer 1", "role": [{"id": 1, "name": "Writer"}]}]
        )
        await save_issue_catalog(
            db,
            iid,
            [bundle.issues[0].model_copy(update={"creator_credits": profile.creator_credits})],
        )
        assert sorted(await db.scalars(select(CreatorCredit.scope))) == [
            "issue",
            "preview",
            "story",
        ]
        assert sorted(await db.scalars(select(CreatorProfile.namespace))) == [
            "locg",
            "locg",
            "metron",
        ]
        assert not await db.scalar(select(IssueCreator.creator_id))


@pytest.mark.parametrize("damage", ["none", "partial", "wrong_name_id", "drift", "stale"])
async def test_only_reconcile_exact_gcd_page_splits(identity_probe_db, tmp_path, damage):
    import sqlite3
    from contextlib import closing

    from pullbox.models import ContentCredit, CreatorCredit
    from pullbox.providers.metadata.gcd_creator_registry import add_credit
    from pullbox.services.creator_index import saved_credits
    from pullbox.services.creator_registry import index_credits
    from tests.integration.metadata_identity.test_content_attribution import rich_dump
    from tests.integration.metadata_identity.test_issue_contents import refresh
    from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    path = rich_dump(tmp_path / "gcd.db")
    note = "pages 4-11, 19, 22, 25-29, 32"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript("""
            CREATE TABLE gcd_creator(id INTEGER PRIMARY KEY,gcd_official_name TEXT,deleted INTEGER);
            INSERT INTO gcd_creator VALUES (73,'Sam One',0),(74,'Sam Two',0),(75,'Deleted',1);
        """)
        conn.execute("UPDATE gcd_story_credit SET credit_name=? WHERE id=8", (note,))
    legacy = []
    add_credit(legacy, "74", "Sam", note, "story", "101", "8", "11", "2")
    if damage == "partial":
        legacy.pop()
    async with factory.begin() as db:
        await index_credits(db, iid, "gcd_local", "9000", "2999", tuple(legacy))
        first = await db.scalar(select(CreatorCredit).order_by(CreatorCredit.id))
        if damage == "wrong_name_id":
            first.name_id = "12"
        if damage == "drift":
            first.credited_as = "Different alias"
        if damage == "stale":
            link = await db.get(IssueExternalIdentity, first.identity_id)
            link.verification_state = "stale"
    query = select(CreatorCredit).where(CreatorCredit.credit_id == "8")
    if damage == "stale":
        async with factory.begin() as db:
            corrected = []
            add_credit(
                corrected, "74", "Sam", "inks", "story", "101", "8", "11", "2", credit_name=note
            )
            await index_credits(db, iid, "gcd_local", "9000", "2999", tuple(corrected))
    else:
        await refresh(factory, iid, path)
    async with factory() as db:
        rows = (await db.scalars(query.order_by(CreatorCredit.id))).all()
        if damage != "none":
            assert [c.role for c in rows] == [c.role for c in legacy]
            return
        assert [(c.role, c.raw_role, c.name_id) for c in rows] == [("inker", "inks", "11")]
        saved = await db.scalar(select(ContentCredit).where(ContentCredit.external_id == "8"))
        assert (saved.role, saved.credit_name) == ("inks", note)
        items = await saved_credits(db, iid, "gcd_local", "9000", "2999")
        assert [c.role for c in items if c.credit_id == "8"] == ["inker"]
        before = rows[0].id
    await refresh(factory, iid, path)
    async with factory() as db:
        assert [r.id for r in await db.scalars(query)] == [before]


async def test_gcd_name_authority_is_not_the_person_and_uncertain_is_not_proof(
    identity_probe_db, tmp_path
):
    import sqlite3
    from contextlib import closing

    from pullbox.models import CreatorCredit, CreatorProfile
    from tests.integration.metadata_identity.test_content_attribution import rich_dump
    from tests.integration.metadata_identity.test_issue_contents import refresh
    from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    path = rich_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        CREATE TABLE gcd_creator(id INTEGER PRIMARY KEY,gcd_official_name TEXT,deleted INTEGER);
        INSERT INTO gcd_creator VALUES (73,'Sam One',0),(74,'Sam Two',0),(75,'Deleted',1);
        CREATE TABLE gcd_issue_credit(id INTEGER PRIMARY KEY, issue_id INTEGER,creator_id INTEGER,
            credit_type_id INTEGER,credit_name TEXT,credited_as TEXT,
            uncertain INTEGER,deleted INTEGER);
        INSERT INTO gcd_credit_type VALUES(3,'editing',21);
        INSERT INTO gcd_issue_credit VALUES (19,9000,10,3,'assistant editor','S. One',0,0),
              (20,9000,12,3,'editor','',0,0);
        """)
    await refresh(factory, iid, path, commit=False)
    async with factory() as db:
        assert not await db.scalar(select(CreatorProfile.id))
    for _ in range(2):
        await refresh(factory, iid, path)
        async with factory() as db:
            assert (
                await db.execute(
                    select(
                        CreatorProfile.name,
                        CreatorCredit.name_id,
                        CreatorCredit.scope,
                        CreatorCredit.role,
                        CreatorCredit.credited_as,
                    )
                    .join_from(CreatorCredit, CreatorProfile)
                    .order_by(CreatorCredit.scope)
                )
            ).all() == [
                ("Sam One", "10", "cover", "inker", "Sam"),
                ("Sam One", "10", "issue", "assistant editor", "S. One"),
                ("Sam Two", "11", "story", "inker", "Sam"),
            ]
