"""Provider Add and arc seeding must agree without treating a book as its parent."""

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import func, select

from pullbox.core.edition_evidence import EditionPrinting, GcdEditionSeries
from pullbox.core.events import EventBus
from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.publication import PublicationClassification
from pullbox.models.series import IssueCatalogState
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
        for priority, source in enumerate(
            [Source.GCD_API_V2, Source.GCD_LOCAL, Source.COMICVINE_LOCAL, Source.COMICVINE_API], 4
        ):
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


async def partial_catalog(library, source=Source.METRON_API):
    factory, root = library
    seed = book(source, "2")
    seed.series.issue_count = 3
    await arc(factory, root, seed)
    async with factory.begin() as session:
        series = (await session.scalars(select(Series))).one()
        series.monitored = True
        issue = (await session.scalars(select(Issue))).one()
        issue.status = IssueStatus.OWNED
        issue.title = "My own title"
        sid = series.id
    items = tuple(
        seed.issues[0].model_copy(
            update={
                "issue_number_text": str(index),
                "external_id": str(1809005 + index),
                "title": f"Provider {index}",
            }
        )
        for index in (1, 2, 3)
    )
    return factory, sid, replace(seed, issues=items, catalog_total=3)


@pytest.mark.parametrize(
    "source",
    [
        Source.METRON_API,
        Source.GCD_LOCAL,
        Source.GCD_API_V2,
        Source.COMICVINE_API,
        Source.COMICVINE_LOCAL,
    ],
)
async def test_complete_only_missing_issues_keeps_chapter_and_monitoring(library, source):
    from pullbox.services.series_completion import apply_completion, preview_completion

    factory, sid, bundle = await partial_catalog(library, source)
    async with factory.begin() as session:
        plan = await preview_completion(session, sid, bundle, actor_id=5)
        assert plan.additions == ("1", "3") and plan.existing == 1
        assert await session.scalar(select(func.count()).select_from(Issue)) == 1
        chapter = (await session.scalars(select(IssueStoryArc))).one()
        original = (chapter.issue_id, chapter.sequence_number)
    async with factory.begin() as session:
        await apply_completion(session, sid, bundle, actor_id=5, token=plan.token)
    async with factory.begin() as session:
        series = await session.get(Series, sid)
        assert series.issue_catalog_state == IssueCatalogState.COMPLETE
        assert series.issue_count == 3 and series.monitored
        assert not Path(series.path).exists()
        rows = (await session.scalars(select(Issue).order_by(Issue.issue_number))).all()
        assert [(i.title, i.status) for i in rows] == [
            ("Provider 1", IssueStatus.SKIPPED),
            ("My own title", IssueStatus.OWNED),
            ("Provider 3", IssueStatus.SKIPPED),
        ]
        chapter = (await session.scalars(select(IssueStoryArc))).one()
        assert (chapter.issue_id, chapter.sequence_number) == original
        assert rows[1].id == original[0]
        assert await session.scalar(select(func.count()).select_from(IssueExternalIdentity)) == 3
        with pytest.raises(ValueError):
            await apply_completion(session, sid, bundle, actor_id=5, token=plan.token)


@pytest.mark.parametrize(
    "change", ["renumber", "wrong_id", "incomplete", "stale", "actor", "policy", "relinked"]
)
async def test_completion_refuses_changed_or_unproven_catalogs(library, change):
    from pullbox.services.series_completion import apply_completion, preview_completion

    factory, sid, data = await partial_catalog(library)
    async with factory.begin() as session:
        plan = await preview_completion(session, sid, data, actor_id=5)
        if change == "relinked":
            claim = (await session.scalars(select(IssueExternalIdentity))).one()
            claim.revision += 1
    if change == "renumber":
        data.issues[1].issue_number_text = "4"
    elif change == "wrong_id":
        data.issues[1].external_id = "1555"
    elif change == "stale":
        data.issues[0].external_id = "1555"
    elif change == "policy":
        data = replace(data, source_revision=2)
    elif change == "incomplete":
        data = replace(data, issues=data.issues[:-1])
    async with factory.begin() as session:
        with pytest.raises(ValueError):
            await apply_completion(
                session, sid, data, actor_id=6 if change == "actor" else 5, token=plan.token
            )
        assert await session.scalar(select(func.count()).select_from(Issue)) == 1
        assert (await session.get(Series, sid)).issue_catalog_state == IssueCatalogState.PARTIAL


async def test_completion_preserves_owned_chapter_file_and_existing_sidecar(library):
    from pullbox.services.series_completion import apply_completion, preview_completion

    factory, sid, bundle = await partial_catalog(library)
    async with factory.begin() as session:
        folder = Path((await session.get(Series, sid)).path)
        assert folder.is_relative_to(Path((await session.get(LibraryRoot, library[1])).path))
        folder.mkdir(parents=True)
        comic = folder / "chapter.cbz"
        with ZipFile(comic, "w") as archive:
            archive.writestr("ComicInfo.xml", "<ComicInfo><Number>2</Number></ComicInfo>")
        (folder / "series.json").write_bytes(b'{"name":"Custom title"}')
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
        digest = hashlib.sha256(comic.read_bytes()).hexdigest()
        chapter_id = (await session.scalars(select(IssueStoryArc.issue_id))).one()
        session.add(
            LibraryFile(
                issue_id=chapter_id,
                library_root_id=library[1],
                file_path=str(comic),
                file_name=comic.name,
                file_format=FileFormat.CBZ,
                file_size=comic.stat().st_size,
                file_hash=digest,
                file_modified_at=datetime.fromtimestamp(comic.stat().st_mtime, UTC),
            )
        )

    async with factory.begin() as session:
        plan = await preview_completion(session, sid, bundle, actor_id=5)
    async with factory.begin() as session:
        await apply_completion(session, sid, bundle, actor_id=5, token=plan.token)
    async with factory() as session:
        saved = (await session.scalars(select(LibraryFile))).one()
        assert (saved.issue_id, saved.file_path, saved.file_hash) == (
            chapter_id,
            str(comic),
            digest,
        )
        assert (await session.get(Issue, chapter_id)).status == IssueStatus.OWNED
        assert (await session.scalars(select(IssueStoryArc.issue_id))).one() == chapter_id
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()} == before


async def test_failed_completion_rolls_back_new_issues_even_when_caught(library, monkeypatch):
    from pullbox.services import metadata_issue_catalog, series_completion

    factory, sid, bundle = await partial_catalog(library)

    async def fail(*args, **kwargs):
        raise RuntimeError("late failure")

    monkeypatch.setattr(metadata_issue_catalog, "save_metadata_baselines", fail)
    async with factory.begin() as session:
        plan = await series_completion.preview_completion(session, sid, bundle, actor_id=5)
        with pytest.raises(RuntimeError, match="late failure"):
            await series_completion.apply_completion(
                session, sid, bundle, actor_id=5, token=plan.token
            )
        assert (await session.get(Series, sid)).issue_catalog_state == IssueCatalogState.PARTIAL
        assert await session.scalar(select(func.count()).select_from(IssueExternalIdentity)) == 1
        assert await session.scalar(select(func.count()).select_from(Issue)) == 1


async def test_zero_missing_marks_complete_without_rewriting_the_issue(library):
    from pullbox.services.series_completion import apply_completion, preview_completion

    factory, root = library
    data = book(Source.METRON_API, "1")
    await arc(factory, root, data)
    async with factory.begin() as session:
        issue = (await session.scalars(select(Issue))).one()
        sid = issue.series_id
        issue.title = "Kept"
    async with factory.begin() as session:
        plan = await preview_completion(session, sid, data, actor_id=5)
        assert not plan.additions and plan.existing == 1
        await apply_completion(session, sid, data, actor_id=5, token=plan.token)
    async with factory() as session:
        assert (await session.get(Series, sid)).issue_catalog_state == IssueCatalogState.COMPLETE
        assert (await session.scalars(select(Issue.title))).all() == ["Kept"]


@pytest.mark.parametrize(
    "local,remote",
    [
        (Source.GCD_LOCAL, Source.GCD_API_V2),
        (Source.COMICVINE_LOCAL, Source.COMICVINE_API),
    ],
)
@pytest.mark.parametrize("case", ["unavailable", "disabled", "identity_conflict", "confirmation"])
async def test_completion_fallback_is_preview_only_and_never_bypasses_a_conflict(
    monkeypatch, local, remote, case
):
    from pullbox.schemas.metadata_sources import SourceStatus
    from pullbox.services import series_completion
    from pullbox.services.metadata_discovery import MetadataSourceRegistry
    from tests.unit.test_metadata_discovery import runtime

    registry = MetadataSourceRegistry(
        [runtime(local, revision=1), runtime(remote, revision=2, enabled=case != "disabled")],
        gcd_api_enabled=True,
    )
    calls = []

    async def fetch(registry, source, external_id, *, source_revision, for_add):
        calls.append((source, external_id, source_revision))
        if source == local:
            raise SeriesAdoptionError(
                "Catalog unavailable",
                status=(None if case == "identity_conflict" else SourceStatus.UNAVAILABLE),
            )
        return book(remote, "1")

    monkeypatch.setattr(series_completion, "fetch_source_series_bundle", fetch)
    request = series_completion.completion_catalog(
        registry, local, "124591", preview=case != "confirmation"
    )
    if case == "unavailable":
        assert (await request).series.source == remote
        assert calls == [(local, "124591", 1), (remote, "124591", 2)]
    else:
        with pytest.raises(ValueError):
            await request
        assert calls == [(local, "124591", 1)]
