"""The optional section edits issue metadata, even without a local archive."""

import pytest
from sqlalchemy import text

from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.metadata_series_refresh import refresh_series_from_sources
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import (
    RefreshAdapter,
    refresh_registry,
    seed,
)


async def stored_titles(factory, issue):
    async with factory() as session:
        return (
            await session.execute(
                text(
                    "SELECT kind, position, title FROM issue_title_entries "
                    "WHERE issue_id=:id ORDER BY kind, position"
                ),
                {"id": issue},
            )
        ).all()


async def test_title_lists_keep_separate_order_locks_and_protected_clear(identity_probe_db):
    _, factory, _ = identity_probe_db
    series, issue, data = await seed(factory)
    initial = await read(factory, issue)
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue,
            review(
                initial,
                story_titles=dict(source="custom", value="Prologue, Part I\nFinale", protect=True),
                reprints=dict(source="custom", value="Finale\nBook, Vol. 1 #2", protect=False),
            ),
        )
    assert await stored_titles(factory, issue) == [
        ("reprints", 0, "Finale"),
        ("reprints", 1, "Book, Vol. 1 #2"),
        ("story_titles", 0, "Prologue, Part I"),
        ("story_titles", 1, "Finale"),
    ]
    first = await read(factory, issue)
    assert "story_titles" in first.protected_fields and "reprints" not in first.protected_fields
    assert first.values["title"] == initial.values["title"]
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue,
            review(
                first,
                reprints=dict(source="custom", value="Book, Vol. 1 #2\nFinale", protect=True),
                story_titles=dict(source="clear", protect=True),
            ),
        )
    async with factory() as session:
        assert await refresh_series_from_sources(
            session, series, registry=refresh_registry(RefreshAdapter(data))
        )
        await session.commit()
    assert await stored_titles(factory, issue) == [
        ("reprints", 0, "Book, Vol. 1 #2"),
        ("reprints", 1, "Finale"),
    ]
    after = await read(factory, issue)
    assert not after.values["story_titles"]
    assert after.values["reprints"] == "Book, Vol. 1 #2\nFinale"
    assert {"story_titles", "reprints"} <= set(after.protected_fields)
    assert after.values["title"] == initial.values["title"]


@pytest.mark.parametrize("field", ["story_titles", "reprints"])
async def test_title_entry_drift_blocks_stale_saves(identity_probe_db, field):
    _, factory, _ = identity_probe_db
    _, issue, _ = await seed(factory)
    before = await read(factory, issue)
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue,
            review(before, **{field: dict(source="custom", value="One\nTwo", protect=False)}),
        )
    current = await read(factory, issue)
    async with factory.begin() as session:
        await session.execute(
            text("UPDATE issue_title_entries SET position=2 WHERE issue_id=:id AND position=1"),
            {"id": issue},
        )
    with pytest.raises(ValueError, match="changed"):
        async with factory.begin() as session:
            await save_issue_library(
                session,
                issue,
                review(current, **{field: dict(source="custom", value="Other", protect=False)}),
            )
    assert await stored_titles(factory, issue) == [(field, 0, "One"), (field, 2, "Two")]


async def appearances(factory, issue):
    async with factory() as session:
        return (
            await session.execute(
                text(
                    "SELECT kind,position,name,source,resource_id FROM issue_appearances "
                    "WHERE issue_id=:id ORDER BY kind,position"
                ),
                {"id": issue},
            )
        ).all()


async def test_large_omnibus_roster_survives_save_and_reopen(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, issue, _ = await seed(factory)
    before = await read(factory, issue)
    names = [f"Character {i}" for i in range(150)]
    text_value = "\n".join(names)
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue,
            review(before, characters=dict(source="custom", value=text_value, protect=True)),
        )
    assert [r.name for r in await appearances(factory, issue) if r.kind == "characters"] == names
    assert (await read(factory, issue)).values["characters"] == text_value


async def test_community_rating_protection_is_not_a_new_observation(identity_probe_db):
    _, factory, _ = identity_probe_db
    series, issue, data = await seed(factory)
    old = await read(factory, issue)
    async with factory.begin() as session:
        saved = await save_issue_library(
            session,
            issue,
            review(old, community_rating=dict(source="custom", value="4.25", protect=False)),
        )
    query = text("SELECT observed_at FROM issue_ratings WHERE issue_id=:id AND selected")
    async with factory.begin() as session:
        observed = await session.scalar(query, {"id": issue})
        assert observed is not None
        await save_issue_library(
            session, issue, review(saved, community_rating=dict(source="library", protect=True))
        )
        assert await session.scalar(query, {"id": issue}) == observed
    async with factory() as session:
        assert await refresh_series_from_sources(
            session, series, registry=refresh_registry(RefreshAdapter(data))
        )
    async with factory() as session:
        assert await session.scalar(query, {"id": issue}) == observed
    assert (await read(factory, issue)).values["community_rating"] == "4.25"


async def test_library_only_extra_fields_round_trip_without_a_file(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, issue, _ = await seed(factory)
    old = await read(factory, issue)
    plain = dict(
        scan_information="Revised scan",
        community_rating="4.25",
        reprints="A\nB",
        characters="Alex\nJo",
        teams="Guardians",
        locations="Mars",
        story_titles="A tale",
    )
    rows = dict(
        story_arcs=[dict(name="Main (position 1)", position=2)],
        universes=[dict(name="Earth", designation="616")],
        web_links=[dict(url="https://example.org/page", primary=True)],
    )
    edits = {
        k: dict(source="custom", value=v, protect=k != "teams") for k, v in (plain | rows).items()
    }
    async with factory.begin() as session:
        await save_issue_library(session, issue, review(old, **edits))
    saved = await read(factory, issue)
    assert {k: saved.values[k] for k in plain} == plain
    assert saved.structured == rows
    async with factory() as session:
        rating = await session.execute(
            text(
                "SELECT score_hundredths,scale_max,source,vote_count FROM issue_ratings "
                "WHERE issue_id=:id AND selected"
            ),
            {"id": issue},
        )
        assert rating.one() == (425, 5, "custom", None)
    assert await appearances(factory, issue) == [
        ("characters", 0, "Alex", None, None),
        ("characters", 1, "Jo", None, None),
        ("locations", 0, "Mars", None, None),
        ("teams", 0, "Guardians", None, None),
    ]
    assert set(saved.protected_fields) & edits.keys() == edits.keys() - {"teams"}
    async with factory.begin() as session:
        with pytest.raises(ValueError, match="changed"):
            await save_issue_library(session, issue, review(old, **edits))
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue,
            review(
                saved,
                characters=dict(source="clear", protect=True),
                story_arcs=dict(source="reset", protect=False),
            ),
        )
    cleared = await read(factory, issue)
    assert not cleared.values["characters"] and cleared.source_labels["characters"] == "None"
    assert "characters" in cleared.protected_fields and "story_arcs" not in cleared.protected_fields
    assert cleared.structured == rows
    assert await appearances(factory, issue) == [
        ("locations", 0, "Mars", None, None),
        ("teams", 0, "Guardians", None, None),
    ]
    async with factory.begin() as session:
        await session.execute(
            text("UPDATE issue_appearances SET name='Earth' WHERE kind='locations'")
        )
    with pytest.raises(ValueError, match="Locations changed"):
        await read(factory, issue)


async def test_signed_appearance_ids_follow_provider_selection_not_spelling(identity_probe_db):
    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.schemas.metadata_sources import ComparisonSource, SourceStatus
    from pullbox.services.issue_editor_sources import _apply_choices
    from pullbox.services.metadata_editor_origins import sign_comparison
    from pullbox.services.metadata_series_refresh import refresh_series_from_sources
    from tests.integration.metadata_identity.test_series_refresh import (
        RefreshAdapter,
        refresh_registry,
    )

    _, factory, _ = identity_probe_db
    series, issue, data = await seed(factory, count=2)
    async with factory() as session:
        other = await session.scalar(text("SELECT max(id) FROM issues"))
    for local, profile, native in zip((issue, other), data.issues, ("21", "35"), strict=True):
        profile.list_choices = {"characters": ("Alex", "Jo")}
        profile.resource_ids = {"characters": (native, "8")}
        row = ComparisonSource(source=profile.source, label="Metron", status=SourceStatus.OK)
        _apply_choices(row, profile, local)
        sign_comparison(
            row, MetadataEntityKind.ISSUE, local, profile.external_id, profile.series_external_id
        )
        old = await read(factory, local)

        def selected(ids, old=old, row=row):
            return review(
                old,
                characters=dict(
                    source="custom",
                    value=row.values["characters"],
                    protect=False,
                    selection=dict(
                        source=row.source, proof=row.proofs["characters"], resource_ids=ids
                    ),
                ),
            )

        with pytest.raises(ValueError, match="selected source"):
            async with factory.begin() as session:
                await save_issue_library(session, local, selected(("8", native)))
        async with factory.begin() as session:
            saved = await save_issue_library(
                session, local, selected(row.resource_ids["characters"])
            )
            locked = await save_issue_library(
                session, local, review(saved, characters=dict(source="library", protect=True))
            )
        assert locked.source_labels["characters"] == "Metron"
        assert await appearances(factory, local) == [
            ("characters", 0, "Alex", "metron_api", native),
            ("characters", 1, "Jo", "metron_api", "8"),
        ]
    async with factory() as session:
        refreshed = await refresh_series_from_sources(
            session, series, registry=refresh_registry(RefreshAdapter(data, session=session))
        )
        assert refreshed is not None
    latest = await read(factory, other)
    assert "characters" in latest.protected_fields
    assert latest.source_labels["characters"] == "Metron"
    assert (await appearances(factory, other))[0][-1] == "35"
    async with factory.begin() as session:
        latest = await save_issue_library(
            session, other, review(latest, characters=dict(source="reset", protect=False))
        )
    assert "characters" not in latest.protected_fields
    assert (await appearances(factory, other))[0][-1] == "35"
    async with factory.begin() as session:
        await save_issue_library(
            session,
            other,
            review(latest, characters=dict(source="custom", value="Sam", protect=False)),
        )
    assert await appearances(factory, other) == [("characters", 0, "Sam", None, None)]
    assert (await appearances(factory, issue))[0][-1] == "21"


async def test_embedded_rows_bind_proof_to_designation_and_retain_origin(
    identity_probe_db, tmp_path
):
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            mi_extra="<Universes><Universe><Name>Earth</Name><Designation>616</Designation></Universe></Universes>",
        )
        before = path.read_bytes()
        old = await read(factory, issue)
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue, editor=review(old))).preview
        field = next(row for row in preview.editor_fields if row.key == "issue.universes")
        option = next(o for o in field.options if o.source == "MetronInfo.xml")
        assert option.rows == [dict(name="Earth", designation="616")] and option.proof

        def picked(value):
            return review(
                old,
                universes=dict(
                    source="custom",
                    protect=False,
                    value=value,
                    selection=dict(source=option.source, proof=option.proof),
                ),
            )

        with pytest.raises(ValueError, match=r"source|choice|value"):
            async with factory.begin() as session:
                await save_issue_library(
                    session, issue, picked([dict(name="Earth", designation="999")])
                )
        async with factory.begin() as session:
            await save_issue_library(session, issue, picked(option.rows))
        saved = await read(factory, issue)
        assert saved.structured["universes"] == option.rows
        assert saved.source_labels["universes"] == "MetronInfo.xml"
        assert path.read_bytes() == before


async def test_signed_file_choices_retain_source_and_independent_locks(identity_probe_db, tmp_path):
    from uuid import uuid4
    from zipfile import ZipFile

    from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
    from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
    from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
    from tests.integration.metadata_identity.test_issue_metadata_editor import (
        no_control,
        no_progress,
    )
    from tests.integration.metadata_identity.test_issue_tag_editor import source

    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<AgeRating>Teen</AgeRating><Characters>Alex, Jo</Characters>",
            mi_extra="<AgeRating>Everyone</AgeRating><Characters><Character>Bea</Character></Characters>",
        )
        old = await read(factory, issue)
        before = path.read_bytes()
        async with factory() as session:
            preview = (
                await prepare_file_metadata(
                    session, issue, editor=ManagedIssueReview(library_revision=old.revision)
                )
            ).preview

        def copy(key, protect):
            row = next(f for f in preview.editor_fields if f.key == "issue." + key)
            value = next(o for o in row.options if o.source == "ComicInfo.xml")
            return dict(
                source="custom",
                value=value.value,
                selection=dict(source=value.source, proof=value.proof),
                protect=protect,
            )

        draft = ManagedIssueReview.model_validate(
            dict(
                library_revision=old.revision,
                file_revision=preview.editor_file_revision,
                edits=dict(
                    age_rating=copy("age_rating", True), characters=copy("characters", False)
                ),
            )
        )
        async with factory() as session:
            plan2 = (await prepare_file_metadata(session, issue, editor=draft)).preview
        assert plan2.ready and not plan2.editor_direct_save and before == path.read_bytes()
        await write_file_metadata(
            factory,
            issue,
            plan2.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=draft,
        )
        after = await read(factory, issue)
        assert (
            after.values["characters"] == "Alex\nJo"
            and after.source_labels["characters"] == "ComicInfo.xml"
        )
        assert "characters" not in after.protected_fields
        assert await appearances(factory, issue) == [
            ("characters", 0, "Alex", None, None),
            ("characters", 1, "Jo", None, None),
        ]
        async with factory() as session:
            result = (await prepare_file_metadata(session, issue, editor=review(after))).preview
        assert next(f for f in result.editor_fields if f.key == "issue.age_rating").overridden
        with ZipFile(path) as archive:
            assert b"<AgeRating>Teen</AgeRating>" in archive.read("MetronInfo.xml")
            assert b"Bea" not in archive.read("MetronInfo.xml")
            assert archive.read("page.jpg") == b"page bytes"
