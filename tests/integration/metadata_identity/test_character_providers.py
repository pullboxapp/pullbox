"""Provider-scoped cast in the registry, independent of editable field priority."""

import sqlite3
from contextlib import closing

from sqlalchemy import delete

from pullbox.api.v1 import covers
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.gcd_cast import api_cast
from pullbox.services import character_registry
from pullbox.services.metadata_issue_collection import save_issue_catalog
from tests.integration.metadata_identity.test_content_appearances import appearances
from tests.integration.metadata_identity.test_issue_contents import refresh, registry
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed


async def test_comicvine_is_a_separate_verified_issue_credit(identity_probe_db):
    _, factory, _ = identity_probe_db
    sid, iid, bundle = await seed(factory)
    attrs = dict(
        identity_namespace="comicvine",
        verification_state="verified",
        evidence_kind="user_selection",
    )
    names = dict(list_choices={"characters": ("Lee",)}, resource_ids={"characters": ("60",)})
    metron = bundle.issues[0].model_copy(update=names)
    cv = metron.model_copy(
        update=dict(
            **names,
            source=MetadataSource.COMICVINE_API,
            identity_namespace=IdentityNamespace.COMICVINE,
            external_id="83",
            series_external_id="84",
        )
    )
    async with factory.begin() as db:
        db.add(SeriesExternalIdentity(series_id=sid, external_id="84", **attrs))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="83", **attrs))
        await db.flush()
        await save_issue_catalog(
            db,
            iid,
            [
                cv.model_copy(update={"series_external_id": "85"}),
                cv.model_copy(update={"resource_ids": {"characters": (None,)}}),
            ],
        )
        assert not await character_registry.cast(db, iid)
        await save_issue_catalog(db, iid, [metron, cv, cv])
        rows = await character_registry.cast(db, iid)
        assert len({r.id for r in rows}) == 2
        person = next(r for r in rows if r.source == "comicvine_api")
        assert person.name == "Lee" and person.external_id == "60"
        assert person.universe_id is person.role is person.portrait_url is None
        assert not (await covers.get_character(person.id, None, db))["portrait_url"]
        await db.execute(
            delete(IssueExternalIdentity).where(
                IssueExternalIdentity.identity_namespace == "comicvine"
            )
        )
        assert [r.source for r in await character_registry.cast(db, iid)] == ["metron_api"]


def linked_catalog(path):
    appearances(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        ALTER TABLE gcd_character ADD COLUMN name TEXT;
        UPDATE gcd_character SET name='Lee';
        CREATE TABLE gcd_character_relation_type(
            id INTEGER PRIMARY KEY,type TEXT,reverse_type TEXT);
        CREATE TABLE gcd_character_relation(id INTEGER PRIMARY KEY,from_character_id INT,
            to_character_id INT,relation_type_id INT,notes TEXT);
        INSERT INTO gcd_character_relation_type VALUES(2,'alias of','secret identity of');
        INSERT INTO gcd_character_relation VALUES(187,60,61,2,'explicit');
        ALTER TABLE gcd_group ADD COLUMN name TEXT;
        UPDATE gcd_group SET name='Watch';
        ALTER TABLE gcd_story_character ADD COLUMN group_universe_id INT;
        UPDATE gcd_story_character SET group_universe_id=71 WHERE id=1;
        CREATE TABLE gcd_story_character_group(
            id INTEGER PRIMARY KEY,storycharacter_id INT,group_id INT);
        INSERT INTO gcd_story_character_group VALUES(36,1,80);
        UPDATE gcd_character_name_detail SET name='Alias' WHERE id=6;
        """)
    return path


async def test_gcd_cover_is_not_a_main_cast_suggestion(tmp_path):
    reader = await registry(linked_catalog(tmp_path / "gcd.db"))
    result = await reader.issue(MetadataSource.GCD_LOCAL, "9000")
    assert result.data.list_choices["characters"] == ("Alias",)
    assert api_cast(
        [
            {"type": {"id": 6}, "characters": "Cover"},
            {"type": {"id": 7}, "characters": "Cover reprint"},
            {"type": {"id": 19}, "characters": "Hero"},
        ]
    ) == (("appearance", "Hero"),)


async def test_gcd_partial_roster_cannot_remove_a_character_team(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    path = linked_catalog(tmp_path / "gcd.db")
    await refresh(factory, iid, path)
    with closing(sqlite3.connect(path)) as source, source:
        source.execute("UPDATE gcd_story_character SET notes='Changed' WHERE id=1")
        source.execute("DELETE FROM gcd_story_character_group")
    await refresh(factory, iid, path)
    async with factory() as db:
        first, _ = await character_registry.cast(db, iid)
        assert [(t.external_id, t.universe_id) for t in first.teams] == [("80", "71")]


async def test_gcd_uses_canonical_character_but_keeps_credited_name_and_edges(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    path = linked_catalog(tmp_path / "gcd.db")
    await refresh(factory, iid, path)
    await refresh(factory, iid, path)
    async with factory() as db:
        main = await character_registry.cast(db, iid)
        assert len(main) == 2
        first, second = main
        assert first.id == second.id and first.external_id == "60"
        assert (
            first.source == "gcd_local" and first.name == "Alias" and first.name_external_id == "6"
        )
        assert first.universe_id == "70" and first.role == "featured" and first.is_flashback
        assert second.is_death and second.is_origin and not second.teams
        assert [(t.external_id, t.name, t.universe_id) for t in first.teams] == [
            ("80", "Watch", "71")
        ]
        rows = await character_registry.cast(db, iid, include_supplemental=True)
        assert len(rows) == 3
        other = next(r for r in rows if r.external_id == "61")
        assert other.id != first.id and other.content_kind == "supplement"
        assert other.portrait_url is first.portrait_url is None
        details = await covers.get_character(first.id, None, db)
        assert details["name"] == "Lee"
        (edge,) = details["relationships"]["characters"]
        assert (edge["kind"], edge["external_id"], edge["name"]) == ("alias of", "61", "Lee")
        reverse = await covers.get_character(other.id, None, db)
        assert reverse["relationships"]["characters"][0]["kind"] == "secret identity of"
    with closing(sqlite3.connect(path)) as source, source:
        source.execute("DELETE FROM gcd_story_character WHERE id=2")
        source.execute("UPDATE gcd_character_relation SET to_character_id=60")
        source.execute("DELETE FROM gcd_story_character_group")
        source.execute("ALTER TABLE gcd_character DROP COLUMN name")
    await refresh(factory, iid, path)
    async with factory() as db:
        assert await character_registry.cast(db, iid) == main
        assert await covers.get_character(first.id, None, db) == details
