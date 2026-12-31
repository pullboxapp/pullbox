"""Issue choices and story evidence share identities, not rosters."""

import pytest
from sqlalchemy import select

from pullbox.core.featured_names import list_choices
from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.schemas.metadata_issue_universes import universe_choices
from pullbox.schemas.metadata_sources import ComparisonSource, SourceStatus
from pullbox.services.issue_editor_sources import _apply_choices
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.metadata_editor_origins import sign_comparison
from tests.integration.metadata_identity.test_content_appearances import appearances as gcd_data
from tests.integration.metadata_identity.test_issue_additional_library import (
    appearances,
    read,
    review,
    seed,
)
from tests.integration.metadata_identity.test_issue_contents import refresh
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


def picked(profile, iid, field):
    row = ComparisonSource(source=profile.source, label="Metron", status=SourceStatus.OK)
    _apply_choices(row, profile, iid)
    sign_comparison(
        row, MetadataEntityKind.ISSUE, iid, profile.external_id, profile.series_external_id
    )
    return dict(
        source="custom",
        value=row.structured.get(field, row.values[field]),
        protect=False,
        selection=dict(
            source=row.source, proof=row.proofs[field], resource_ids=row.resource_ids[field]
        ),
    )


@pytest.mark.parametrize("field", ["teams", "locations"])
async def test_exact_survivors_keep_ids_without_relinking_removed_names(identity_probe_db, field):
    _, factory, _ = identity_probe_db
    _, iid, data = await seed(factory, count=1)
    profile = data.issues[0]
    profile.list_choices = {field: ("North", "East", "South")}
    profile.resource_ids = {field: ("41", "72", "30")}
    start = await read(factory, iid)
    async with factory.begin() as db:
        saved = await save_issue_library(
            db, iid, review(start, **{field: picked(profile, iid, field)})
        )
        for names in ("South\nWest\nNorth", "West\nEast\nSouth"):
            saved = await save_issue_library(
                db, iid, review(saved, **{field: dict(source="custom", value=names, protect=True)})
            )
        assert saved.source_labels[field] == "Custom"
    assert await appearances(factory, iid) == [
        (field, 0, "West", None, None),
        (field, 1, "East", None, None),
        (field, 2, "South", "metron_api", "30"),
    ]


def test_list_choices_allow_punctuation_without_splitting():
    rows = [{"id": 14, "name": "Capes, Inc"}]
    places = [{"id": 14, "name": "Denver, Colorado"}]
    names, ids = list_choices([], rows, places)
    assert names == {"teams": ("Capes, Inc",), "locations": ("Denver, Colorado",)}
    assert ids == {"teams": ("14",), "locations": ("14",)}


async def test_typed_ids_shared_but_local_names_are_not_identities(identity_probe_db):
    from pullbox.models import Issue, IssueAppearance, IssueUniverse, LibrarySubject
    from pullbox.models import SubjectMembership as Link

    _, factory, _ = identity_probe_db
    _, first, data = await seed(factory, count=2)
    async with factory() as db:
        issues = list(await db.scalars(select(Issue.id).order_by(Issue.id)))
    assert first == issues[0]
    for iid, profile in zip(issues, data.issues, strict=True):
        profile.list_choices = {"teams": ("Capes, Inc",), "locations": ("Capes, Inc",)}
        profile.resource_ids = {k: ("70",) for k in ("teams", "locations", "universes")}
        profile.universe_choices = universe_choices([{"name": "Earth", "designation": "1"}])
        start = await read(factory, iid)
        async with factory.begin() as db:
            edits = {k: picked(profile, iid, k) for k in profile.resource_ids}
            saved = await save_issue_library(db, iid, review(start, **edits))
            updated = await save_issue_library(
                db,
                iid,
                review(
                    saved,
                    teams=dict(source="custom", value="Local\nCapes, Inc", protect=True),
                    universes=dict(
                        source="custom",
                        value=[dict(name="Earth", designation=z) for z in ("2", "1")],
                        protect=True,
                    ),
                ),
            )
            assert updated.values["teams"] == "Local\nCapes, Inc"
    async with factory() as db:
        rows = (
            await db.execute(
                select(IssueAppearance.name, Link.subject_id).join(
                    Link, Link.appearance_id == IssueAppearance.id
                )
            )
        ).all()
        assert len(rows) == 6
        assert len({sid for n, sid in rows if n == "Local"}) == 2
        assert len({sid for n, sid in rows if n == "Capes, Inc"}) == 2
        worlds = (
            await db.execute(
                select(IssueUniverse.designation, Link.subject_id).join(
                    Link, Link.universe_id == IssueUniverse.id
                )
            )
        ).all()
        assert len(worlds) == 4
        assert len({sid for z, sid in worlds if z == "1"}) == 1
        assert len({sid for z, sid in worlds if z == "2"}) == 2
        assert set(
            await db.scalars(select(LibrarySubject.kind).where(LibrarySubject.external_id == "70"))
        ) == {"teams", "locations", "universes"}
        subjects = set(await db.scalars(select(LibrarySubject.id)))
        world = next(sid for z, sid in worlds if z == "1")

    view = await read(factory, first)
    async with factory.begin() as db:
        await save_issue_library(
            db, first, review(view, universes=dict(source="clear", protect=True))
        )
    async with factory() as db:
        assert set(await db.scalars(select(LibrarySubject.id))) == subjects
        remaining = await db.scalars(
            select(IssueUniverse.issue_id)
            .join(Link, Link.universe_id == IssueUniverse.id)
            .where(Link.subject_id == world)
        )
        assert remaining.all() == [issues[1]]
        assert len((await db.scalars(select(Link.id))).all()) == 8


async def test_story_evidence_and_group_aliases(identity_probe_db, tmp_path):
    from pullbox.models import ContentAppearance, LibrarySubject
    from pullbox.models import SubjectMembership as Link

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    path = gcd_data(tmp_path / "gcd.db")
    for _ in range(2):
        await refresh(factory, iid, path)
    async with factory() as db:
        rows = (
            await db.execute(
                select(
                    ContentAppearance.kind,
                    ContentAppearance.name_external_id,
                    LibrarySubject.external_id,
                    LibrarySubject.universe_id,
                    LibrarySubject.designation,
                )
                .join(Link, Link.content_appearance_id == ContentAppearance.id)
                .join(LibrarySubject, LibrarySubject.id == Link.subject_id)
            )
        ).all()
        assert sorted(rows) == [
            ("teams", "8", "80", "70", None),
            ("universes", None, "70", "", "Earth-2"),
        ]
