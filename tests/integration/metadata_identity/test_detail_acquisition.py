"""Series and Issue Details must never infer permission to acquire from a badge."""

from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from pullbox.api.v1 import issues as api
from pullbox.models import DownloadState, Issue, IssueStatus
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.services.library_match_ownership import assignment_statuses
from pullbox.ui.series_detail_routes import load_series_issues_context
from tests.integration.metadata_identity.test_dashboard_acquisition import download, pending
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, prepare


async def test_detail_counts_filters_and_matching_share_live_evidence(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        root, series, owned = await prepare(s, tmp_path)
        await add_file(s, root, owned)
        missing, busy, direct, review = [
            Issue(series_id=series.id, issue_number=n, status=IssueStatus.WANTED)
            for n in range(4, 8)
        ]
        missing.status = IssueStatus.OWNED
        s.add_all([missing, busy, direct, review])
        await s.flush()
        s.add_all(
            [
                download(busy, DownloadState.COMPLETED),
                DirectAcquisitionAttempt(
                    issue_id=direct.id,
                    request_key="test",
                    provider_identity="offline",
                    provider_candidate_id="one",
                    state=DirectAcquisitionState.VALIDATING,
                ),
                pending(review, "a"),
                pending(review, "b"),
            ]
        )
        await s.flush()
        for status, expected in [
            ("owned", [owned.id]),
            ("downloading", [direct.id, busy.id]),
            ("wanted", [review.id]),
            ("review", [review.id, missing.id]),
        ]:
            data = await load_series_issues_context(s, series.id, status, 1, user_id=1)
            assert [row.id for row in data["issues"]] == expected
            assert data["filtered_total"] == len(expected)
            assert (data["owned_count"], data["wanted_count"], data["downloading_count"]) == (
                1,
                1,
                2,
            )
            assert data["review_count"] == 2 and data["searchable_count"] == 0
        statuses = await assignment_statuses(s, [owned, direct])
        assert statuses[owned.id] == IssueStatus.OWNED
        assert statuses[direct.id] == IssueStatus.DOWNLOADING
        assert owned.status == IssueStatus.WANTED and missing.status == IssueStatus.OWNED
        assert not s.dirty


@pytest.mark.parametrize(
    "kind,reason",
    [
        ("registered", "already_owned"),
        ("skipped", "not_wanted"),
        ("review", "pending_review"),
        ("busy", "already_downloading"),
        ("manual_skip", "not_wanted"),
        ("missing", "needs_review"),
    ],
)
async def test_single_auto_search_refuses_stale_or_protected_request(
    identity_probe_db, tmp_path, monkeypatch, kind, reason
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        root, _, item = await prepare(s, tmp_path)
        if kind == "registered":
            await add_file(s, root, item)
        elif kind == "skipped":
            item.status = IssueStatus.SKIPPED
        elif kind == "manual_skip":
            item.manual_skip = True
        elif kind == "busy":
            s.add(download(item, DownloadState.FINALIZING))
        elif kind == "review":
            s.add(pending(item, "a"))
        else:
            item.status = IssueStatus.OWNED
        before = item.status, item.manual_skip
    search = AsyncMock(side_effect=AssertionError("search must not start"))
    monkeypatch.setattr(api, "_run_issue_search", search)
    async with factory() as s:
        response = await api.download_issue(item.id, object(), s)
        assert response["status"] == reason and response["message"]
        search.assert_not_awaited()
        saved = await s.get(Issue, item.id)
        assert (saved.status, saved.manual_skip) == before


@pytest.mark.parametrize("change", ["skip", "download", "review"])
async def test_other_tab_blocks_handoff_during_search(
    identity_probe_db, tmp_path, monkeypatch, change
):
    from tests.unit.test_issue_search_helpers import _bundle, _outcome, _runtime

    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        iid = issue.id
    target = _bundle(iid, runtime=None, outcome=None).target
    outcome = _outcome(target)

    async def search(session, issue_id, **kwargs):
        await session.commit()
        async with factory.begin() as other:
            item = await other.get(Issue, issue_id)
            if change == "skip":
                item.status = IssueStatus.SKIPPED
                item.manual_skip = True
            elif change == "review":
                other.add(pending(item, "another"))
            else:
                other.add(download(item, DownloadState.QUEUED))
        return _bundle(issue_id, runtime=_runtime(), outcome=outcome)

    service = AsyncMock()
    monkeypatch.setattr(api, "_run_issue_search", search)
    monkeypatch.setattr(api, "attach_automatic_airdcpp_search", AsyncMock(return_value=outcome))
    monkeypatch.setattr("pullbox.composition.services.build_download_service", lambda _: service)
    async with factory() as s:
        response = await api.download_issue(iid, object(), s)
        assert response["status"] == "no_longer_eligible"
        assert not service.mock_calls


async def test_monitoring_rejects_stale_intent_and_preserves_explicit_skip(
    identity_probe_db, tmp_path
):
    from pullbox.services.detail_acquisition import set_monitoring

    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, item = await prepare(s, tmp_path)
        assert await set_monitoring(s, item, wanted=False, expected="wanted")
        assert item.manual_skip and item.status == IssueStatus.SKIPPED
        assert not await set_monitoring(s, item, wanted=True, expected="wanted")
        assert item.manual_skip and item.status == IssueStatus.SKIPPED
        assert await set_monitoring(s, item, wanted=True, expected="skipped")
        assert not item.manual_skip and item.status == IssueStatus.WANTED
        s.add(download(item, DownloadState.DOWNLOADING))
        await s.flush()
        assert not await set_monitoring(s, item, wanted=False, expected="wanted")


async def test_only_explicit_partial_recovery_allows_a_manual_replacement(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        s.add(
            pending(
                issue,
                "incomplete",
                source_kind="direct",
                failure_class="metadata",
                failure_code="direct_metadata_review_required",
                metadata_failure_code="partial_issue",
            )
        )
        await s.flush()
        assert (await api.detail_state(s, issue.id)).recovery
        assert (await api.download_issue(issue.id, object(), s))["status"] == "pending_review"
        await api._check_manual_grab(s, issue.id)
        s.add(pending(issue, "another candidate"))
        await s.flush()
        with pytest.raises(HTTPException) as conflict:
            await api._check_manual_grab(s, issue.id)
        assert conflict.value.status_code == 409
