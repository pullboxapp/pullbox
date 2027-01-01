"""Only the selected issue list can supply Metron story titles."""

from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state, save_issue_library
from pullbox.services.issue_metadata_editor import issue_library_revision
from pullbox.services.metadata_sync import (
    inspect_issue_sync,
    pair_review_reason,
    queue_issue_refresh,
)
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_automatic_metadata_sync import refresh_issue as refresh_issue
from tests.api.test_automatic_metadata_sync import seed_languages
from tests.api.test_character_sync import add_provider, save_roster
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytest_plugins = ["conftest_security"]
TITLES = ("First, Part II", "Untitled", "Finale")


def assert_stories(path, expected):
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        ci = fromstring(archive.read("ComicInfo.xml"))
        assert ci.find("Stories") is None and not ci.findtext("Title")
        mi = fromstring(archive.read("MetronInfo.xml"))
        assert [(n.text, n.get("id")) for n in mi.findall("Stories/Story")] == [
            (title, None) for title in expected
        ]


@pytest.mark.parametrize("missing_document", [True, False])
@pytest.mark.parametrize("locked", [True, False])
async def test_series_refresh_fills_only_missing_story_list(
    sec_db, tmp_path, refresh, missing_document, locked
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        if not missing_document:
            await source(sec_db, plan, path, "", "", series_extra="<StartYear>1992</StartYear>")
        iid, origin = await save_roster(
            sec_db, plan, "locg", "story_titles", names=TITLES, protected=locked
        )
        if not missing_document:
            async with sec_db() as db:
                manual = await prepare_file_metadata(
                    db, iid, propagation_fields=frozenset({"title"})
                )
                assert not any("Stories" in c.field for c in manual.preview.changes)
        result = await refresh(sid)
        assert result["counts"] == {"written": 1}, result["targets"]
        assert_stories(path, TITLES)
        async with sec_db() as db:
            member = (await issue_editor_state(db, iid)).issues[0]
            assert member.values.title is None and origin in member.baseline.origins
        before = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("mode", ["series", "issue", "changed_issue"])
async def test_verified_story_list_advances_only_from_last_published_copy(
    sec_db, tmp_path, refresh, refresh_issue, queue, mode
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        await add_provider(sec_db, plan, "locg")
        iid, _ = await save_roster(sec_db, plan, "locg", "story_titles", names=TITLES)
        if mode == "series":
            assert (await refresh(sid))["counts"] == {"written": 1}
        else:
            assert await refresh_issue(iid) == "queued"
            await queue.dispatch_next()
        assert_stories(path, TITLES)
        async with sec_db() as db:
            before = await inspect_issue_sync(db, iid)
        updated = ("Finale", "Opening")
        await save_roster(sec_db, plan, "locg", "story_titles", names=updated)
        if mode == "series":
            assert (await refresh(sid))["counts"] == {"written": 1}
        else:
            if mode == "changed_issue":
                async with sec_db() as db:
                    assert await queue_issue_refresh(db, queue, "test", iid, before) == "queued"
            else:
                assert await refresh_issue(iid) == "queued"
            await queue.dispatch_next()
        assert_stories(path, updated)
        assert await refresh_issue(iid) == "current"


@pytest.mark.parametrize("case", ["fill", "locked", "changed_id", "changed_list", "unrelated"])
async def test_verified_id_and_missing_story_titles_share_one_checked_write(
    sec_db, tmp_path, refresh_issue, queue, case
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await seed_languages(sec_db, path, staged, plan, None, None)
        await add_provider(sec_db, plan, "gcd_local")
        titles = TITLES if case != "locked" else ("A" * 550, "Finale")
        iid, origin = await save_roster(
            sec_db, plan, "locg", "story_titles", names=titles, protected=case == "locked"
        )
        before = path.read_bytes()
        with ZipFile(path) as archive:
            primary = fromstring(archive.read("MetronInfo.xml")).find("IDS/ID")
            assert primary.get("primary") == "true"
        if case == "unrelated":
            async with sec_db.begin() as db:
                (await db.get(Issue, iid)).title = "Another change"
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return

        assert await refresh_issue(iid) == "queued"
        assert path.read_bytes() == before
        if case == "changed_id":
            async with sec_db.begin() as db:
                link = await db.scalar(
                    select(IssueExternalIdentity).where(
                        IssueExternalIdentity.issue_id == iid,
                        IssueExternalIdentity.identity_namespace == "gcd",
                    )
                )
                link.external_id = "789"
        elif case == "changed_list":
            await save_roster(sec_db, plan, "locg", "story_titles", names=("Replacement",))
        await queue.dispatch_next()
        if case in {"changed_id", "changed_list"}:
            assert path.read_bytes() == before
            return

        assert_stories(path, titles)
        with ZipFile(path) as archive:
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert [(n.text, n.attrib) for n in mi.findall("IDS/ID")] == [
                (primary.text, primary.attrib),
                ("456", {"source": "Grand Comics Database"}),
            ]
            assert mi.findtext("URLs/URL") == "https://www.comics.org/issue/456/"
        async with sec_db() as db:
            assert origin in (await issue_editor_state(db, iid)).issues[0].baseline.origins
        assert await refresh_issue(iid) == "current"


async def test_verified_id_does_not_authorize_extending_an_existing_story_list(
    sec_db, tmp_path, refresh_issue, queue
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        await add_provider(sec_db, plan, "locg")
        iid, _ = await save_roster(sec_db, plan, "locg", "story_titles", names=TITLES[:1])
        assert await refresh_issue(iid) == "queued"
        await queue.dispatch_next()
        assert_stories(path, TITLES[:1])
        before = path.read_bytes()

        await add_provider(sec_db, plan, "gcd_local")
        await save_roster(sec_db, plan, "locg", "story_titles", names=TITLES)
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
            assert "story_titles" in pair.managed_replacements
            assert pair.verified_id_fields
            assert "Story titles" in pair_review_reason(pair)
        assert await refresh_issue(iid) == "review"
        assert path.read_bytes() == before


@pytest.mark.parametrize("case", ["different", "id", "annotation", "clear", "changed"])
async def test_unverified_or_annotated_story_list_requires_review(
    sec_db, tmp_path, refresh, refresh_issue, case
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        original = {
            "id": '<Story id="123">Different</Story>',
            "annotation": "<Story>Different<!-- preserve --></Story>",
        }.get(case, "<Story>Different</Story>")
        await add_provider(sec_db, plan, "locg")
        if case == "changed":
            await save_roster(sec_db, plan, "locg", "story_titles", names=("Different",))
            assert (await refresh(sid))["counts"] == {"written": 1}
        await source(sec_db, plan, path, "", "", mi_extra=f"<Stories>{original}</Stories>")
        iid, _ = await save_roster(sec_db, plan, "locg", "story_titles", names=TITLES)
        if case == "clear":
            current = await read(sec_db, iid)
            async with sec_db.begin() as db:
                await save_issue_library(
                    db, iid, review(current, story_titles={"source": "clear", "protect": True})
                )
        before = path.read_bytes()
        async with sec_db() as db:
            view = await inspect_issue_sync(db, iid)
            assert not view.preview.ready
            conflicts = [c for c in view.preview.conflicts if c.key == "xml.Stories"]
            assert len(conflicts) == 1 and conflicts[0].label == "Story titles"
            if case == "annotation":
                assert not conflicts[0].options
            else:
                assert {o.source for o in conflicts[0].options} == {"library", "MetronInfo.xml"}
                selection = ManagedIssueReview.model_validate(
                    {
                        "library_revision": issue_library_revision(
                            await issue_editor_state(db, iid)
                        ),
                        "file_revision": view.preview.editor_file_revision,
                        "edits": {
                            "story_titles": {
                                "source": "clear" if case == "clear" else "library",
                                "protect": case == "clear",
                            }
                        },
                    }
                )
                assert (await prepare_file_metadata(db, iid, editor=selection)).preview.ready
        assert await refresh_issue(iid) == "review"
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert path.read_bytes() == before
