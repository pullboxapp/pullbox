"""Old metadata failures are not automatically permission to retry as a pack."""

import pytest

from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactFailureClass,
)
from pullbox.services.direct_pack_review import requires_retained_pack


@pytest.mark.parametrize(
    "change", ["none", "registered", "single", "repeated", "diagnostic", "safety", "completed"]
)
def test_only_unregistered_old_pack_conflict_gets_retained_retry(change):
    plan = {"coverage": {"selected_content_issue_numbers": ["5", "6"]}}
    attempt = DirectAcquisitionAttempt(
        plan_snapshot=plan,
        failure_code="direct_metadata_review_required",
        failure_class=DirectArtifactFailureClass.POST_PROCESS,
        state=DirectAcquisitionState.INTERVENTION,
        error_message=(
            "Pack metadata needs review. No pack issues were imported. "
            "Check the member's ComicInfo.xml / MetronInfo.xml against its selected issue, "
            "correct the source if needed, then retry."
        ),
    )
    if change == "registered":
        attempt.plan_snapshot = {**plan, "paired_metadata_copy": {"file_id": 12}}
    elif change in {"single", "repeated"}:
        attempt.plan_snapshot = {
            "coverage": {
                "selected_content_issue_numbers": ["5"] if change == "single" else ["5", "5"]
            }
        }
    elif change == "diagnostic":
        attempt.error_message = "A single downloaded file needs metadata review."
    elif change == "safety":
        attempt.failure_class = DirectArtifactFailureClass.SAFETY
    elif change == "completed":
        attempt.state = DirectAcquisitionState.COMPLETED
    assert requires_retained_pack(attempt) is (change == "none")
