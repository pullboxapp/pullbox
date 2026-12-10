"""A retained direct CBR with separate download-history and intervention identities."""

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactFailureClass,
)
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.pending_match import PendingMatch


async def seed_direct_metadata_history(
    session: AsyncSession, issue_id: int
) -> tuple[DownloadHistory, PendingMatch, DirectAcquisitionAttempt]:
    code = "direct_metadata_review_required"
    attempt = DirectAcquisitionAttempt(
        issue_id=issue_id,
        request_key=f"retained-history-{issue_id}",
        provider_identity="pullbox.getcomics",
        provider_candidate_id="collection",
        state=DirectAcquisitionState.INTERVENTION,
        failure_class=DirectArtifactFailureClass.POST_PROCESS,
        failure_code=code,
        plan_snapshot={"paired_metadata_copy": {"file_id": 2561}},
    )
    session.add(attempt)
    await session.flush()
    url = f"pullbox-direct://attempt/{attempt.id}"
    history = DownloadHistory(
        issue_id=issue_id,
        title="Captain America - Complete Collection (2013)",
        download_client=DownloadClientType.DIRECT,
        state=DownloadState.FAILED,
        download_url=url,
        external_id=f"direct:{attempt.id}",
        final_path="/comics/collection.cbr",
        error_message="Review file metadata on the issue, then retry this direct acquisition.",
    )
    pending = PendingMatch(
        issue_id=issue_id,
        release_title=history.title,
        confidence="low",
        download_url=url,
        match_details={
            "source_kind": "direct",
            "direct_attempt_id": attempt.id,
            "failure_code": code,
            "failure_class": "post_process",
        },
    )
    session.add_all([history, pending])
    await session.flush()
    return history, pending, attempt
