"""An operator decision outlives its History row, not the issue it belongs to."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pullbox.api.v1 import intervention as api
from pullbox.core.exceptions import NotFoundError
from pullbox.core.release_parser import parse_release_title
from pullbox.models import Issue
from pullbox.models.blocklist import BlocklistReason
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.pending_match import InterventionDecision, PendingMatch, PendingMatchStatus
from pullbox.services.blocklist_service import BlocklistService as Blocks
from pullbox.services.intervention_service import InterventionService
from pullbox.services.issue_acquisition import pending_review
from pullbox.ui.intervention_context_loaders import load_intervention_context
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare

USER = SimpleNamespace(id=1, username="test", is_admin=True)


def review(issue, key, **details):
    return PendingMatch(
        issue_id=issue.id,
        release_title="Test  release",
        confidence="low",
        download_url=f"offline:{key}",
        match_details=details,
    )


@pytest.mark.parametrize("clear_all", [True, False])
async def test_explicit_rejection_survives_history_until_undo(
    identity_probe_db, tmp_path, clear_all
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path, number="1A")
        other = Issue(series_id=series.id, issue_number=2)
        match = review(issue, 1)
        s.add_all([match, other])
        await s.flush()
        iid, oid = issue.id, other.id
        await InterventionService().reject_match(s, match.id)
        if clear_all:
            await api.clear_intervention_history(USER, s)
        else:
            await api.remove_intervention_history_entry(match.id, USER, s)
    release = [SimpleNamespace(title="test RELEASE")]
    async with factory.begin() as s:
        assert await s.scalar(select(PendingMatch)) is None
        assert await Blocks.filter_results(s, release, issue_id=iid) == []
        assert await Blocks.filter_results(s, release, issue_id=oid) == release
        ctx = await load_intervention_context(s, tab="rejections", search_query="Badrock #1A")
        (decision,) = ctx["rejections"]
        await api.undo_match_rejection(decision.id, USER, s)
        assert await Blocks.filter_results(s, release, issue_id=iid) == release
        with pytest.raises(NotFoundError):
            await api.undo_match_rejection(decision.id, USER, s)


async def test_undo_preserves_history_releases_locator_and_cannot_undo_later_decisions(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        first, mirror = review(issue, 1), review(issue, 2)
        s.add_all([first, mirror])
        await s.flush()
        for row in (first, mirror):
            await InterventionService().reject_match(s, row.id)
        (did,) = (await s.scalars(select(InterventionDecision.id))).all()
        await Blocks.add_entry(s, first.release_title, BlocklistReason.MANUAL)
        await api.undo_match_rejection(did, USER, s)
        assert await Blocks.is_release_blocked(s, first.release_title)
        assert (await load_intervention_context(s, tab="history"))["history_total"] == 2
        await Blocks.clear_entries(s)
        new = review(issue, 1)
        s.add(new)
        await s.flush()
        await InterventionService().reject_match(s, new.id)
        with pytest.raises(NotFoundError):
            await api.undo_match_rejection(did, USER, s)
        assert (
            await Blocks.filter_results(
                s, [SimpleNamespace(title=new.release_title)], issue_id=issue.id
            )
            == []
        )


async def test_restart_stays_resolved_only_for_that_attempt(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        iid = issue.id

        def attempt(key):
            return DirectAcquisitionAttempt(
                issue_id=iid,
                request_key=key,
                provider_identity="offline",
                provider_candidate_id=key,
                state=DirectAcquisitionState.INTERVENTION,
            )

        first = attempt("one")
        s.add(first)
        await s.flush()
        match = review(
            issue,
            2,
            direct_attempt_id=first.id,
            source_kind="direct",
            resolution_reason="recovery_replanned",
        )
        match.status = PendingMatchStatus.APPROVED
        s.add(match)
        await s.flush()
        await api.clear_intervention_history(USER, s)
    async with factory.begin() as s:
        held = select(pending_review()).select_from(Issue).where(Issue.id == iid)
        assert not await s.scalar(held)
        with pytest.raises(NotFoundError):
            await api.undo_match_rejection(await s.scalar(select(InterventionDecision.id)), USER, s)
        assert not await s.scalar(held)
        s.add(attempt("two"))
        await s.flush()
        assert await s.scalar(held)


async def test_exact_display_search_and_outcomes(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path, number="1A")
        done = review(issue, 2, resolution_reason="metadata_completed")
        done.status = PendingMatchStatus.APPROVED
        s.add_all([done, review(issue, 1)])
        await Blocks.add_entry(s, "Seed", BlocklistReason.FAILED, issue_id=issue.id)
        for term, expected in [("Badrock #1A", 1), ("#1", 0), ("%", 0), ("_", 0)]:
            queue = await load_intervention_context(s, search_query=term)
            history = await load_intervention_context(s, tab="history", search_query=term)
            assert len(queue["pending_matches"]) == len(history["history_items"]) == expected
            assert (await Blocks.list_entries(s, search=term))[1] == expected
            assert sum((await Blocks.count_entries_by_reason(s, search=term)).values()) == expected
        assert not (
            await load_intervention_context(s, tab="history", outcome_filter="recovery_replanned")
        )["history_items"]
        assert not (await load_intervention_context(s, tab="history", outcome_filter="approved"))[
            "history_items"
        ]
        recovered = await load_intervention_context(
            s, tab="history", outcome_filter="metadata_completed"
        )
        assert recovered["history_outcomes"] == [("Metadata recovered", 1)]


@pytest.mark.parametrize(
    "release,expected",
    [
        ("Marvel.Comics.Presents.065", "Marvel Comics Presents"),
        ("DC.Comics.Presents.065", "DC Comics Presents"),
        ("Marvel.Team-Up.065", "Marvel Team-Up"),
        ("Marvel.X-Men.065", "X-Men"),
    ],
)
def test_known_publisher_led_series(release, expected):
    parsed = parse_release_title(release, expected_series=(expected,))
    assert parsed.series_name == expected
