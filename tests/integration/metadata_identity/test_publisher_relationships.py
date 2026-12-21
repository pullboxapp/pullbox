"""Only two verified catalogs can establish a new series' imprint relationship."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Imprint, Issue, Publisher, Series
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local_database import validate_candidate
from pullbox.services import publisher_relationships as relationships
from pullbox.services.gcd_local_activation import ACTIVE_KEY
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_series_adoption import adopt_source_series_bundle
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from tests.api.test_gcd_local import gcd_dump
from tests.catalog_fixtures import content_hash
from tests.integration.metadata_identity.test_series_adoption import (  # noqa: F401
    bundle,
    configured_sources,
)
from tests.unit.test_catalog_reader import installed_reader


@pytest.fixture
async def catalogs(identity_probe_db, tmp_path, monkeypatch):
    _, factory, _ = identity_probe_db
    reader = installed_reader(tmp_path)
    with closing(sqlite3.connect(reader.root / "bases/20260913T050000Z.db")) as db, db:
        db.execute("UPDATE publishers SET id=1971,name='Archaia' WHERE id=1")
        db.execute("UPDATE series SET publisher_id=1971 WHERE id=10")
        db.execute(
            "UPDATE dataset_manifest SET value=? WHERE key='content_sha256'",
            (json.dumps(content_hash(db)),),
        )
    monkeypatch.setattr(relationships, "get_catalog_reader", lambda: reader)
    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            INSERT INTO gcd_publisher VALUES(2547,'Boom! Studios',0);
            ALTER TABLE gcd_publisher ADD COLUMN year_began_uncertain INTEGER DEFAULT 1;
            ALTER TABLE gcd_series ADD COLUMN year_began_uncertain INTEGER DEFAULT 0;
            UPDATE gcd_series SET name='Batman',year_began=2016,publisher_id=2547 WHERE id=2999;
            ALTER TABLE gcd_issue ADD COLUMN no_brand INTEGER DEFAULT 0;
            CREATE TABLE gcd_brand(id INTEGER PRIMARY KEY,name TEXT,deleted INTEGER);
            CREATE TABLE gcd_issue_brand_emblem(id INTEGER, issue_id INTEGER, brand_id INTEGER);
            CREATE TABLE gcd_brand_emblem_group(brand_id INTEGER,brandgroup_id INTEGER);
            CREATE TABLE gcd_brand_group(id INTEGER PRIMARY KEY,name TEXT,
                parent_id INTEGER,deleted INTEGER);
            INSERT INTO gcd_brand VALUES(77,'Archaia anniversary',0);
            INSERT INTO gcd_brand_group VALUES(5067,'Archaia',2547,0);
            INSERT INTO gcd_brand_emblem_group VALUES(77,5067);
            INSERT INTO gcd_issue_brand_emblem VALUES(1,10,77),(2,11,77),(3,12,77);
        """)

    async def activate():
        snapshot = await validate_candidate(str(path))
        async with factory.begin() as db:
            policy = await db.scalar(
                select(MetadataSourceConfig).where(MetadataSourceConfig.source == Source.GCD_LOCAL)
            )
            policy.settings = {"database_path": str(path)}
            await db.merge(
                SystemConfig(key=ACTIVE_KEY, value=snapshot.model_dump_json(), value_type="string")
            )

    await activate()
    return factory, path, activate


def paired():
    data = bundle(numbers=("1", "2", "3"))
    data.series.title = "Batman"
    data.series.year_start = 2016
    data.series.publisher = "Archaia"
    data.series.cross_identities = [
        ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.SERIES, "10"),
        ExternalIdentityRef(IdentityNamespace.GCD, MetadataEntityKind.SERIES, "2999"),
    ]
    return data


async def test_only_new_adds_get_the_verified_pair(catalogs):
    factory, _, _ = catalogs
    data = paired()
    async with factory.begin() as db:
        result = await adopt_source_series_bundle(db, data)
        sid = result.series.id
        assert result.snapshot.values.publisher == "BOOM! Studios"
        assert result.snapshot.values.imprint == "Archaia"
        assert data.series.publisher == "Archaia"
        parent = await db.get(Publisher, result.series.publisher_id)
        assert parent.comicvine_id is None
        assert (await db.get(Imprint, result.series.imprint_id)).publisher_id == parent.id
        assert not any(await db.scalars(select(Issue.imprint_id)))
    async with factory() as db:
        state = await read_series_refresh_state(db, sid)
        assert state.series_imprint == "Archaia"
        assert state.series.baseline.values.publisher == "BOOM! Studios"
        assert not (await relationships.preview(db)).records
        # Even with Metron ranked above GCD, a later refresh should not
        # promote the very imprint that was classified on this add.
        refreshed = assemble_metadata(
            MetadataEntityKind.SERIES,
            state.series.identities,
            [data.series],
            state.policies,
            now=datetime.now(UTC),
            current=state.series.values,
            previous=state.series.baseline,
            replace_managed=True,
            fields=frozenset({"publisher", "imprint"}),
        )
        assert refreshed.values.publisher == "BOOM! Studios"
        assert refreshed.values.imprint == "Archaia"


@pytest.mark.parametrize(
    "reason",
    [
        "wrong year",
        "missing id",
        "other publisher",
        "explicit imprint",
        "mixed groups",
        "wrong parent",
        "changed dump",
        "uncertain year",
    ],
)
async def test_incomplete_or_conflicting_evidence_does_not_override_add(catalogs, reason):
    factory, path, activate = catalogs
    data = paired()
    if reason == "wrong year":
        data.series.year_start = 2017
    elif reason == "missing id":
        data.series.cross_identities.pop()
    elif reason == "other publisher":
        data.series.publisher = "Another Press"
    elif reason == "explicit imprint":
        data.series.publication_choices = {"imprint": "Other Line"}
    else:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                {
                    "mixed groups": "UPDATE gcd_issue SET no_brand=1 WHERE id=12",
                    "wrong parent": "UPDATE gcd_brand_group SET parent_id=1",
                    "changed dump": "UPDATE gcd_issue SET title='Changed' WHERE id=10",
                    "uncertain year": "UPDATE gcd_series SET year_began_uncertain=1",
                }[reason]
            )
        if reason != "changed dump":
            await activate()
    async with factory.begin() as db:
        result = await adopt_source_series_bundle(db, data)
        assert result.snapshot.values.publisher == data.series.publisher
        assert result.snapshot.values.imprint == (
            "Other Line" if reason == "explicit imprint" else None
        )


async def test_preview_and_repeated_add_do_not_reparent_existing_series(catalogs):
    factory, _, _ = catalogs
    data = paired()
    async with factory.begin() as db:
        policy = await db.scalar(
            select(MetadataSourceConfig).where(
                MetadataSourceConfig.source == Source.COMICVINE_LOCAL
            )
        )
        policy.enabled = False
        added = await adopt_source_series_bundle(db, data)
        sid = added.series.id
        assert added.snapshot.values.publisher == "Archaia"
        policy.enabled = True
    async with factory.begin() as db:
        before = await read_series_refresh_state(db, sid)
        report = await relationships.preview(db)
        assert report.compared == 1 and len(report.records) == 1
        row = report.records[0]
        assert row.verified and row.publisher == "BOOM! Studios" and row.imprint == "Archaia"
        assert not db.dirty and not db.new
        assert not (await adopt_source_series_bundle(db, data)).created
        assert (await db.get(Series, sid)).imprint_id is None
        assert (await read_series_refresh_state(db, sid)).series.values == before.series.values
        link = await db.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == IdentityNamespace.GCD
            )
        )
        link.verification_state = "stale"
        await db.flush()
        assert not (await relationships.preview(db)).records
