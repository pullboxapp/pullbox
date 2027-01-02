"""Verify the complete History order before paging on SQLite and PostgreSQL."""

from datetime import UTC, datetime

import pytest

from pullbox.api.v2.overviews import downloads
from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactAttempt,
    DirectArtifactHostKind,
    DirectArtifactRouteKind,
    DirectArtifactState,
)
from pullbox.models.download import DownloadClientType as Client
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.series import Series
from pullbox.schemas.api_overviews import DownloadQuery
from pullbox.ui.downloads_routes import load_download_history_context

# This block ties on every key and always crosses the page boundary.
TIED = list(range(33, 7, -1))


@pytest.fixture
async def history_db(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        action = Series(title="Action Comics", sort_title="action comics")
        batman = Series(title="Batman", sort_title="Batman")
        action50 = Issue(series=action, issue_number=50)
        bat2 = Issue(series=batman, issue_number=2)
        bat2a = Issue(series=batman, issue_number=2, issue_number_text="2A")
        bat10 = Issue(series=batman, issue_number=10)
        db.add_all([action50, bat2, bat2a, bat10])
        await db.flush()

        def add(
            id_, issue, title, size, client, minute, state=DownloadState.FAILED, *, cancelled=False
        ):
            db.add(
                DownloadHistory(
                    id=id_,
                    issue_id=issue.id,
                    title=title,
                    file_size=size,
                    download_url=f"https://example.invalid/{id_}",
                    download_client=client,
                    external_id=f"direct:{id_}" if client == Client.DIRECT else None,
                    updated_at=datetime(2026, 4, 3, 12, minute, tzinfo=UTC),
                    state=state,
                    error_message="Cancelled by user" if cancelled else None,
                )
            )

        add(1, bat10, "Pilot Alpha", 1536, Client.DIRECT, 4, DownloadState.COMPLETED)
        add(2, bat2, "Pilot alpha", 0, Client.DIRECT, 1)
        add(3, action50, "Pilot zebra", None, Client.SABNZBD, 2, cancelled=True)
        add(4, bat2a, "Pilot café", 1536, Client.SABNZBD, 3)
        add(5, bat10, "Pilot Batman", 512, Client.QBITTORRENT, 1, cancelled=True)
        add(6, bat10, "Pilot café!", 1535, Client.DELUGE, 4, DownloadState.COMPLETED)
        add(7, action50, "Pilot zebra", None, Client.SABNZBD, 2, cancelled=True)
        for history_id in range(8, 34):
            add(history_id, bat2, "Pilot Middle", 1024, Client.QBITTORRENT, 3)
        # A larger nonmatching release and a queue row must not steal a page slot.
        add(34, bat2, "Outside", 9999, Client.QBITTORRENT, 5)
        add(35, bat2, "Pilot queued", 9999, Client.QBITTORRENT, 6, DownloadState.SENT)

        # Client order is by stored type and update time, even when the host labels disagree.
        for attempt_id, issue, host in (
            (1, bat10, DirectArtifactHostKind.DATANODES),
            (2, bat2, DirectArtifactHostKind.MEGA),
        ):
            db.add(
                DirectAcquisitionAttempt(
                    id=attempt_id,
                    request_key=f"request-{attempt_id}",
                    issue_id=issue.id,
                    provider_identity="pullbox.getcomics",
                    provider_candidate_id=f"candidate-{attempt_id}",
                    state=DirectAcquisitionState.FAILED,
                    candidate_snapshot={},
                    artifact_attempts=[
                        DirectArtifactAttempt(
                            sequence_no=0,
                            artifact_identity=f"artifact-{attempt_id}",
                            route_kind=DirectArtifactRouteKind.DIRECT,
                            host_kind=host,
                            state=DirectArtifactState.FAILED,
                            is_selected=True,
                        )
                    ],
                )
            )
        await db.flush()
        yield db


async def _history(db, sort, page=1, *, search="Pilot", client=None, status=None, history_id=None):
    return await load_download_history_context(
        db,
        sort=sort,
        page=page,
        search_query=search,
        client=client,
        status=status,
        history_id=history_id,
    )


@pytest.mark.parametrize(
    "field, ascending, descending",
    [
        ("title", [2, 1, 5, 4, 6, *TIED, 7, 3], [7, 3, *TIED, 6, 4, 5, 2, 1]),
        ("issue", [7, 3, *TIED, 2, 4, 6, 5, 1], [6, 5, 1, 4, *TIED, 2, 7, 3]),
        ("status", [5, 7, 3, 6, 1, 2, *TIED, 4], [*TIED, 4, 2, 6, 1, 7, 3, 5]),
        ("client", [6, 2, 1, 5, *TIED, 7, 3, 4], [4, 7, 3, *TIED, 5, 1, 2, 6]),
        ("size", [2, 5, *TIED, 6, 4, 1, 7, 3], [4, 1, 6, *TIED, 5, 2, 7, 3]),
        ("updated_at", [5, 2, 7, 3, *TIED, 4, 6, 1], [6, 1, *TIED, 4, 7, 3, 5, 2]),
    ],
)
async def test_history_orders_all_matches_before_paging(history_db, field, ascending, descending):
    for sort, expected in ((field, ascending), ("-" + field, descending)):
        labels = {}
        for page, ids in ((1, expected[:25]), (2, expected[25:])):
            ctx = await _history(history_db, sort, page)
            assert (ctx["history_total"], ctx["history_pages"], ctx["page"]) == (33, 2, page)
            assert ctx["sort"] == sort
            assert [item.id for item in ctx["history_items"]] == ids
            labels.update(ctx["history_client_labels"])
        assert labels[1] == "Direct Download · DataNodes"
        assert labels[2] == "Direct Download · MEGA"


async def test_history_filters_and_single_record_scope(history_db):
    filters = {"status": "failed", "client": "qbittorrent"}
    for page, expected in ((1, TIED[:25]), (2, TIED[25:])):
        ctx = await _history(history_db, "-size", page, **filters)
        assert (ctx["history_total"], ctx["history_pages"]) == (26, 2)
        assert [item.id for item in ctx["history_items"]] == expected
    single = await _history(history_db, "issue", 2, history_id=8, **filters)
    assert (single["history_total"], single["page"]) == (1, 1)
    assert [item.id for item in single["history_items"]] == [8]
    excluded = await _history(history_db, "issue", history_id=34, **filters)
    assert excluded["history_total"] == 0


async def test_default_history_windows_agree_with_api_v2(history_db):
    expected = [34, 6, 1, *TIED, 4, 7, 3, 5, 2]
    for page, offset in ((1, 0), (2, 25)):
        ctx = await _history(history_db, "", page, search="")
        api = await downloads(history_db, DownloadQuery(view="history", limit=25, offset=offset))
        assert ctx["sort"] == "-updated_at"
        assert ctx["history_total"] == api.total == len(expected)
        assert [row.id for row in ctx["history_items"]] == expected[offset : offset + 25]
        assert [row.id for row in api.items] == expected[offset : offset + 25]
