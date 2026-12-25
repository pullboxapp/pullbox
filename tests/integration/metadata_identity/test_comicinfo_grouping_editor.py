"""ComicInfo grouping describes this issue, not ownership, character IDs or tracked series."""

from uuid import uuid4

import pytest
from sqlalchemy import select, text

from pullbox.models import Issue, IssueExternalIdentity, LibraryFile, Series, SeriesExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.issue_metadata_editor import IssueMetadataEditError
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_comicinfo_text_editor import documents
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import (
    edit,
    no_control,
    no_progress,
)
from tests.integration.metadata_identity.test_issue_tag_editor import preview, source
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


async def test_hidden_issue_fields_preserve_independent_values_on_issue_save(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "Signed",
            '<Tag id="72">Original</Tag>',
            ci_extra="<SeriesGroup>File group</SeriesGroup><Manga>YesAndRightToLeft</Manga>"
            "<MainCharacterOrTeam>Storm</MainCharacterOrTeam>",
            mi_extra="<MangaVolume>007-B</MangaVolume>",
        )
        hidden = {
            "series_groups": "Library group",
            "manga": "No",
            "manga_volume": "003",
            "main_character_or_team": "Logan",
            "tags": "Library",
            "description_kind": "synopsis",
        }
        initial = await read(factory, issue)
        async with factory.begin() as session:
            saved = await save_issue_library(
                session,
                issue,
                review(
                    initial,
                    **{
                        key: dict(source="custom", value=value, protect=True)
                        for key, value in hidden.items()
                    },
                ),
            )
        draft = ManagedIssueReview.model_validate(
            {
                "library_revision": saved.revision,
                "edits": {"title": {"source": "custom", "value": "Book", "protect": False}},
            }
        )
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=draft)).preview
        assert report.ready, report.conflicts
        assert not any("SeriesGroup" in change.field for change in report.changes)
        await write_file_metadata(
            factory,
            issue,
            report.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=draft,
        )
        ci, mi = documents(path)
        assert ci.findtext("SeriesGroup") == "File group"
        assert ci.findtext("Title") == "Book"
        assert ci.findtext("Manga") == "YesAndRightToLeft"
        assert ci.findtext("MainCharacterOrTeam") == "Storm"
        assert ci.findtext("Tags") == "Signed"
        assert mi.findtext("MangaVolume") == "007-B"
        assert [(n.text, n.get("id")) for n in mi.findall("Tags/Tag")] == [("Original", "72")]
        after = await read(factory, issue)
        assert hidden.items() <= after.values.items()
        assert hidden.keys() <= set(after.protected_fields)


async def test_library_series_groups_copy_reorder_and_clear(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<SeriesGroup>DC Event Trades, Elseworlds</SeriesGroup>",
            mi_extra="<CollectionTitle>Collection</CollectionTitle>",
        )
        before = path.read_bytes(), path.stat().st_mtime_ns
        initial = await read(factory, issue)
        assert initial.values["series_groups"] == ""
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=review(initial))).preview
        field = next(f for f in report.editor_fields if f.key == "issue.series_groups")
        choice = next(o for o in field.options if o.source == "ComicInfo.xml")
        assert choice.proof and choice.value == "DC Event Trades\nElseworlds"
        draft = review(
            initial,
            series_groups=dict(
                source="custom",
                value=choice.value,
                protect=True,
                selection=dict(source=choice.source, proof=choice.proof),
            ),
        )
        query = text(
            "SELECT position, name FROM issue_series_groups WHERE issue_id=:id ORDER BY position"
        )
        async with factory.begin() as session:
            await save_issue_library(session, issue, draft)
        saved = await read(factory, issue)
        assert saved.source_labels["series_groups"] == "ComicInfo.xml"
        assert saved.values["series_groups"] == choice.value
        assert "series_groups" in saved.protected_fields
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
        async with factory() as session:
            assert (await session.execute(query, {"id": issue})).all() == [
                (0, "DC Event Trades"),
                (1, "Elseworlds"),
            ]
        change = review(
            saved,
            series_groups=dict(source="custom", value="Elseworlds\nDC Event Trades", protect=False),
        )
        async with factory() as session:
            report = (await prepare_file_metadata(session, issue, editor=change)).preview
        assert report.ready
        await write_file_metadata(
            factory,
            issue,
            report.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=change,
        )
        ci, mi = documents(path)
        assert ci.findtext("SeriesGroup") == "Elseworlds, DC Event Trades"
        assert mi.findtext("CollectionTitle") == "Collection" and mi.find("SeriesGroup") is None
        updated = await read(factory, issue)
        assert updated.source_labels["series_groups"] == "Custom"
        assert "series_groups" not in updated.protected_fields
        async with factory.begin() as session:
            assert (await session.execute(query, {"id": issue})).all() == [
                (0, "Elseworlds"),
                (1, "DC Event Trades"),
            ]
            await save_issue_library(
                session, issue, review(updated, series_groups=dict(source="clear", protect=True))
            )
        cleared = await read(factory, issue)
        assert cleared.values["series_groups"] == "" and "series_groups" in cleared.protected_fields
        async with factory() as session:
            assert not (await session.execute(query, {"id": issue})).first()
        assert documents(path)[0].findtext("SeriesGroup") == "Elseworlds, DC Event Trades"


async def test_series_groups_survive_refresh_independently_of_brands(identity_probe_db):
    from pullbox.providers.metadata import metron_normalization
    from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
    from tests.integration.metadata_identity.test_issue_refresh import IssueAdapter, reader
    from tests.integration.metadata_identity.test_series_refresh import seed

    _, factory, _ = identity_probe_db
    _, issue, bundle = await seed(factory)
    ref = bundle.issues[0]
    profile = metron_normalization.issue_detail(
        {
            "id": ref.external_id,
            "series": {"id": ref.series_external_id},
            "number": ref.issue_number_text,
        }
    )
    draft = review(
        await read(factory, issue),
        series_groups=dict(
            source="custom", value="Ultimate Universe Trades\nEvent books", protect=True
        ),
        cover_brands=dict(source="custom", value="Marvel", protect=True),
        genres=dict(source="custom", value="Drama\nCrime", protect=True),
        tags=dict(source="custom", value="Signed", protect=False),
    )
    async with factory.begin() as session:
        await save_issue_library(session, issue, draft)
    async with factory() as session:
        await refresh_issue_from_sources(
            session, issue, gcd_api_enabled=False, registry=reader(IssueAdapter(profile))
        )
        await session.commit()
    saved = await read(factory, issue)
    assert saved.values["series_groups"] == "Ultimate Universe Trades\nEvent books"
    assert saved.values["cover_brands"] == "Marvel"
    assert "series_groups" in saved.protected_fields
    async with factory.begin() as session:
        await save_issue_library(
            session, issue, review(saved, series_groups=dict(source="clear", protect=False))
        )
    after = await read(factory, issue)
    assert after.values["series_groups"] == "" and after.values["cover_brands"] == "Marvel"
    assert after.values["genres"] == "Drama\nCrime" and "genres" in after.protected_fields
    assert after.values["tags"] == "Signed" and "tags" not in after.protected_fields


async def test_grouping_is_issue_only_and_keeps_series_and_resource_ids(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<MainCharacterOrTeam>Robin, the Boy Wonder</MainCharacterOrTeam>"
            "<SeriesGroup>Gotham, Elseworlds</SeriesGroup>"
            "<Characters>Alfred</Characters><Teams>Outsiders</Teams>",
            mi_extra='<Characters><Character id="8">Alfred</Character></Characters>'
            '<Teams><Team id="9">Outsiders</Team></Teams>'
            "<CollectionTitle>Collected edition</CollectionTitle>",
        )

        async def bindings():
            async with factory() as session:
                return [
                    list((await session.execute(query)).all())
                    for query in (
                        select(Issue.id, Issue.series_id, Issue.issue_number_text),
                        select(Series.id, Series.title),
                        select(
                            SeriesExternalIdentity.series_id, SeriesExternalIdentity.external_id
                        ),
                        select(IssueExternalIdentity.issue_id, IssueExternalIdentity.external_id),
                        select(LibraryFile.id, LibraryFile.file_path, LibraryFile.issue_id),
                    )
                ]

        before = path.read_bytes(), await bindings()
        report = await preview(factory, issue)
        rows = {r.key: r for r in report.editor_fields}
        assert {"issue.main_character_or_team", "issue.series_groups"} <= rows.keys()
        for field, value, widget in (
            ("issue.main_character_or_team", "Robin, the Boy Wonder", "text"),
            ("issue.series_groups", "Gotham\nElseworlds", "textarea"),
        ):
            row = rows[field]
            assert row.editable and row.differs and row.input_type == widget
            assert {o.source: o.value for o in row.options} == {
                "library": "",
                "ComicInfo.xml": value,
            }
        changes = {
            "main_character_or_team": {"source": "ComicInfo.xml"},
            "series_groups": {"source": "custom", "value": "Elseworlds\nGotham & Beyond"},
        }
        assert (await preview(factory, issue, changes)).ready
        assert (path.read_bytes(), await bindings()) == before
        await edit(factory, issue, changes)
        ci, mi = documents(path)
        assert ci.findtext("MainCharacterOrTeam") == "Robin, the Boy Wonder"
        assert ci.findtext("SeriesGroup") == "Elseworlds, Gotham & Beyond"
        assert (ci.findtext("Characters"), ci.findtext("Teams")) == ("Alfred", "Outsiders")
        assert mi.findtext("CollectionTitle") == "Collected edition"
        for tag, name, ident in (
            ("Characters/Character", "Alfred", "8"),
            ("Teams/Team", "Outsiders", "9"),
        ):
            assert mi.findtext(tag) == name and mi.find(tag).get("id") == ident
        assert mi.find("SeriesGroup") is mi.find("MainCharacterOrTeam") is None
        assert await bindings() == before[1]
        saved = await preview(factory, issue)
        assert saved.ready and all(
            r.overridden and not r.differs
            for r in saved.editor_fields
            if r.key in {"issue.main_character_or_team", "issue.series_groups"}
        )
        await edit(factory, issue, {"main_character_or_team": {"source": "clear"}})
        assert documents(path)[0].find("MainCharacterOrTeam") is None
        assert documents(path)[0].findtext("SeriesGroup") == "Elseworlds, Gotham & Beyond"
        sig = path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino
        assert (
            await edit(factory, issue, {"series_groups": {"source": "reset"}})
            == "override_released"
        )
        assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino) == sig


async def test_bad_group_labels_are_preserved_without_approving_them(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await source(factory, plan, path, "", "", ci_extra="<SeriesGroup>A,,a</SeriesGroup>")
        original = path.read_bytes()
        report = await preview(factory, issue)
        rows = {r.key: r for r in report.editor_fields}
        assert report.ready and "issue.series_groups" in rows
        assert any(
            o.source == "ComicInfo.xml" and not o.selectable
            for o in rows["issue.series_groups"].options
        )
        for field, action in (
            ("series_groups", {"source": "ComicInfo.xml"}),
            ("main_character_or_team", {"source": "MetronInfo.xml"}),
            ("main_character_or_team", {"source": "custom", "value": "One\nTwo"}),
            ("series_groups", {"source": "custom", "value": "A\na"}),
            ("series_groups", {"source": "custom", "value": "A,B"}),
            ("series_groups", {"source": "custom", "value": "Group\n[CVDB123]"}),
        ):
            with pytest.raises(IssueMetadataEditError):
                await preview(factory, issue, {field: action})
        assert path.read_bytes() == original
        await edit(
            factory,
            issue,
            {"main_character_or_team": {"source": "custom", "value": "The Outsiders"}},
        )
        assert documents(path)[0].findtext("SeriesGroup") == "A,,a"
        await edit(factory, issue, {"series_groups": {"source": "custom", "value": "Gotham"}})
        await source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<MainCharacterOrTeam>The Outsiders</MainCharacterOrTeam>"
            "<SeriesGroup>Elsewhere</SeriesGroup>",
        )
        pending = await preview(factory, issue)
        assert not pending.ready and any(c.key == "xml.SeriesGroup" for c in pending.conflicts)
        await edit(factory, issue, {"series_groups": {"source": "ComicInfo.xml"}})
        assert (await preview(factory, issue)).ready
