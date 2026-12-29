"""Only two verified catalogs can establish a publisher, imprint or cover brand."""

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
from pullbox.models.metadata_baseline import SeriesMetadataBaseline
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local_database import validate_candidate
from pullbox.services import publisher_reconciliation as publisher_names
from pullbox.services import publisher_relationships as relationships
from pullbox.services.gcd_local_activation import ACTIVE_KEY
from pullbox.services.metadata_assembly import assemble_metadata, supplement
from pullbox.services.metadata_series_adoption import adopt_source_series_bundle
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from pullbox.services.series_unlink_library import parent_projection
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


@pytest.fixture
async def brand_catalogs(catalogs):
    factory, path, activate = catalogs
    root = relationships.get_catalog_reader().root
    with closing(sqlite3.connect(root / "bases/20260913T050000Z.db")) as db, db:
        db.execute("UPDATE publishers SET id=5420,name='Storm King Comics' WHERE id=1971")
        db.execute("UPDATE series SET publisher_id=5420 WHERE id=10")
        db.execute(
            "UPDATE dataset_manifest SET value=? WHERE key='content_sha256'",
            (json.dumps(content_hash(db)),),
        )
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            UPDATE gcd_publisher SET id=9116,name='Storm King Productions' WHERE id=2547;
            UPDATE gcd_series SET publisher_id=9116 WHERE id=2999;
            UPDATE gcd_brand_group SET id=6328,parent_id=9116,name='Storm King Productions';
            UPDATE gcd_brand SET id=7497,name='Storm King Comics';
            UPDATE gcd_brand_emblem_group SET brand_id=7497,brandgroup_id=6328;
            UPDATE gcd_issue_brand_emblem SET brand_id=7497;
            INSERT INTO gcd_brand VALUES(11015,'Storm King Comics Ten Year Anniversary',0);
            INSERT INTO gcd_brand_emblem_group VALUES(11015,6328);
            UPDATE gcd_issue_brand_emblem SET brand_id=11015 WHERE issue_id=12;
        """)
    await activate()
    data = paired()
    data.series.publisher = "Storm King Comics"
    return factory, path, activate, data


async def test_verified_cover_brand_on_add_and_refresh_is_not_an_imprint(brand_catalogs):
    factory, _, _, data = brand_catalogs
    async with factory.begin() as db:
        result = await adopt_source_series_bundle(db, data)
        assert result.snapshot.values.publisher == "Storm King Productions"
        assert result.snapshot.values.imprint is None
        assert not await db.scalar(select(Imprint.id))
        assert (await db.get(Publisher, result.series.publisher_id)).comicvine_id is None
        sid = result.series.id
    async with factory() as db:
        state = await read_series_refresh_state(db, sid)
        assert not (await relationships.preview(db)).records
        previous = state.series.baseline
        origin = next(o for o in previous.origins if o.field == "publisher")
        assert origin.source == Source.GCD_LOCAL
        assert origin.publisher_brands == (
            "Storm King Comics",
            "Storm King Comics Ten Year Anniversary",
        )
        cv = next(i for i in state.series.identities if i.namespace == IdentityNamespace.COMICVINE)
        gcd = next(i for i in state.series.identities if i.namespace == IdentityNamespace.GCD)
        without_cv = parent_projection(state.series, (cv,)).snapshot
        assert without_cv.values.publisher == "Storm King Productions"
        assert not any(o.publisher_brands for o in without_cv.origins)
        assert parent_projection(state.series, (gcd,)).snapshot.values.publisher is None
        for publisher in ("Storm King Comics", "Storm King Productions", "Storm King Comics"):
            data.series.publisher = publisher
            data.series.publication_choices = {"imprint": "Storm King Comics"}
            previous = assemble_metadata(
                MetadataEntityKind.SERIES,
                state.series.identities,
                [data.series],
                state.policies,
                now=datetime.now(UTC),
                previous=previous,
                replace_managed=True,
                fields=frozenset({"publisher", "imprint"}),
            )
            assert previous.values.publisher == "Storm King Productions"
            assert previous.values.imprint is None
        extra = supplement(
            previous, {"publisher": "Storm King Comics"}, datetime.now(UTC), state.policies
        )
        assert extra.values.publisher == "Storm King Productions"


async def test_brand_preview_apply_only_changes_series_and_rechecks_emblems(brand_catalogs):
    factory, path, activate, data = brand_catalogs
    async with factory.begin() as db:
        policy = await db.scalar(
            select(MetadataSourceConfig).where(
                MetadataSourceConfig.source == Source.COMICVINE_LOCAL
            )
        )
        policy.enabled = False
        result = await adopt_source_series_bundle(db, data)
        policy.enabled = True
        sid = result.series.id
        assert result.snapshot.values.publisher == "Storm King Comics"
    async with factory.begin() as db:
        report = await relationships.preview(db)
        assert report.ready_ids == (sid,)
        assert not report.records[0].imprint
        token = report.confirmation(5)
    with closing(sqlite3.connect(path)) as catalog, catalog:
        catalog.execute("UPDATE gcd_issue_brand_emblem SET brand_id=11015")
    await activate()
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await relationships.apply(db, 5, token, [sid])
        report = await relationships.preview(db)
        assert report.records[0].brands == ("Storm King Comics Ten Year Anniversary",)
        before = await read_series_refresh_state(db, sid)
        assert await relationships.apply(db, 5, report.confirmation(5), [sid]) == 1
        after = await read_series_refresh_state(db, sid)
        assert after.series.values.publisher == "Storm King Productions"
        assert after.series.values.imprint is None and after.series_imprint is None
        assert not await db.scalar(select(Imprint.id))
        assert before.issues == after.issues
        assert not (await relationships.preview(db)).records


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM gcd_issue_brand_emblem WHERE issue_id=12",
        "UPDATE gcd_brand SET name='Another label' WHERE id=11015",
        "UPDATE gcd_brand SET id=17 WHERE id=7497",
        "UPDATE gcd_brand_group SET parent_id=999",
        "UPDATE gcd_brand_group SET name='Storm King Comics'",
        "UPDATE gcd_issue SET no_brand=1 WHERE id=11",
        "UPDATE gcd_series SET year_began=2017 WHERE id=2999",
    ],
)
async def test_unverified_cover_brands_are_held_for_review(brand_catalogs, change):
    factory, path, activate, data = brand_catalogs
    with closing(sqlite3.connect(path)) as catalog, catalog:
        catalog.execute(change)
    await activate()
    async with factory.begin() as db:
        result = await adopt_source_series_bundle(db, data)
        assert result.snapshot.values.publisher == "Storm King Comics"
        report = await relationships.preview(db)
        assert not report.ready_ids and report.records[0].reason
        with pytest.raises(ValueError):
            await relationships.apply(db, 5, report.confirmation(5), [result.series.id])


async def test_brand_rule_does_not_erase_an_existing_imprint(brand_catalogs):
    factory, _, _, data = brand_catalogs
    data.series.publication_choices = {"imprint": "User label"}
    async with factory.begin() as db:
        result = await adopt_source_series_bundle(db, data)
        assert result.snapshot.values.publisher == "Storm King Comics"
        assert result.snapshot.values.imprint == "User label"
        report = await relationships.preview(db)
        assert not report.ready_ids and "different imprint" in report.records[0].reason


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


@pytest.fixture
async def existing_pair(catalogs):
    factory, path, activate = catalogs
    async with factory.begin() as db:
        policy = await db.scalar(
            select(MetadataSourceConfig).where(
                MetadataSourceConfig.source == Source.COMICVINE_LOCAL
            )
        )
        policy.enabled = False
        result = await adopt_source_series_bundle(db, paired())
        policy.enabled = True
        sid = result.series.id
        owner = result.series.publisher_id
        db.add(Series(title="Independent book", sort_title="Independent book", publisher_id=owner))
        await db.flush()
    return factory, sid, owner, path, activate


async def test_apply_only_reparents_selected_series_and_persists_origins(existing_pair):
    factory, sid, owner, _, _ = existing_pair
    async with factory.begin() as db:
        parent = Publisher(name="Boom! Studios", comicvine_id=812)
        explicit = Imprint(name="BOOM! - Archaia", publisher_id=owner)
        db.add_all([parent, explicit])
        await db.flush()
        issue = await db.scalar(select(Issue).where(Issue.series_id == sid))
        issue.imprint_id = explicit.id
        await db.flush()
        before = await read_series_refresh_state(db, sid)
        report = await relationships.preview(db)
        assert report.ready_ids == (sid,)
        assert report.records[0].publisher == parent.name
        token = report.confirmation(5)
        assert await relationships.apply(db, 5, token, [sid]) == 1
    async with factory.begin() as db:
        after = await read_series_refresh_state(db, sid)
        assert after.series.baseline_revision == before.series.baseline_revision + 1
        assert (
            after.series.values.publisher == after.series.baseline.values.publisher == parent.name
        )
        assert after.series_imprint == after.series.baseline.values.imprint == "Archaia"
        origins = {o.field: o for o in after.series.baseline.origins}
        assert origins["publisher"].source == Source.GCD_LOCAL
        assert origins["imprint"].derivation == "normalization"
        assert after.series.identities == before.series.identities
        assert (await db.get(Publisher, owner)).name == "Archaia"
        assert (await db.get(Publisher, parent.id)).comicvine_id == 812
        assert (await db.get(Series, sid)).publisher_id == parent.id
        assert await db.scalar(select(Series.publisher_id).where(Series.id != sid)) == owner
        assert (await db.get(Issue, issue.id)).imprint_id == explicit.id
        assert [i.baseline for i in before.issues] == [i.baseline for i in after.issues]
        assert not (await relationships.preview(db)).records
        with pytest.raises(ValueError):
            await relationships.apply(db, 5, token, [sid])
        # The new imprint must not block a later, separately approved change
        # to casing that keeps both the publisher and imprint IDs intact.
        names = await publisher_names.preview(db)
        assert names.ready == 1 and not names.held
        imprint_id = (await db.get(Series, sid)).imprint_id
        assert (
            await publisher_names.apply(db, 5, names.confirmation(5), [f"rename:{parent.id}"]) == 1
        )
        renamed = await read_series_refresh_state(db, sid)
        assert renamed.series.values.publisher == "BOOM! Studios"
        assert renamed.series_imprint == "Archaia"
        assert (await db.get(Series, sid)).imprint_id == imprint_id
        assert (await db.get(Issue, issue.id)).imprint_id == explicit.id


async def test_case_change_must_not_move_imprints_to_another_publisher(existing_pair):
    factory, sid, _, _, _ = existing_pair
    async with factory.begin() as db:
        parent = Publisher(name="Boom! Studios")
        db.add(parent)
        await db.flush()
        token = (await relationships.preview(db)).confirmation(5)
        await relationships.apply(db, 5, token, [sid])
        db.add(Publisher(name="BOOM! Studios"))
        await db.flush()
        names = await publisher_names.preview(db)
        assert names.ready == 0 and len(names.held) == 1
        assert (await db.get(Series, sid)).publisher_id == parent.id


async def test_relationship_confirmation_is_bound_to_preview_user_and_selection(
    existing_pair, monkeypatch
):
    from itsdangerous import TimestampSigner

    factory, sid, owner, _, _ = existing_pair
    async with factory.begin() as db:
        report = await relationships.preview(db)
        token = report.confirmation(5)
        for user, proof, selected in (
            (6, token, [sid]),
            (5, "invalid", [sid]),
            (5, token, []),
            (5, token, [sid, sid]),
            (5, token, [sid, sid + 1]),
        ):
            with pytest.raises(ValueError):
                await relationships.apply(db, user, proof, selected)
        now = TimestampSigner("example").get_timestamp()
        monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: now + 901)
        with pytest.raises(ValueError, match="expired"):
            await relationships.apply(db, 5, token, [sid])
        assert (await db.get(Series, sid)).publisher_id == owner


@pytest.mark.parametrize("changed", ["revision", "locked", "links", "catalog", "missing", "target"])
async def test_relationship_apply_rejects_changed_evidence(existing_pair, changed):
    factory, sid, owner, path, activate = existing_pair
    async with factory.begin() as db:
        token = (await relationships.preview(db)).confirmation(5)
        row = await db.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == sid)
        )
        if changed == "revision":
            row.revision += 1
        elif changed == "locked":
            saved = json.loads(row.snapshot_json)
            next(o for o in saved["origins"] if o["field"] == "publisher")["user_override"] = True
            row.snapshot_json = json.dumps(saved)
        elif changed == "links":
            link = await db.scalar(
                select(SeriesExternalIdentity).where(
                    SeriesExternalIdentity.identity_namespace == IdentityNamespace.METRON
                )
            )
            link.verification_state = "stale"
        elif changed == "missing":
            await db.delete(row)
        elif changed == "target":
            db.add(Publisher(name="BOOM! Studios"))
    if changed == "catalog":
        with closing(sqlite3.connect(path)) as catalog, catalog:
            catalog.execute("UPDATE gcd_issue SET no_brand=1 WHERE id=12")
        await activate()
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await relationships.apply(db, 5, token, [sid])
        assert (await db.get(Series, sid)).publisher_id == owner
        assert (await relationships.preview(db)).ready_ids == (
            (sid,) if changed in {"revision", "target"} else ()
        )


async def test_relationship_failure_rolls_back_all_writes(existing_pair, monkeypatch):
    factory, sid, owner, _, _ = existing_pair
    async with factory.begin() as db:
        token = (await relationships.preview(db)).confirmation(5)

        async def fail(session, writes, *, workflow):
            assert workflow == "reconcile"
            assert await session.scalar(select(Imprint.id))
            raise ValueError("interrupted")

        monkeypatch.setattr(relationships, "save_metadata_baselines", fail)
        with pytest.raises(ValueError, match="interrupted"):
            await relationships.apply(db, 5, token, [sid])
        assert not await db.scalar(select(Imprint.id))
        assert not await db.scalar(select(Publisher.id).where(Publisher.id != owner))
        assert (await db.get(Series, sid)).publisher_id == owner
