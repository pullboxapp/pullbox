"""Publisher and imprint resolution on both supported databases."""

import asyncio

import pytest
from sqlalchemy import select

from pullbox.models import Imprint, Publisher
from pullbox.providers.metadata.comicvine import _series_metadata_from_item
from pullbox.services.metadata_imprints import ensure_imprints
from pullbox.services.metadata_service import MetadataService
from pullbox.services.publisher_registry import custom_aliases, edit_alias, resolve_publisher
from pullbox.services.story_arc_catalog_persistence import publisher_id


async def test_registry_shared_across_ingress_paths(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        first = await MetadataService._ensure_publisher(db, "Marvel")
        assert await publisher_id(db, "  MARVEL   comics  ") == first
        assert (await db.get(Publisher, first)).name == "Marvel Comics"
        second = await publisher_id(db, "Little   Tree")
        assert await MetadataService._ensure_publisher(db, "little tree") == second
        assert await publisher_id(db, "Little Tree Comics") != second
        assert await publisher_id(db, "Marvel UK") != first
        assert await publisher_id(db, "Archaia") != await publisher_id(db, "BOOM! - Archaia")


async def test_catalog_aliases_reuse_the_same_row_but_never_override_ids(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        owner = await resolve_publisher(db, "Titan Comics", comicvine_id=4212, create=True)
        assert await MetadataService._ensure_publisher(db, "Titan") == owner.id
        assert await publisher_id(db, "TITAN") == owner.id
        with pytest.raises(ValueError, match="Conflicting publisher IDs"):
            await resolve_publisher(db, "Titan", comicvine_id=99, create=True)
        assert (await db.scalars(select(Publisher.name))).all() == ["Titan Comics"]


async def test_existing_rows_are_not_reassigned_or_renamed_by_a_lookup(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        legacy = Publisher(name="Image")
        db.add(legacy)
        await db.flush()
        assert await publisher_id(db, "Image Comics") == legacy.id
        assert legacy.name == "Image"
        full = Publisher(name="Image Comics")
        db.add(full)
        await db.flush()
        assert await publisher_id(db, "Image") == full.id
        assert (await db.scalars(select(Publisher.name).order_by(Publisher.id))).all() == [
            "Image",
            "Image Comics",
        ]


async def test_simultaneous_aliases_have_one_owner(identity_probe_db):
    _, factory, _ = identity_probe_db

    async def add(name):
        async with factory.begin() as db:
            return await MetadataService._ensure_publisher(db, name)

    ids = await asyncio.gather(add("DC"), add("dc comics"), add("DC Comics"))
    assert len(set(ids)) == 1


async def test_imprints_are_scoped_to_their_own_publisher(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        dc = await publisher_id(db, "DC Comics")
        other = await publisher_id(db, "Other")
        keys = {
            (dc, "Vertigo Comics"),
            (dc, "Vertigo"),
            (other, "Vertigo Comics"),
            (other, "Vertigo"),
        }
        result = await ensure_imprints(db, keys)
        assert set(result) == keys
        assert result[dc, "Vertigo Comics"] == result[dc, "Vertigo"]
        assert len(set(result.values())) == 3
        assert (await db.get(Imprint, result[dc, "Vertigo"])).name == "Vertigo"


async def test_alias_edits_are_reversible_without_merging_rows(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        owner = await publisher_id(db, "Little Tree Comics")
        await edit_alias(db, "LTC", "Little Tree Comics")
        assert await publisher_id(db, "ltc") == owner
        assert (await resolve_publisher(db, " LTC ")).name == "Little Tree Comics"
        for alias, target in [
            ("LTC", "Marvel Comics"),
            ("ABC", "LTC"),
            ("Marvel", "DC Comics"),
            ("Little Tree Comics", "DC Comics"),
            ("A/BC", "Marvel"),
            ("A", "B"),
            ("A", "A"),
        ]:
            with pytest.raises(ValueError):
                await edit_alias(db, alias, target)
        assert await custom_aliases(db) == {"LTC": "Little Tree Comics"}
        await edit_alias(db, "LTC", None)
        assert (await resolve_publisher(db, "LTC")).id is None
        assert (await db.get(Publisher, owner)).name == "Little Tree Comics"


async def test_id_takes_precedence_but_does_not_merge_publishers(identity_probe_db):
    _, factory, _ = identity_probe_db
    data = _series_metadata_from_item(
        {"publisher": {"id": 12, "name": "Marvel"}}, fallback_provider_id="17"
    )
    assert data.publisher_comicvine_id == 12
    async with factory.begin() as db:
        full = await resolve_publisher(
            db, data.publisher, comicvine_id=data.publisher_comicvine_id, create=True
        )
        assert (await resolve_publisher(db, "Other spelling", comicvine_id=12)).id == full.id
        other = await resolve_publisher(db, "Other", comicvine_id=13, create=True)
        for name, identity in [("Marvel Comics", 13), ("Other", 12), ("Marvel", 14)]:
            with pytest.raises(ValueError):
                await resolve_publisher(db, name, comicvine_id=identity, create=True)
        assert (await db.get(Publisher, other.id)).comicvine_id == 13
        assert (await db.get(Publisher, full.id)).comicvine_id == 12
