"""A deletion approval can set issue intent, never series or arc monitoring."""

import pytest
from sqlalchemy import select

from pullbox.api.v1.issues import delete_file_for_issue
from pullbox.api.v1.library import delete_library_browser_entry, preview_library_deletion
from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.schemas.library import LibraryBrowserDeleteRequest
from pullbox.services.deletion_preview import DeleteScope
from pullbox.services.search_targets import wanted_issue_eligibility_filter
from tests.integration.metadata_identity.test_library_disposal import ACTOR
from tests.integration.metadata_identity.test_library_disposal import library as library


@pytest.mark.parametrize("via", ["issue", "browser", "folder"])
@pytest.mark.parametrize("choice", ["skipped", "wanted"])
@pytest.mark.parametrize("monitor", ["series", "arc", "neither"])
async def test_signed_intent_alone_controls_reacquisition(library, via, choice, monitor):
    factory, _, series, issue, file, path, trash = library
    async with factory.begin() as db:
        current = await db.get(Series, series.id)
        current.monitored = monitor == "series"
        if via == "folder":
            current.path = None
        (await db.get(Issue, issue.id)).manual_skip = choice == "wanted"
        arc = StoryArc(name="Test", monitored=monitor == "arc")
        db.add(
            IssueStoryArc(
                story_arc=arc,
                issue_id=issue.id,
                sequence_number=1,
                source_ordinal=1,
                resolution_state=StoryArcResolutionState.RESOLVED,
            )
        )
    body = LibraryBrowserDeleteRequest(path=str(path.parent if via == "folder" else path))
    async with factory() as db:
        if via == "issue":
            preview = await DeleteScope(issue_id=issue.id).preview(db, ACTOR.id)
        else:
            preview = (await preview_library_deletion(body, ACTOR, db))["preview"]
        assert preview.monitored_issue_count == int(monitor != "neither")
        assert preview.tokens["wanted"] != preview.tokens["skipped"]
        token = preview.tokens[choice]
    async with factory.begin() as db:
        if via == "issue":
            result = await delete_file_for_issue(issue.id, ACTOR, db, token)
            assert result.status.value == choice
        else:
            await delete_library_browser_entry(body, ACTOR, db, token)
    async with factory() as db:
        assert await db.get(LibraryFile, file.id) is None
        current_issue = await db.get(Issue, issue.id)
        assert current_issue.status.value == choice
        assert current_issue.manual_skip is (choice == "skipped")
        assert (await db.get(StoryArc, arc.id)).monitored is (monitor == "arc")
        assert (await db.get(Series, series.id)).monitored is (monitor == "series")
        eligible = await db.scalar(
            select(Issue.id)
            .join(Series)
            .where(Issue.id == issue.id, wanted_issue_eligibility_filter())
        )
        assert bool(eligible) is (choice == "wanted" and monitor != "neither")
    assert not path.exists() and list(trash.rglob(path.name))


async def test_confirmation_expires_when_story_arc_monitoring_changes(library):
    factory, _, _, issue, _, path, trash = library
    async with factory.begin() as db:
        arc = StoryArc(name="Arc", monitored=False)
        db.add(
            IssueStoryArc(
                story_arc=arc,
                issue_id=issue.id,
                sequence_number=1,
                source_ordinal=1,
                resolution_state=StoryArcResolutionState.RESOLVED,
            )
        )
    async with factory() as db:
        preview = await DeleteScope(issue_id=issue.id).preview(db, ACTOR.id)
    async with factory.begin() as db:
        (await db.get(StoryArc, arc.id)).monitored = True
    with pytest.raises(ValidationError, match="selection changed"):
        async with factory.begin() as db:
            await delete_file_for_issue(issue.id, ACTOR, db, preview.tokens["wanted"])
    assert path.exists() and not trash.exists()


async def test_records_offer_no_issue_intent_and_skip_rolls_back(library):
    factory, _, series, issue, file, path, trash = library
    async with factory() as db:
        preview = await DeleteScope.series([series.id]).preview(db, ACTOR.id)
        assert set(preview.tokens) == {"records", "files", "folder"}
        single = await DeleteScope(issue_id=issue.id).preview(db, ACTOR.id)
        await delete_file_for_issue(issue.id, ACTOR, db, single.tokens["skipped"])
        assert (await db.get(Issue, issue.id)).manual_skip
        await db.rollback()
    async with factory() as db:
        saved = await db.get(Issue, issue.id)
        assert not saved.manual_skip and saved.status.value == "owned"
        assert (await db.get(LibraryFile, file.id)).issue_id == issue.id
    assert path.read_bytes() == b"saved" and not list(trash.rglob(path.name))
