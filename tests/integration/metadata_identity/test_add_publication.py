"""Provider Add and arc seeding must agree without treating a book as its parent."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import func, select

from pullbox.core.edition_evidence import EditionPrinting, GcdEditionSeries
from pullbox.core.events import EventBus
from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Issue, Series
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.publication import PublicationClassification
from pullbox.models.story_arc import IssueStoryArc
from pullbox.schemas.metadata_sources import (
    ProviderIssueRead,
    ProviderSeriesRead,
    ProviderStoryArcRead,
)
from pullbox.services.metadata_arc_catalog import project_source_arc_catalog
from pullbox.services.metadata_series_add import source_series_add_transaction
from pullbox.services.metadata_series_adoption import (
    SeriesAdoptionError,
    SourceSeriesBundle,
    fetch_source_series_bundle,
)
from pullbox.services.metadata_series_preview import preview_series_folder, preview_source_series
from pullbox.services.story_arc_catalog import StoryArcCatalogService
from pullbox.services.story_arc_catalog_types import SourceArcCatalogEvidence
from tests.api.test_gcd_local import gcd_dump
from tests.integration.metadata_identity.test_source_arc_catalog import _add, _setup
from tests.unit.test_gcd_local_arcs import registry
from tests.unit.test_story_arc_catalog import _root_policy


@pytest.fixture
async def library(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    root = await _setup(factory, tmp_path)
    async with factory.begin() as session:
        session.add(_root_policy(root, "{Series} ({Year}) [{ComicVineId}]"))
        for priority, source in enumerate([Source.GCD_API_V2, Source.GCD_LOCAL], 4):
            session.add(
                MetadataSourceConfig(
                    source=source.value, enabled=True, priority=priority, revision=1
                )
            )
    return factory, root


def book(source=Source.GCD_API_V2, number="[nn]"):
    ids = dict(source=source, identity_namespace=source.identity_namespace)
    parent = ProviderSeriesRead(
        **ids,
        external_id="124591",
        title="Persephone",
        issue_count=1,
        year_start=2018,
        year_end=2018,
        publication_choices={"binding": "hardcover"},
        edition_catalog=GcdEditionSeries("graphic novel", "hardcover", 1, "1809007"),
    )
    issue = ProviderIssueRead(
        **ids,
        external_id="1809007",
        series_external_id=parent.external_id,
        issue_number_text=number,
        edition_printing=EditionPrinting(True, True, 2018, None),
    )
    return SourceSeriesBundle(parent, (issue,), 1, 1)


async def add(factory, root, data):
    async with (
        factory() as session,
        source_series_add_transaction(
            session, data, library_root_id=root, search_on_add=False, event_bus=EventBus()
        ) as result,
    ):
        return result.series.id


async def arc(factory, root, data):
    src = data.series.source
    info = ProviderStoryArcRead(
        source=src,
        identity_namespace=src.identity_namespace,
        external_id="65",
        title="Reviewed arc",
        declared_issue_count=1,
    )
    preview = project_source_arc_catalog(
        SourceArcCatalogEvidence(info, data.issues, (data.series,)), 1
    )
    async with factory.begin() as session:
        await _add(StoryArcCatalogService(source=src, source_revision=1), session, preview, root)


async def test_single_printing_projects_only_the_library_number(library):
    factory, root = library
    data = book()
    sid = await add(factory, root, data)
    assert data.issues[0].issue_number_text == "[nn]"
    assert await add(factory, root, data) == sid
    async with factory() as session:
        assert (await session.scalars(select(Issue.issue_number_text))).all() == ["1"]


async def test_existing_gcd_parent_does_not_prove_a_different_book(library):
    factory, root = library
    original = book(number="1")
    original.issues[0].external_id = "1758234"
    await add(factory, root, original)
    with pytest.raises(SeriesAdoptionError, match="issue"):
        await add(factory, root, book())


@pytest.mark.parametrize("singleton", [True, False])
async def test_local_catalog_projects_only_a_verified_singleton_for_add(
    library, tmp_path, singleton
):
    factory, root = library
    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER;
            ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT;
            ALTER TABLE gcd_series ADD COLUMN binding TEXT;
            UPDATE gcd_series SET year_ended=2001, publishing_format='graphic novel',
               binding='hardcover' WHERE id=3001;
            UPDATE gcd_issue SET variant_of_id=NULL, number='[nn]', key_date='2001-02-01'
              WHERE id=15;
        """)
        db.execute("UPDATE gcd_series SET is_singleton=? WHERE id=3001", (int(singleton),))
    provider = await registry(path)
    args = (provider, Source.GCD_LOCAL, "3001")
    preview = await preview_source_series(*args)
    raw = await fetch_source_series_bundle(*args, source_revision=1)
    prepared = await fetch_source_series_bundle(*args, source_revision=1, for_add=True)
    assert raw.issues[0].issue_number_text == "[nn]"
    assert preview.issues.data.results[0].issue_number_text == ("1" if singleton else "[nn]")
    assert prepared.uses_library_number == singleton
    if singleton:
        await add(factory, root, prepared)
    else:
        with pytest.raises(SeriesAdoptionError):
            await add(factory, root, prepared)


@pytest.mark.parametrize("reason", ["variant", "different_member", "uncertain", "multiple"])
async def test_unsafe_singleton_does_not_guess(library, reason):
    factory, root = library
    data = book()
    if reason == "variant":
        data.issues[0].edition_printing = EditionPrinting(False, True, 2018, None)
    elif reason == "different_member":
        data.series.edition_catalog = GcdEditionSeries("graphic novel", "hardcover", 1, "73")
    elif reason == "uncertain":
        data.series.publication_choices["year_start_uncertain"] = True
    else:
        data.series.issue_count = 2
    with pytest.raises(SeriesAdoptionError):
        await add(factory, root, data)
    async with factory() as session:
        assert not await session.scalar(select(Series.id))


@pytest.mark.parametrize("source", [Source.GCD_LOCAL, Source.GCD_API_V2])
@pytest.mark.parametrize("linked", [True, False])
async def test_arc_unnumbered_requires_exact_verified_parent_and_issue(library, source, linked):
    factory, root = library
    if linked:
        await add(factory, root, book(number="1"))
    await arc(factory, root, book(source))
    async with factory() as session:
        row = (await session.scalars(select(IssueStoryArc))).one()
        assert (row.issue_id is not None) == linked
        assert row.source_issue_number_text == ("1" if linked else "[nn]")
        assert await session.scalar(select(func.count()).select_from(Issue)) == int(linked)


@pytest.mark.parametrize("via_arc", [True, False])
async def test_metron_preview_and_arc_reservation_use_verified_crosswalk_and_binding(
    library, via_arc
):
    factory, root = library
    data = book(Source.METRON_API, "1")
    data.series.cross_identities = [
        ExternalIdentityRef(IdentityNamespace.COMICVINE, Kind.SERIES, "110930")
    ]
    async with factory() as session:
        folder = await preview_series_folder(
            session, data.series, await session.get(LibraryRoot, root)
        )
    if via_arc:
        await arc(factory, root, data)
    else:
        await add(factory, root, data)
    async with factory() as session:
        series = (await session.scalars(select(Series))).one()
        assert "110930" in folder and Path(series.path).name == folder
        assert Path(series.path).is_dir() != via_arc
        assert not series.monitored
        assert await session.scalar(select(PublicationClassification.binding)) == "hardcover"


async def test_identical_book_needs_review_but_other_binding_can_be_added(library):
    factory, root = library
    await add(factory, root, book(number="1"))
    other = book(Source.METRON_API, "1")
    with pytest.raises(SeriesAdoptionError, match="Link provider"):
        await add(factory, root, other)
    other.series.publication_choices["binding"] = "trade paperback"
    await add(factory, root, other)
    async with factory() as session:
        assert await session.scalar(select(func.count()).select_from(Series)) == 2
