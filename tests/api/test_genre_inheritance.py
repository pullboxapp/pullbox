"""Inherited genre labels are projections, not issue edits."""

from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state, library_read
from pullbox.services.issue_metadata_editor import issue_library_revision
from pullbox.services.metadata_sync import inspect_issue_sync
from pullbox.services.series_metadata_editor import prepare_series_editor, save_series_editor
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_automatic_metadata_sync import seed_languages
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytest_plugins = ["conftest_security"]


async def series_genres(factory, sid, value):
    choice = {"action": "set", "value": value} if value else {"action": "clear"}
    review = SeriesMetadataEditorReview.model_validate(
        {"mode": "library_only", "edits": {"genres": {**choice, "protect_from_refresh": True}}}
    )
    async with factory() as session:
        key = (await prepare_series_editor(session, sid, review)).preview.review_key
        await save_series_editor(session, sid, review, key)
        await session.commit()


def check_pair(path, names):
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        ci = fromstring(archive.read("ComicInfo.xml"))
        mi = fromstring(archive.read("MetronInfo.xml"))
        assert ci.findtext("Genre") == (", ".join(names) or None)
        assert [n.text for n in mi.findall("Genres/Genre")] == names


async def edit_issue(factory, iid, edits):
    async with factory() as session:
        opened = await inspect_issue_sync(session, iid)
        draft = ManagedIssueReview.model_validate(
            dict(
                library_revision=issue_library_revision(opened.target.binding.metadata),
                file_revision=opened.preview.editor_file_revision,
                edits=edits,
            )
        )
        result = await prepare_file_metadata(session, iid, editor=draft)
        assert result.preview.ready and not result.preview.conflicts
    await write_file_metadata(
        factory,
        iid,
        result.preview.review_key,
        uuid4(),
        limit=1000000,
        editor=draft,
        check_control=no_control,
        progress=no_progress,
    )


@pytest.mark.parametrize("single", [False, True])
async def test_inherited_genres_follow_series_without_becoming_issue_edits(
    sec_db, tmp_path, refresh, single
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        await seed_languages(sec_db, path, staged, plan, None, None, single=single)
        await series_genres(sec_db, sid, "Sci-Fi\nMystery")
        result = await refresh(sid)
        assert result["counts"] == {"written": 1}, result["targets"]
        check_pair(path, ["Science Fiction", "Mystery"])
        assert (await refresh(sid))["counts"] == {"current": 1}
        await edit_issue(sec_db, iid, {"title": {"source": "custom", "value": "New title"}})
        async with sec_db() as session:
            state = await issue_editor_state(session, iid)
            assert not state.issues[0].values.genres
            assert library_read(state).inherited_values["genres"] == "Science Fiction\nMystery"
        await series_genres(sec_db, sid, "Horror")
        result = await refresh(sid)
        assert result["counts"] == {"written": 1}, result["targets"]
        check_pair(path, ["Horror"])
        await series_genres(sec_db, sid, None)
        assert (await refresh(sid))["counts"] == {"written": 1}
        check_pair(path, [])


@pytest.mark.parametrize("label", ["Crime", ""])
async def test_issue_genres_and_protected_blanks_stop_inheritance(sec_db, tmp_path, refresh, label):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        await seed_languages(sec_db, path, staged, plan, None, None)
        choice = {"source": "custom", "value": label} if label else {"source": "clear"}
        await edit_issue(sec_db, iid, {"genres": {**choice, "protect": True}})
        await series_genres(sec_db, sid, "Horror")
        assert (await refresh(sid))["counts"] == {"current": 1}
        check_pair(path, [label] if label else [])


@pytest.mark.parametrize("previously_written", [False, True])
async def test_matching_text_does_not_prove_file_ownership(
    sec_db, tmp_path, refresh, previously_written
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        await seed_languages(sec_db, path, staged, plan, None, None)
        await series_genres(sec_db, sid, "Crime")
        if previously_written:
            assert (await refresh(sid))["counts"] == {"written": 1}
        await source(
            sec_db,
            plan,
            path,
            "",
            "",
            ci_extra="<Genre>Crime</Genre>",
            mi_extra='<Genres><Genre id="5">Crime</Genre></Genres>',
        )
        await series_genres(sec_db, sid, "Horror")
        async with sec_db() as session:
            result = await prepare_file_metadata(
                session, iid, propagation_fields=frozenset({"genres"})
            )
            assert not result.genre_projection
            assert not any("Genre" in c.field for c in result.preview.changes)
        check_pair(path, ["Crime"])


async def test_saved_genre_edit_queues_only_genre_sync(sec_db, tmp_path, queue):
    from pullbox.services.metadata_sync import before_sync, queue_series_sync

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        await seed_languages(sec_db, path, staged, plan, None, None)
        async with sec_db() as session:
            before = await before_sync(session, sid)
        await series_genres(sec_db, sid, "Mystery")
        async with sec_db() as session:
            assert await queue_series_sync(
                session, queue, "test", before, await before_sync(session, sid)
            )
            await session.commit()
        await queue.dispatch_next()
        check_pair(path, ["Mystery"])
