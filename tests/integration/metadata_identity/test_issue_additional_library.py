"""The optional section edits issue metadata, even without a local archive."""

import pytest

from pullbox.services.issue_library_editor import save_issue_library
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed


async def test_library_only_extra_fields_round_trip_without_a_file(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, issue, _ = await seed(factory)
    old = await read(factory, issue)
    text = dict(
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
        k: dict(source="custom", value=v, protect=k != "teams") for k, v in (text | rows).items()
    }
    async with factory.begin() as session:
        await save_issue_library(session, issue, review(old, **edits))
    saved = await read(factory, issue)
    assert {k: saved.values[k] for k in text} == text
    assert saved.structured == rows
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
        async with factory() as session:
            result = (await prepare_file_metadata(session, issue, editor=review(after))).preview
        assert next(f for f in result.editor_fields if f.key == "issue.age_rating").overridden
        with ZipFile(path) as archive:
            assert b"<AgeRating>Teen</AgeRating>" in archive.read("MetronInfo.xml")
            assert b"Bea" not in archive.read("MetronInfo.xml")
            assert archive.read("page.jpg") == b"page bytes"
