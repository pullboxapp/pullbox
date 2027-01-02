"""Manual acquisition is scoped to a release and the copy the reader reviewed."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from pullbox.models.library import LibraryFile
from pullbox.services.submission_guard import replacement_identity
from tests.api import test_issue_grab as grab

_db_factory = grab._db_factory
session_headers = grab.session_headers
client = grab.client


@pytest.mark.parametrize("added", [True, False])
async def test_stale_copy_stops_grab_before_client_io(client, _db_factory, monkeypatch, added):
    issue_id = await grab._create_owned_issue(_db_factory)
    async with _db_factory.begin() as db:
        identity = await replacement_identity(db, issue_id)
        assert identity
        await db.execute(update(LibraryFile).values(file_size=789))
    factory = AsyncMock(return_value=None)
    monkeypatch.setattr("pullbox.composition.services.build_domain_download_service", factory)
    response = await client.post(
        f"/api/v1/issues/{issue_id}/grab",
        headers={"X-Pullbox-Expected-File": "missing" if added else identity},
        json=grab.GRAB_BODY_NZB,
    )
    assert response.status_code == 409
    assert "library copy changed" in response.text
    factory.assert_not_awaited()


ISSUE = {"id": 45, "series_id": 3, "series_title": "Signal", "issue_number": 12}
RESULT = {
    "indexer_name": "News",
    "indexer_id": 6,
    "download_url": "https://example.invalid/item",
    "title": "Signal 012.cbz",
    "match_details": {"parsed_issue": 12},
    "auto_grabbable": True,
}


def test_only_warning_free_single_issue_can_skip_review():
    from pullbox.ui.issue_search_actions import release_action

    single = release_action(RESULT, issue=ISSUE, search_log_id=8)
    assert single["review"] is None
    assert single["result"]["search_log_id"] == 8
    assert single["result"]["indexer_id"] == 6
    for warning in (
        {"match_details": {"review_reason": "Uncertain edition", "parsed_issue": 12}},
        {"match_details": {"parsed_issue": None}},
        {"auto_grabbable": False},
        {"coverage": ["11", "12"]},
    ):
        assert release_action({**RESULT, **warning}, issue=ISSUE)["review"]


def test_overrides_replacements_and_pack_require_one_combined_decision():
    from pullbox.ui.issue_search_actions import release_action

    pack = release_action(
        {**RESULT, "source_kind": "direct", "direct_attempt_id": 7, "coverage": ["11", "12"]},
        issue={**ISSUE, "has_library_file": True, "replacement_identity": "abc"},
        rejected=True,
    )
    assert pack["result"] == {"direct_attempt_id": 7}
    assert pack["review"]["confirmText"] == "Replace copy"
    for detail in ["Signal", "#12", "#11", "News", "rejected", "validation", "pack"]:
        assert detail in pack["review"]["message"]


def test_unknown_pack_and_non_automatic_eligibility_explain_why_review_is_needed():
    from pullbox.ui.issue_search_actions import release_action

    pack = release_action({**RESULT, "is_pack": True}, issue=ISSUE)
    assert "Coverage is unconfirmed" in pack["review"]["message"]
    hold = release_action({**RESULT, "auto_grabbable": False}, issue=ISSUE)
    assert "automatic download" in hold["review"]["message"]


def test_unavailable_and_blocked_routes_never_expose_a_write():
    from pullbox.ui.issue_search_actions import release_action

    for item in (
        {"source_kind": "direct", "direct_attempt_id": None},
        {"source_kind": "dc", "rejection_reason": "Unsafe"},
        {"download_url": None},
    ):
        blocked = release_action({**RESULT, **item}, issue=ISSUE, rejected=True)
        assert blocked["blocked"]
        assert "result" not in blocked
    active = release_action(RESULT, issue={**ISSUE, "grab_blocked": "Already downloading"})
    assert active == {"blocked": "Already downloading"}


def test_dc_override_preserves_opaque_grant_and_selection():
    from pullbox.ui.issue_search_actions import release_action

    selection = {"issue_id": 45}
    dc = release_action(
        {**RESULT, "source_kind": "dc", "rejection_reason": "Wrong edition"},
        issue=ISSUE,
        rejected=True,
        dc_token="opaque",
        release_selection=selection,
    )
    assert dc["result"] == {"dc_route_token": "opaque", "override_rejection": True}
    assert dc["selection"] == selection
    assert "Wrong edition" in dc["review"]["message"]
    assert dc["review"]["confirmText"] == "Grab anyway"
