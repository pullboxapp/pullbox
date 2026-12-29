"""UI contracts for first-class Story Arc management."""

from __future__ import annotations

import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, text

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pullbox.config import get_settings
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.config import SystemConfig
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot, MatchConfidence
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.publisher import Publisher
from pullbox.models.reader import IssueReaderState
from pullbox.models.series import Series
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcExternalIdentity,
    StoryArcLifecycle,
    StoryArcPlacement,
    StoryArcPlacementMode,
    StoryArcPlacementOwnership,
    StoryArcPlacementState,
    StoryArcResolutionState,
    StoryArcSourceKind,
    StoryArcSymlinkStyle,
)
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from pullbox.services.story_arc_managed_reorder import StoryArcManagedReorderService
from pullbox.services.story_arc_placement_integration import (
    StoryArcPlacementPolicy,
    StoryArcPlacementPolicyInput,
    StoryArcPlacementPolicyMode,
    StoryArcPlacementSyncService,
)
from pullbox.services.story_arc_service import StoryArcService
from pullbox.ui import story_arc_presenters, story_arc_routes
from pullbox.ui.story_arc_presenters import _load_sync_work_summary

if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytest_plugins = ["conftest_security"]

os.environ.setdefault("PULLBOX_SECRET_KEY", "test-secret-key-for-story-arc-ui")


@pytest.fixture(autouse=True)
def _enable_manual_story_arc_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        story_arc_routes,
        "get_settings",
        lambda: get_settings().model_copy(update={"story_arc_manual_create_enabled": True}),
        raising=False,
    )


def _csrf_header_for(client: AsyncClient) -> dict[str, str]:
    token = client.cookies.get(SESSION_COOKIE_NAME) or ""
    csrf = AuthService.get_csrf_token_from_session(token) or ""
    return {"X-CSRF-Token": csrf}


@pytest.mark.parametrize("inline", [False, True])
async def test_reorder_saves_once_without_confirmation(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    inline: bool,
) -> None:
    ids = await _seed_detail_arc(sec_db)
    async with sec_db() as session:
        arc = await session.get(StoryArc, ids["arc"])
        assert arc is not None
        revision = arc.revision
    headers = _csrf_header_for(authenticated_client)
    if inline:
        headers.update({"HX-Request": "true", "HX-Target": "story-arc-detail-page"})
    data = {"direction": "down", "expected_revision": revision, "return_per_page": 1}
    url = f"/story-arcs/{ids['arc']}/memberships/{ids['million_membership']}/move"
    response = await authenticated_client.post(
        url, data=data, headers=headers, follow_redirects=False
    )
    async with sec_db() as session:
        members = await StoryArcService().list_memberships(session, ids["arc"])
        assert [member.id for member in members] == [
            ids["annual_membership"],
            ids["million_membership"],
            ids["fractional_membership"],
        ], "One click must persist the move without a confirmation round trip"
        arc = await session.get(StoryArc, ids["arc"])
        assert arc is not None and arc.revision == revision + 1
    if inline:
        assert response.status_code == 200
        assert "HX-Redirect" not in response.headers
        assert "page=2" in response.headers["HX-Replace-Url"]
        assert 'data-testid="story-arc-reorder-preview"' not in response.text
        assert 'data-testid="story-arc-placement-preview"' not in response.text
        assert 'data-testid="story-arc-placement-state"' not in response.text
        assert "story-arc-reordered" in response.headers["HX-Trigger-After-Settle"]
    else:
        assert response.status_code == 303
        assert "notice=moved-down" in response.headers["location"]
    # Replaying a stale page cannot accidentally move the issue a second time.
    repeated = await authenticated_client.post(
        url, data=data, headers=headers, follow_redirects=False
    )
    if inline:
        assert repeated.status_code == 200
        assert "HX-Redirect" not in repeated.headers
        assert 'role="alert"' in repeated.text
    else:
        assert "error=conflict" in repeated.headers["location"]
    async with sec_db() as session:
        arc = await session.get(StoryArc, ids["arc"])
        assert arc is not None and arc.revision == revision + 1


async def test_return_link_checks_existence_privately_without_rendering_the_arc(
    authenticated_client: AsyncClient,
    unauthenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = await _seed_detail_arc(sec_db)
    render = AsyncMock(side_effect=AssertionError("Checking a link must not load its issue list"))
    monkeypatch.setattr(story_arc_routes, "_render_story_arc_detail", render)
    url = f"/story-arcs/{ids['arc']}"
    denied = await unauthenticated_client.head(url, follow_redirects=False)
    assert denied.status_code in {401, 302, 303, 307}
    async with sec_db.begin() as session:
        arc = await session.get(StoryArc, ids["arc"])
        assert arc
        arc.lifecycle = StoryArcLifecycle.ARCHIVED
    available = await authenticated_client.head(url)
    assert available.status_code == 204 and not available.content
    assert "no-store" in available.headers["cache-control"]
    assert (await authenticated_client.head("/story-arcs/999999")).status_code == 404
    render.assert_not_awaited()


async def test_detail_does_not_inspect_placement_files_for_removed_cards(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = await _seed_detail_arc(sec_db)
    preview = AsyncMock(wraps=story_arc_routes.load_story_arc_placement_context)
    monkeypatch.setattr(story_arc_routes, "load_story_arc_placement_context", preview)
    response = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
    assert response.status_code == 200
    preview.assert_not_awaited()
    assert "No separate folder" in response.text


@pytest.mark.parametrize("resolution_state", list(StoryArcResolutionState))
async def test_arc_file_status_is_a_small_independently_refreshed_surface(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    resolution_state: StoryArcResolutionState,
) -> None:
    ids = await _seed_detail_arc(sec_db)
    async with sec_db() as session:
        member = await session.get(IssueStoryArc, ids["fractional_membership"])
        member.resolution_state = resolution_state
        await session.commit()
        detail = await story_arc_presenters.load_story_arc_detail(
            session, story_arc_id=ids["arc"], page=1, per_page=25, user_id=1
        )
    response = await authenticated_client.get(f"/story-arcs/{ids['arc']}/file-sync")
    assert response.status_code == 200
    assert 'id="story-arc-file-sync"' in response.text
    assert "Representative placement preview" not in response.text
    assert "Durable placement state" not in response.text
    assert detail.review_count == detail.chapter_review_count
    suffix = "" if detail.review_count == 1 else "s"
    assert f">{detail.review_count} chapter review{suffix}</span>" in response.text
    assert 'id="story-arc-review-footer" hx-swap-oob="outerHTML"' in response.text


async def test_arc_file_retry_is_csrf_protected_idempotent_and_background_only(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pullbox.services.story_arc_sync_queue import enqueue_story_arc_sync_work

    ids = await _seed_placement_arc(sec_db, tmp_path)
    arc_id = int(ids["arc"])
    async with sec_db() as session:
        await StoryArcPlacementSyncService().update_policy(
            session,
            arc_id,
            expected_revision=int(ids["revision"]),
            proposal=StoryArcPlacementPolicyInput(
                mode="copy",
                target_library_root_id=int(ids["root"]),
                destination_root=str(ids["destination"]),
                synchronize=True,
            ),
        )
        arc = await session.get(StoryArc, arc_id)
        source = await session.scalar(select(LibraryFile))
        await enqueue_story_arc_sync_work(session, source)
        work = await session.scalar(select(StoryArcSyncWork))
        assert work is not None
        work.state = StoryArcSyncWorkState.FAILED
        work.last_error_code = "root_unavailable"
        revision = arc.revision
        session.add(
            StoryArcSyncWork(
                issue_story_arc_id=work.issue_story_arc_id,
                library_file_id=source.id,
                desired_generation="old-failed-attempt",
                source_signature_hash="old",
                source_file_path=source.file_path,
                source_file_size=source.file_size,
                source_file_modified_at=source.file_modified_at,
                story_arc_revision=revision - 1,
                membership_sequence=1,
                policy_schema_version=1,
                state=StoryArcSyncWorkState.FAILED,
            )
        )
        await session.commit()
        detail = await story_arc_presenters.load_story_arc_detail(
            session,
            story_arc_id=arc_id,
            page=1,
            per_page=25,
            user_id=1,
        )
        assert detail.sync_failure_count == 1, "Historical retries must not inflate review counts"
    monkeypatch.setattr(story_arc_routes, "request_story_arc_sync_now", lambda: None)
    page = await authenticated_client.get(f"/story-arcs/{arc_id}")
    assert (
        "1 files could not synchronize because the destination folder was unavailable" in page.text
    )
    assert '<button type="submit" class="btn-ghost btn-sm">Recheck and retry<' in page.text
    assert page.text.count('id="story-arc-review-badge"') == 1
    assert page.text.count('id="story-arc-review-footer"') == 1
    url = f"/story-arcs/{arc_id}/file-sync/retry"
    denied = await authenticated_client.post(url, data={"expected_revision": revision})
    assert denied.status_code == 403
    first = await authenticated_client.post(
        url, data={"expected_revision": revision}, headers=_csrf_header_for(authenticated_client)
    )
    assert first.status_code == 200
    assert "1 files queued" in first.text
    assert 'id="story-arc-review-badge"' in first.text
    assert 'hx-swap-oob="outerHTML"' in first.text
    assert ">No reviews</span>" in first.text
    assert 'id="story-arc-review-footer"' in first.text
    assert 'role="progressbar"' in first.text
    assert 'hx-trigger="every 3s"' in first.text
    second = await authenticated_client.post(
        url, data={"expected_revision": revision}, headers=_csrf_header_for(authenticated_client)
    )
    assert "0 files queued" in second.text
    assert Path(str(ids["canonical"])).read_bytes() == b"canonical story arc issue"
    assert list(Path(str(ids["destination"])).iterdir()) == []


@pytest.mark.parametrize(
    "decision", ["replace", "keep_then_library_changes", "keep_then_arc_changes"]
)
async def test_changed_copy_review_previews_one_work_item_before_confirmation(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    decision: str,
) -> None:
    import re
    from html import unescape

    from pullbox.services.story_arc_sync_queue import (
        enqueue_story_arc_sync_work,
        process_story_arc_sync_work,
    )

    keep = decision != "replace"
    ids = await _seed_placement_arc(sec_db, tmp_path)
    arc, member = int(ids["arc"]), int(ids["membership"])
    service = StoryArcPlacementSyncService()
    trash = tmp_path / "trash"
    trash.mkdir()
    async with sec_db() as session:
        session.add(SystemConfig(key="utility_trash_folder", value=str(trash)))
        await service.update_policy(
            session,
            arc,
            expected_revision=int(ids["revision"]),
            proposal=StoryArcPlacementPolicyInput(
                mode="copy",
                target_library_root_id=int(ids["root"]),
                destination_root=str(ids["destination"]),
                synchronize=True,
            ),
        )
        synced = await service.sync_membership(session, arc, member)
        assert synced.placement
        target = Path(synced.placement.placement_path)
        source = Path(str(ids["canonical"]))
        source.write_bytes(b"the newer library comic")
        f = await session.scalar(select(LibraryFile))
        f.file_size = source.stat().st_size
        await enqueue_story_arc_sync_work(session, f)
        await session.commit()
    result = await process_story_arc_sync_work(session_factory=sec_db, discover=False)
    assert result.failed == 1
    async with sec_db() as session:
        work = await session.scalar(
            select(StoryArcSyncWork).where(StoryArcSyncWork.state == StoryArcSyncWorkState.FAILED)
        )
        assert work
        url = f"/story-arcs/{arc}/file-sync/{work.id}/replacement"
    status = f"/story-arcs/{arc}/file-sync"
    listing = await authenticated_client.get(status)
    assert "1 changed copy needs review" in listing.text
    assert ">1 file review</span>" in listing.text
    page = await authenticated_client.get(f"/story-arcs/{arc}")
    assert ">1 file review</span>" in page.text
    assert "DC One Million" in listing.text and url in listing.text
    assert "Recheck and retry" not in listing.text
    assert (
        '<button type="submit" class="btn-ghost btn-sm">Recheck without replacing<' in listing.text
    )
    preview = await authenticated_client.get(url)
    assert "Replace arc copy" in preview.text
    assert "Why this copy is flagged" in preview.text
    assert "could not verify whether the pages changed" in preview.text
    assert "Keep current copy" in preview.text
    assert target.read_bytes() == b"canonical story arc issue"
    token = unescape(re.search(r'name="preview_token" value="([^"]+)"', preview.text)[1])
    denied = await authenticated_client.post(
        url, data={"preview_token": token, "decision": "keep" if keep else "replace"}
    )
    assert denied.status_code == 403
    data = {"preview_token": token, "decision": "keep" if keep else "replace"}
    before = (source.stat().st_ctime_ns, target.stat().st_ctime_ns)
    done = await authenticated_client.post(
        url, data=data, headers=_csrf_header_for(authenticated_client)
    )
    if keep:
        assert "1 kept by choice" in done.text
        assert "1 of 1 synchronized" not in done.text
        assert ">No reviews</span>" in done.text
        assert target.read_bytes() == b"canonical story arc issue"
        async with sec_db() as session:
            assert (
                await service.sync_membership(session, arc, member)
            ).outcome == "kept_after_review"
            assert (source.stat().st_ctime_ns, target.stat().st_ctime_ns) == before
            changed = source if decision == "keep_then_library_changes" else target
            changed.write_bytes(b"an edit after the choice")
            with pytest.raises(story_arc_routes.StoryArcPlacementIntegrationError):
                await service.sync_membership(session, arc, member)
            assert changed.read_bytes() == b"an edit after the choice"
        assert not list(trash.iterdir())
        return
    assert "1 of 1 synchronized" in done.text
    assert target.read_bytes() == source.read_bytes() == b"the newer library comic"


async def test_monitor_help_uses_shared_tooltip_and_screen_reader_description(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
) -> None:
    ids = await _seed_detail_arc(sec_db)
    response = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
    assert response.status_code == 200
    help_text = (
        "Monitoring checks for new members and searches for missing issues "
        "starting two days before release. "
        "Parent series monitoring stays unchanged."
    )
    control = re.search(
        r'<form\b[^>]*data-testid="story-arc-action-monitor-control"[^>]*>(.*?)</form>',
        response.text,
        re.DOTALL,
    )
    assert control is not None
    assert f'data-tip="{help_text}"' in control.group(1)
    assert 'aria-describedby="story-arc-monitor-help"' in control.group(1)
    assert f'<p id="story-arc-monitor-help" class="sr-only">{help_text}</p>' in response.text


@pytest.mark.parametrize("provider_linked", [False, True])
async def test_provider_authoring_controls_and_direct_posts_are_gated(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    provider_linked: bool,
) -> None:
    ids = await _seed_detail_arc(sec_db)
    async with sec_db() as session:
        arc = await session.get(StoryArc, ids["arc"])
        arc.source_kind = (
            StoryArcSourceKind.MYLAR3 if provider_linked else StoryArcSourceKind.PROVIDER
        )
        arc.comicvine_id = 31 if provider_linked else None
        await session.commit()
    url = f"/story-arcs/{ids['arc']}"
    page = await authenticated_client.get(url)
    assert page.status_code == 200
    assert 'data-testid="story-arc-add-membership-form"' not in page.text
    assert 'data-testid="story-arc-remove-membership-' not in page.text
    assert 'data-testid="story-arc-action-monitor-control"' in page.text
    assert 'aria-label="Move issue 1000000 down"' in page.text
    assert 'data-testid="story-arc-local-issue-search-' in page.text
    for action, data in [
        ("memberships", {"sequence_number": "99", "source_issue_number_text": "99"}),
        (f"memberships/{ids['million_membership']}/remove", {}),
    ]:
        blocked = await authenticated_client.post(
            f"{url}/{action}",
            data=data,
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert blocked.status_code == 303
        assert "error=provider-managed" in blocked.headers["location"]
    async with sec_db() as session:
        assert await session.get(IssueStoryArc, ids["million_membership"]) is not None
        assert await session.get(Issue, ids["million_issue"]) is not None


async def test_manual_edit_flag_restores_provider_membership_controls(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pullbox.services import story_arc_editing_policy

    monkeypatch.setattr(
        story_arc_editing_policy,
        "get_settings",
        lambda: SimpleNamespace(story_arc_manual_edit_enabled=True),
    )
    ids = await _seed_detail_arc(sec_db)
    async with sec_db() as session:
        arc = await session.get(StoryArc, ids["arc"])
        arc.comicvine_id = 31
        await session.commit()
    page = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
    assert 'data-testid="story-arc-add-membership-form"' in page.text
    assert 'data-testid="story-arc-remove-membership-' in page.text


async def test_provider_review_confirms_order_without_offering_unrelated_replacements(
    authenticated_client: AsyncClient, sec_db: async_sessionmaker[AsyncSession]
) -> None:
    ids = await _seed_detail_arc(sec_db)
    async with sec_db() as session:
        arc = await session.get(StoryArc, ids["arc"])
        arc.comicvine_id = 31
        member = await session.get(IssueStoryArc, ids["million_membership"])
        member.source_kind = StoryArcSourceKind.PROVIDER
        member.source_issue_id = "411"
        member.evidence = {"provider": "comicvine", "catalog_review_required": True}
        issue = await session.get(Issue, ids["million_issue"])
        issue.comicvine_id = 411
        await session.commit()
    url = f"/story-arcs/{ids['arc']}"
    page = await authenticated_client.get(url)
    assert "Confirm reading order" in page.text
    assert (
        f'data-testid="story-arc-local-issue-search-{ids["million_membership"]}"' not in page.text
    )
    assert f'data-testid="story-arc-local-issue-search-{ids["annual_membership"]}"' in page.text
    rejected = await authenticated_client.post(
        f"{url}/memberships/{ids['million_membership']}/resolve",
        data={"issue_id": ids["annual_issue"]},
        headers=_csrf_header_for(authenticated_client),
        follow_redirects=False,
    )
    assert "error=provider-identity" in rejected.headers["location"]
    confirmed = await authenticated_client.post(
        f"{url}/memberships/{ids['million_membership']}/resolve",
        data={"issue_id": ids["million_issue"]},
        headers=_csrf_header_for(authenticated_client),
        follow_redirects=False,
    )
    assert "notice=resolved" in confirmed.headers["location"]
    async with sec_db() as session:
        member = await session.get(IssueStoryArc, ids["million_membership"])
        assert member.issue_id == ids["million_issue"]
        assert member.evidence["catalog_review_required"] is False


@pytest.mark.parametrize("state", ["owned", "wanted", "registered", "identity"])
async def test_provider_banner_finds_chapter_off_page_and_explains_its_next_step(
    authenticated_client, sec_db, state
):
    ids = await _seed_detail_arc(sec_db)
    mid = ids["million_membership"]
    async with sec_db.begin() as session:
        arc = await session.get(StoryArc, ids["arc"])
        arc.comicvine_id = 31
        for key in ("annual_membership", "fractional_membership"):
            (
                await session.get(IssueStoryArc, ids[key])
            ).resolution_state = StoryArcResolutionState.SKIPPED
        member = await session.get(IssueStoryArc, mid)
        member.sequence_number = 77  # Display position is third, not the stored sequence value.
        member.evidence = {"catalog_review_required": True}
        if state == "identity":
            member.resolution_state = StoryArcResolutionState.PENDING
        elif state in {"wanted", "registered"}:
            (await session.get(Issue, ids["million_issue"])).status = IssueStatus.WANTED
            if state == "wanted":
                file = await session.scalar(
                    select(LibraryFile).where(LibraryFile.issue_id == ids["million_issue"])
                )
                assert file is not None
                await session.delete(file)
    url = f"/story-arcs/{ids['arc']}"
    page = await authenticated_client.get(url, params={"per_page": 1})
    banner = re.search(r'data-testid="story-arc-chapter-review".*?</section>', page.text, re.S)
    assert banner is not None
    text = banner.group()
    assert "Chapter 3: DC One Million #1000000" in text
    assert ("is matched and owned" in text) == (state in {"owned", "registered"})
    assert ("Confirm its reading order" in text) == (state != "identity")
    assert ("Review its issue match" in text) == (state == "identity")
    assert "0 no longer listed" not in text
    assert f'href="{url}?page=3&amp;per_page=1&amp;review_member={mid}"' in text
    target = await authenticated_client.get(
        url, params={"page": 3, "per_page": 1, "review_member": mid}
    )
    assert 'x-data="{ reviewOpen: true }"' in target.text
    if state != "identity":
        assert re.search(
            r'<button\b[^>]*class="btn-primary btn-sm"[^>]*>Confirm reading order</button>',
            target.text,
        )
    else:
        assert ">Confirm issue match</button>" in target.text
        assert ">Confirm reading order</button>" not in target.text
    async with sec_db() as session:
        assert (await session.get(IssueStoryArc, mid)).evidence["catalog_review_required"]


def _copy_policy_form(
    ids: dict[str, int | str],
    *,
    expected_revision: int | None = None,
) -> dict[str, str | int]:
    return {
        "expected_revision": (
            int(ids["revision"]) if expected_revision is None else expected_revision
        ),
        "mode": "copy",
        "target_library_root_id": int(ids["root"]),
        "destination_root": str(ids["destination"]),
        "folder_template": "{StoryArc}",
        "file_template": "{ReadingOrder:03d} - {Series} {IssueNumber}{IssueTitleOptional}",
        "symlink_style": "",
        "synchronize": "true",
    }


async def test_story_arc_root_options_keep_reference_only_current_policy_visible(
    sec_db: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    default_path = tmp_path / "default"
    current_path = tmp_path / "current-reference-only"
    default_path.mkdir()
    current_path.mkdir()
    async with sec_db() as session:
        default = LibraryRoot(
            name="Default managed",
            path=str(default_path),
            enabled=True,
            allow_managed_writes=True,
            is_default_managed_destination=True,
        )
        current = LibraryRoot(
            name="Current reference-only policy",
            path=str(current_path),
            enabled=True,
            allow_referenced_registrations=True,
            allow_managed_writes=False,
        )
        offline = LibraryRoot(
            name="Offline managed",
            path=str(tmp_path / "offline"),
            enabled=True,
            allow_managed_writes=True,
        )
        session.add_all([default, current, offline])
        await session.flush()

        roots, truncated = await story_arc_presenters.load_story_arc_placement_roots(
            session,
            selected_root_id=current.id,
        )

    assert truncated is False
    assert [root.id for root in roots] == [default.id, current.id]
    assert roots[0].can_manage is True
    assert roots[1].enabled is True
    assert roots[1].can_manage is False
    assert roots[1].can_reference is True


@pytest.mark.parametrize(
    ("mode", "synchronize", "summary_label", "synchronization_label"),
    [
        (
            StoryArcPlacementPolicyMode.LOGICAL,
            False,
            "No separate folder",
            "No file synchronization",
        ),
        (StoryArcPlacementPolicyMode.COPY, True, "Copied to arc folder", "Synchronized"),
        (StoryArcPlacementPolicyMode.COPY, False, "Copied to arc folder", "Manual"),
        (
            StoryArcPlacementPolicyMode.HARDLINK,
            True,
            "Hardlinked into arc folder",
            "Synchronized",
        ),
        (
            StoryArcPlacementPolicyMode.SYMLINK,
            True,
            "Symlinked into arc folder",
            "Synchronized",
        ),
        (
            StoryArcPlacementPolicyMode.REFERENCE_ONLY,
            True,
            "Existing files referenced",
            "Synchronized",
        ),
    ],
)
def test_placement_policy_summary_names_the_effective_file_behavior(
    mode: StoryArcPlacementPolicyMode,
    synchronize: bool,
    summary_label: str,
    synchronization_label: str,
) -> None:
    view = story_arc_presenters._placement_policy_view(
        StoryArcPlacementPolicy(
            configured=mode is not StoryArcPlacementPolicyMode.LOGICAL,
            revision=1,
            mode=mode,
            target_library_root_id=None,
            destination_root=None,
            folder_template="{StoryArc}",
            file_template="{ReadingOrder:03d} - {OriginalFilename}",
            symlink_style=None,
            synchronize=synchronize,
        )
    )

    assert view.summary_label == summary_label
    assert view.synchronization_label == synchronization_label


async def _seed_list_arcs(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    service = StoryArcService()
    async with factory() as session:
        absolute = await service.create(
            session,
            name="Absolute Power",
            description="A multiverse event",
            monitored=True,
            search_missing=True,
        )
        await service.add_membership(
            session,
            absolute.id,
            issue_id=None,
            sequence_number=1,
            source_issue_number_text="1AU",
        )
        brainiac = await service.create(session, name="House of Brainiac", monitored=False)
        archived = await service.create(session, name="Absolute Universe")
        await service.archive(session, archived.id, expected_revision=1)
        await session.commit()
        return {
            "absolute": absolute.id,
            "brainiac": brainiac.id,
            "archived": archived.id,
        }


async def _seed_registry_metrics_arc(
    factory: async_sessionmaker[AsyncSession],
    *,
    user_id: int,
    root_path: Path,
) -> int:
    service = StoryArcService()
    async with factory() as session:
        publisher = Publisher(name="DC Comics")
        root = LibraryRoot(name="Registry library", path=str(root_path), enabled=True)
        series = Series(title="Registry Series", sort_title="registry series")
        session.add_all([publisher, root, series])
        await session.flush()
        owned = Issue(
            series_id=series.id,
            issue_number=1,
            issue_number_text="1",
            status=IssueStatus.OWNED,
        )
        wanted = Issue(
            series_id=series.id,
            issue_number=2,
            issue_number_text="2",
            status=IssueStatus.WANTED,
        )
        session.add_all([owned, wanted])
        await session.flush()
        library_file = LibraryFile(
            issue_id=owned.id,
            library_root_id=root.id,
            file_path=str(root_path / "Registry Series 001.cbz"),
            file_name="Registry Series 001.cbz",
            file_size=1024,
            file_format=FileFormat.CBZ,
            file_modified_at=datetime.now(UTC),
            match_confidence=MatchConfidence.MANUAL,
        )
        session.add(library_file)
        session.add(
            IssueReaderState(
                user_id=user_id,
                issue_id=owned.id,
                completed_at=datetime.now(UTC),
                completion_updated_at=datetime.now(UTC),
            )
        )
        arc = await service.create(
            session,
            name="Registry Event",
            monitored=True,
            search_missing=True,
        )
        arc.publisher_id = publisher.id
        arc.comicvine_id = 31
        arc.comicvine_url = "https://comicvine.example/story-arc/31"
        arc.cover_url = "https://comicvine.example/story-arc/31.jpg"
        owned_membership = await service.add_membership(
            session,
            arc.id,
            issue_id=owned.id,
            sequence_number=1,
        )
        await service.add_membership(
            session,
            arc.id,
            issue_id=wanted.id,
            sequence_number=2,
        )
        ambiguous = await service.add_membership(
            session,
            arc.id,
            issue_id=None,
            sequence_number=3,
            source_issue_number_text="3",
        )
        ambiguous.resolution_state = StoryArcResolutionState.AMBIGUOUS
        session.add(
            StoryArcPlacement(
                issue_story_arc_id=owned_membership.id,
                library_file_id=library_file.id,
                library_root_id=root.id,
                placement_path=str(root_path / "Story Arcs" / "Registry Event 001.cbz"),
                ownership=StoryArcPlacementOwnership.REFERENCED,
                state=StoryArcPlacementState.FAILED,
            )
        )
        await session.commit()
        return arc.id


async def _seed_detail_arc(factory: async_sessionmaker[AsyncSession]) -> dict[str, int]:
    service = StoryArcService()
    async with factory() as session:
        root = LibraryRoot(name="Story Arc Library", path="/tmp/story-arc-ui", enabled=True)
        million_series = Series(title="DC One Million", sort_title="dc one million")
        annual_series = Series(title="Batman Annual", sort_title="batman annual")
        session.add_all([root, million_series, annual_series])
        await session.flush()

        million = Issue(
            series_id=million_series.id,
            issue_number=1_000_000,
            issue_number_text="1000000",
            title="The Final Hour",
            status=IssueStatus.OWNED,
        )
        annual = Issue(
            series_id=annual_series.id,
            issue_number=1,
            issue_number_text="1",
            title="Annual Resolution Target",
            status=IssueStatus.WANTED,
        )
        session.add_all([million, annual])
        await session.flush()
        session.add(
            LibraryFile(
                issue_id=million.id,
                library_root_id=root.id,
                file_path="/tmp/story-arc-ui/DC One Million 1000000.cbz",
                file_name="DC One Million 1000000.cbz",
                file_size=1024,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime(2026, 8, 30, tzinfo=UTC),
                match_confidence=MatchConfidence.MANUAL,
            )
        )

        arc = await service.create(
            session,
            name="DC Numbering",
            description="Exact issue number regression coverage",
            monitored=True,
            search_missing=True,
        )
        million_membership = await service.add_membership(
            session,
            arc.id,
            issue_id=million.id,
            sequence_number=1,
            source_issue_number_text="1000000",
        )
        annual_membership = await service.add_membership(
            session,
            arc.id,
            issue_id=None,
            sequence_number=2,
            source_issue_number_text="1AU",
        )
        fractional_membership = await service.add_membership(
            session,
            arc.id,
            issue_id=None,
            sequence_number=3,
            source_issue_number_text="0.5",
        )
        await session.commit()
        return {
            "arc": arc.id,
            "million_issue": million.id,
            "annual_issue": annual.id,
            "million_membership": million_membership.id,
            "annual_membership": annual_membership.id,
            "fractional_membership": fractional_membership.id,
        }


@pytest.mark.parametrize(
    ("cv_state", "metron_url", "expected"),
    [
        ("verified", "https://metron.cloud/arc/event/", "Metron"),
        ("verified", "https://other.example/arc/event/", "Comic Vine"),
        ("stale", "https://other.example/arc/event/", None),
        ("conflicted", "https://metron.cloud/arc/event/", "Metron"),
    ],
)
async def test_arc_heading_uses_verified_pages_and_story_arc_priority(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    cv_state: str,
    metron_url: str,
    expected: str | None,
) -> None:
    ids = await _seed_detail_arc(sec_db)
    async with sec_db.begin() as session:
        arc = await session.get(StoryArc, ids["arc"])
        arc.comicvine_id = 31
        arc.comicvine_url = "https://other.example/stale"
        for source, key, url, state, rank in (
            ("comicvine", "31", None, cv_state, 1),
            ("metron", "639", metron_url, "verified", 2),
        ):
            session.add(
                StoryArcExternalIdentity(
                    story_arc_id=arc.id,
                    namespace="story_arc",
                    source=source,
                    external_id=key,
                    source_url=url,
                    verification_state=IdentityVerificationState(state),
                )
            )
            session.add(
                MetadataSourceConfig(
                    source=source + "_api",
                    priority=rank,
                    domain_priorities={"story_arcs": 3 - rank},
                    enabled=True,
                    revision=1,
                )
            )
    page = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
    assert page.status_code == 200
    assert "other.example" not in page.text
    heading = re.search(r'data-testid="story-arc-detail-title".*?</h2>', page.text, re.S)[0]
    if expected:
        url = (
            metron_url
            if expected == "Metron"
            else "https://comicvine.gamespot.com/story-arc/4045-31/"
        )
        assert f'href="{url}"' in heading
        assert f'aria-label="Open DC Numbering on {expected}"' in heading
        assert (
            url in (await authenticated_client.get(f"/story-arcs/{ids['arc']}/provider-links")).text
        )
    else:
        assert "href=" not in heading
    if cv_state != "verified":
        assert "4045-31" not in page.text
        assert "Metron" in page.text and "639" in page.text
        assert "Unlinked" not in page.text


async def test_arc_labels_use_current_library_names_only_for_resolved_chapters(
    authenticated_client: AsyncClient, sec_db: async_sessionmaker[AsyncSession]
) -> None:
    ids = await _seed_detail_arc(sec_db)
    async with sec_db.begin() as session:
        member = await session.get(IssueStoryArc, ids["million_membership"])
        member.source_series_name = "Old series"
        member.source_issue_title = "Old title"
        member.source_issue_number_text = "1000000AU"
        missing = await session.get(IssueStoryArc, ids["annual_membership"])
        missing.source_series_name = "Snapshot series"
        missing.source_issue_title = "Snapshot title"
    url = f"/story-arcs/{ids['arc']}"
    page = await authenticated_client.get(url)
    assert page.status_code == 200
    assert "DC One Million" in page.text and "The Final Hour" in page.text
    assert "Snapshot series" in page.text and "Snapshot title" in page.text
    assert "#1000000AU" in page.text and "#1AU" in page.text
    async with sec_db.begin() as session:
        issue = await session.get(Issue, ids["million_issue"])
        issue.title = None
        assert (
            await session.get(IssueStoryArc, ids["million_membership"])
        ).source_issue_title == "Old title"
    page = await authenticated_client.get(url)
    assert "Untitled issue" in page.text and "Old title" not in page.text
    async with sec_db.begin() as session:
        member = await session.get(IssueStoryArc, ids["million_membership"])
        member.resolution_state = StoryArcResolutionState.AMBIGUOUS
    page = await authenticated_client.get(url)
    assert "Old series" in page.text and "Old title" in page.text


@pytest.mark.parametrize(
    "scenario", ["consensus", "mixed", "missing", "locked", "different", "alias"]
)
async def test_arc_publisher_uses_whole_arc_consensus_and_respects_protection(
    authenticated_client: AsyncClient, sec_db: async_sessionmaker[AsyncSession], scenario: str
) -> None:
    from pullbox.schemas.story_arc_editor import ArcEditorPatch
    from pullbox.services.story_arc_metadata_editor import arc_metadata_editor

    service = StoryArcService()
    async with sec_db.begin() as session:
        arc = await service.create(session, name="Consensus")
        aid = arc.id
        for index, name in enumerate(
            ("Marvel", "DC Comics" if scenario == "mixed" else "Marvel Comics"), 1
        ):
            owner = Publisher(name=name)
            session.add(owner)
            await session.flush()
            series = Series(
                title=f"Test {index}", sort_title=f"test {index}", publisher_id=owner.id
            )
            session.add(series)
            await session.flush()
            issue = Issue(series_id=series.id, issue_number=index, issue_number_text=str(index))
            session.add(issue)
            await session.flush()
            await service.add_membership(session, aid, issue_id=issue.id, sequence_number=index)
            if scenario == "alias" and index == 1:
                arc.publisher_id = owner.id
        if scenario == "missing":
            await service.add_membership(
                session, aid, issue_id=None, sequence_number=3, source_issue_number_text="3"
            )
        if scenario == "different":
            other = Publisher(name="Creator-Owned")
            session.add(other)
            await session.flush()
            arc.publisher_id = other.id
        if scenario == "locked":
            await arc_metadata_editor(
                session,
                aid,
                ArcEditorPatch(expected_revision=arc.revision, protection={"publisher": True}),
            )
    page = await authenticated_client.get(f"/story-arcs/{aid}?per_page=1")
    assert page.status_code == 200
    status = re.search(r'data-testid="story-arc-detail-status-row".*?</div>', page.text, re.S)[0]
    if scenario in ("consensus", "different"):
        assert "Series publisher: Marvel Comics" in status
    if scenario == "different":
        assert "Arc publisher: Creator-Owned" in status
    elif scenario in ("consensus", "alias"):
        assert "Marvel Comics" in status
        for view in ("list", "grid"):
            assert (
                "Marvel Comics"
                in (await authenticated_client.get(f"/story-arcs?view_mode={view}")).text
            )
    else:
        assert "Marvel" not in status
    async with sec_db() as session:
        arc = await session.get(StoryArc, aid)
        assert (arc.publisher_id is None) == (scenario not in ("different", "alias"))


async def _seed_placement_arc(
    factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> dict[str, int | str]:
    canonical = tmp_path / "library" / "DC One Million 1000000.cbz"
    canonical.parent.mkdir()
    canonical.write_bytes(b"canonical story arc issue")
    destination = canonical.parent / "StoryArcs"
    destination.mkdir()
    service = StoryArcService()
    async with factory() as session:
        root = LibraryRoot(name="Approved Comics", path=str(canonical.parent), enabled=True)
        series = Series(
            title="DC One Million",
            sort_title="dc one million",
            library_root=root,
        )
        issue = Issue(
            series=series,
            issue_number=1_000_000,
            issue_number_text="1000000",
            title="The Final Hour",
            status=IssueStatus.OWNED,
        )
        library_file = LibraryFile(
            issue=issue,
            library_root=root,
            file_path=str(canonical),
            file_name=canonical.name,
            file_size=canonical.stat().st_size,
            file_format=FileFormat.CBZ,
            file_modified_at=datetime.now(UTC),
            match_confidence=MatchConfidence.MANUAL,
        )
        session.add(library_file)
        await session.flush()
        arc = await service.create(
            session,
            name="DC One Million",
            monitored=True,
            search_missing=True,
            include_upcoming=True,
        )
        membership = await service.add_membership(
            session,
            arc.id,
            issue_id=issue.id,
            sequence_number=1,
            source_issue_number_text="1000000",
        )
        await session.commit()
        return {
            "arc": arc.id,
            "membership": membership.id,
            "root": root.id,
            "revision": arc.revision,
            "canonical": str(canonical),
            "destination": str(destination),
        }


@pytest.mark.parametrize("archived", [True, False])
async def test_delete_only_review_preserves_shared_issue_and_both_files(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    archived: bool,
) -> None:
    async with sec_db.begin() as session:
        await session.execute(text("PRAGMA foreign_keys=ON"))
    ids = await _seed_placement_arc(sec_db, tmp_path)
    canonical = Path(str(ids["canonical"]))
    copy = Path(str(ids["destination"])) / "001.cbz"
    copy.write_bytes(canonical.read_bytes())
    async with sec_db.begin() as session:
        arc = await session.get(StoryArc, ids["arc"])
        if archived:
            arc.lifecycle = StoryArcLifecycle.ARCHIVED
        file = (await session.scalars(select(LibraryFile))).one()
        issue_id, file_id = file.issue_id, file.id
        other = StoryArc(name="Another reading order")
        session.add(other)
        await session.flush()
        session.add(
            IssueStoryArc(
                story_arc_id=other.id,
                issue_id=issue_id,
                sequence_number=1,
                source_ordinal=1,
                resolution_state=StoryArcResolutionState.RESOLVED,
            )
        )
        other_id = other.id
        session.add(
            StoryArcPlacement(
                issue_story_arc_id=ids["membership"],
                library_file_id=file_id,
                library_root_id=ids["root"],
                placement_path=str(copy),
                mode=StoryArcPlacementMode.COPY,
                ownership=StoryArcPlacementOwnership.MANAGED,
                state=StoryArcPlacementState.CURRENT,
            )
        )
    url = f"/story-arcs/{ids['arc']}/delete"
    preview_response = await authenticated_client.get(url + "/preview")
    assert preview_response.status_code == 200
    preview = preview_response.json()
    assert (
        preview["entries"],
        preview["issues"],
        preview["series"],
        preview["files"],
        preview["shared_issues"],
        preview["placements"],
    ) == (1, 1, 1, 1, 1, 1)
    assert preview["token"] and not preview["blocker"]
    headers = _csrf_header_for(authenticated_client)
    assert (
        await authenticated_client.post(url, json={"token": preview["token"]})
    ).status_code == 403
    assert (
        await authenticated_client.post(
            url, headers=headers, json={"token": preview["token"], "delete_files": True}
        )
    ).status_code == 422
    async with sec_db.begin() as session:
        arc = await session.get(StoryArc, ids["arc"])
        arc.revision += 1
    stale = await authenticated_client.post(url, headers=headers, json={"token": preview["token"]})
    assert stale.status_code == 409
    token = (await authenticated_client.get(url + "/preview")).json()["token"]
    result = await authenticated_client.post(url, headers=headers, json={"token": token})
    assert result.status_code == 200 and result.json()["deleted"] is True
    assert (
        await authenticated_client.post(url, headers=headers, json={"token": token})
    ).status_code == 404
    async with sec_db() as session:
        assert await session.get(StoryArc, ids["arc"]) is None
        assert await session.get(StoryArc, other_id)
        member = (await session.scalars(select(IssueStoryArc))).one()
        assert member.story_arc_id == other_id and member.issue_id == issue_id
        assert await session.get(LibraryFile, file_id)
        assert (await session.get(Issue, issue_id)).status == IssueStatus.OWNED
    assert copy.read_bytes() == canonical.read_bytes() == b"canonical story arc issue"


async def test_delete_preview_pages_only_this_arcs_paths_and_marks_library_registrations(
    authenticated_client: AsyncClient, sec_db: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    ids = await _seed_placement_arc(sec_db, tmp_path)
    directory = Path(str(ids["destination"]))
    async with sec_db.begin() as session:
        other = StoryArc(name="Other arc")
        member = IssueStoryArc(story_arc=other, sequence_number=1, source_ordinal=1)
        session.add(member)
        await session.flush()
        for n in range(23):
            path = directory / f"{n:02d}.cbz"
            session.add(
                StoryArcPlacement(
                    issue_story_arc_id=member.id if n == 21 else ids["membership"],
                    library_root_id=ids["root"],
                    placement_path=str(path),
                    mode=StoryArcPlacementMode.COPY
                    if n == 0
                    else StoryArcPlacementMode.REFERENCE_ONLY,
                    ownership=StoryArcPlacementOwnership.MANAGED
                    if n == 0
                    else StoryArcPlacementOwnership.REFERENCED,
                )
            )
        session.add(
            LibraryFile(
                library_root_id=ids["root"],
                file_path=str(directory / "00.cbz"),
                file_name="00.cbz",
                file_size=1,
                file_modified_at=datetime.now(UTC),
                file_format=FileFormat.CBZ,
            )
        )
    url = f"/story-arcs/{ids['arc']}/delete"
    a = await authenticated_client.get(url + "/placements")
    assert a.status_code == 200 and "no-store" in a.headers["cache-control"].split(", ")
    first = a.json()
    assert len(first["items"]) == 20 and first["next_after"] == first["items"][-1]["id"]
    assert first["items"][0]["registered"] is True and first["items"][0]["mode"] == "copy"
    assert (
        first["items"][1]["registered"] is False and first["items"][1]["ownership"] == "referenced"
    )
    second = (
        await authenticated_client.get(url + f"/placements?after={first['next_after']}")
    ).json()
    assert [Path(p["path"]).name for p in second["items"]] == ["20.cbz", "22.cbz"]
    assert second["next_after"] is None
    preview = (await authenticated_client.get(url + "/preview")).json()
    assert (preview["managed_placements"], preview["referenced_placements"]) == (1, 21)
    assert not list(directory.iterdir())


async def test_delete_only_waits_for_arc_work_even_after_review(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    async with sec_db.begin() as session:
        await session.execute(text("PRAGMA foreign_keys=ON"))
    ids = await _seed_placement_arc(sec_db, tmp_path)
    url = f"/story-arcs/{ids['arc']}/delete"
    review = await authenticated_client.get(url + "/preview")
    assert review.status_code == 200
    await _seed_sync_work_summary(sec_db, ids)
    response = await authenticated_client.post(
        url, json={"token": review.json()["token"]}, headers=_csrf_header_for(authenticated_client)
    )
    assert response.status_code == 409
    blocked = (await authenticated_client.get(url + "/preview")).json()
    assert blocked["blocker"] and not blocked["token"]
    async with sec_db() as session:
        assert await session.get(StoryArc, ids["arc"])
        assert len((await session.scalars(select(StoryArcSyncWork))).all()) == 5


async def test_delete_refuses_to_leave_orphans_when_sqlite_cascades_are_off(
    authenticated_client: AsyncClient, sec_db: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    ids = await _seed_placement_arc(sec_db, tmp_path)
    url = f"/story-arcs/{ids['arc']}/delete"
    async with sec_db.begin() as session:
        await session.execute(text("PRAGMA foreign_keys=ON"))
    token = (await authenticated_client.get(url + "/preview")).json()["token"]
    async with sec_db.begin() as session:
        await session.execute(text("PRAGMA foreign_keys=OFF"))
    result = await authenticated_client.post(
        url, json={"token": token}, headers=_csrf_header_for(authenticated_client)
    )
    assert result.status_code == 409
    assert "foreign key" in result.json()["detail"]
    async with sec_db() as session:
        assert await session.get(StoryArc, ids["arc"])
        assert await session.get(IssueStoryArc, ids["membership"])


async def _seed_sync_work_summary(
    factory: async_sessionmaker[AsyncSession],
    ids: dict[str, int | str],
) -> None:
    async with factory() as session:
        library_file = (await session.scalars(select(LibraryFile))).one()
        arc = await session.get(StoryArc, int(ids["arc"]))
        assert arc is not None
        states = (
            StoryArcSyncWorkState.QUEUED,
            StoryArcSyncWorkState.RUNNING,
            StoryArcSyncWorkState.RETRY_WAIT,
            StoryArcSyncWorkState.FAILED,
            StoryArcSyncWorkState.COMPLETED,
        )
        for index, state in enumerate(states, start=1):
            session.add(
                StoryArcSyncWork(
                    issue_story_arc_id=int(ids["membership"]),
                    library_file_id=library_file.id,
                    desired_generation=f"ui-generation-{index}",
                    source_signature_hash=f"{index:064d}",
                    source_file_path=library_file.file_path,
                    source_file_size=library_file.file_size,
                    source_file_modified_at=library_file.file_modified_at,
                    story_arc_revision=arc.revision,
                    membership_sequence=1,
                    policy_schema_version=1,
                    state=state,
                )
            )
        await session.commit()


@pytest.mark.asyncio
class TestStoryArcManagementUI:
    """Verify normal-navigation Story Arc management behavior."""

    async def test_arc_registry_uses_sort_title_and_refreshes_filtered_metrics(
        self, authenticated_client: AsyncClient, sec_db: async_sessionmaker[AsyncSession]
    ) -> None:
        ids = await _seed_list_arcs(sec_db)
        async with sec_db.begin() as session:
            arc = await session.get(StoryArc, ids["brainiac"])
            assert arc is not None
            arc.sort_title = "A House"
        response = await authenticated_client.get(
            "/story-arcs?per_page=1&lifecycle=active", headers={"HX-Request": "true"}
        )
        assert 'id="story-arcs-registry-metrics" hx-swap-oob="outerHTML"' in response.text
        assert "House of Brainiac" in response.text and "Absolute Power" not in response.text
        assert "2 results" in response.text
        assert "1 issue needs attention" in response.text
        for view in ("list", "grid"):
            result = await authenticated_client.get(f"/story-arcs?view_mode={view}")
            assert f'href="/story-arcs/{ids["absolute"]}#story-arc-order-heading"' in result.text
            assert (
                f'href="/story-arcs/{ids["brainiac"]}#story-arc-order-heading"' not in result.text
            )

    async def test_list_is_searchable_filterable_paginated_and_in_normal_navigation(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
    ) -> None:
        ids = await _seed_list_arcs(sec_db)

        response = await authenticated_client.get(
            "/story-arcs",
            params={
                "q": "absolute",
                "lifecycle": "active",
                "monitored": "true",
                "page": 1,
                "per_page": 1,
            },
        )

        assert response.status_code == 200
        assert 'data-testid="story-arcs-page"' in response.text
        assert 'data-testid="sidebar-link-story-arcs"' in response.text
        assert 'data-nav-path="/story-arcs"' in response.text
        assert 'aria-current="page"' in response.text
        assert 'data-testid="story-arcs-search-input"' in response.text
        assert 'value="absolute"' in response.text
        assert 'data-testid="story-arcs-filter-form"' in response.text
        assert 'data-testid="story-arcs-registry-header"' in response.text
        assert 'data-testid="story-arcs-registry-title"' in response.text
        assert "STORY ARC <span>REGISTRY</span>" in response.text
        assert 'data-testid="story-arcs-add-link"' in response.text
        assert 'href="/story-arcs/add"' in response.text
        assert 'data-search-field-contract="baseline-v2"' in response.text
        assert 'data-dropdown-select-contract="v1"' in response.text
        assert 'data-testid="story-arcs-results-body"' in response.text
        assert 'data-testid="story-arcs-mission-control-table"' in response.text
        assert 'data-testid="story-arcs-footer-dock"' in response.text
        assert 'data-testid="story-arcs-create-form"' not in response.text
        assert 'data-testid="story-arc-catalog-search"' not in response.text
        assert f'data-story-arc-id="{ids["absolute"]}"' in response.text
        assert "Absolute Power" in response.text
        assert "House of Brainiac" not in response.text
        assert "Absolute Universe" not in response.text
        assert "Read 0/1" in response.text
        assert re.search(r'data-testid="story-arc-review-count"[^>]*>1<', response.text)
        assert "1 result" in response.text

        oversized = await authenticated_client.get("/story-arcs?per_page=101")
        assert oversized.status_code == 422

    async def test_registry_matches_series_owned_read_acquisition_review_and_action_contract(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        sec_user,
        tmp_path: Path,
    ) -> None:  # type: ignore[no-untyped-def]
        arc_id = await _seed_registry_metrics_arc(
            sec_db,
            user_id=sec_user.id,
            root_path=tmp_path,
        )

        response = await authenticated_client.get("/story-arcs?q=Registry")

        assert response.status_code == 200
        assert '<th class="c" style="width: 92px">Status</th>' in response.text
        assert '<th class="c" style="width: 78px">Owned</th>' in response.text
        assert '<th style="width: 220px">Acquisition</th>' in response.text
        assert "Needs Review" in response.text
        assert re.search(r'data-testid="story-arc-owned-count"[^>]*>1/3<', response.text)
        assert 'data-testid="story-arc-list-reading"' in response.text
        assert "Read 1/3" in response.text
        assert re.search(r'data-testid="story-arc-acquisition"[^>]*>33%<', response.text)
        assert re.search(r'data-testid="story-arc-review-count"[^>]*>2<', response.text)
        assert "1 ambiguous" in response.text
        assert "1 placement problem" in response.text
        assert f'action="/story-arcs/{arc_id}/search"' in response.text
        assert 'data-tip="Search missing"' in response.text
        assert f'href="/story-arcs/{arc_id}"' in response.text
        assert "DC Comics" in response.text

    async def test_registry_grid_view_persists_and_uses_story_arc_cover_contract(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        sec_user,
        tmp_path: Path,
    ) -> None:  # type: ignore[no-untyped-def]
        arc_id = await _seed_registry_metrics_arc(
            sec_db,
            user_id=sec_user.id,
            root_path=tmp_path,
        )

        response = await authenticated_client.get(
            "/story-arcs",
            params={
                "q": "Registry",
                "lifecycle": "",
                "monitored": "",
                "per_page": "25",
                "view_mode": "grid",
            },
        )

        assert response.status_code == 200
        assert response.cookies.get("story_arc_view") == "grid"
        assert 'data-testid="story-arcs-view-toggle"' in response.text
        assert 'data-testid="story-arcs-collector-wall-view"' in response.text
        assert 'data-testid="story-arcs-mission-control-view"' not in response.text
        assert f'data-story-arc-id="{arc_id}"' in response.text
        assert 'data-testid="story-arc-grid-card"' in response.text
        assert f'src="/api/v1/story-arcs/{arc_id}/cover?v=' in response.text
        assert 'data-testid="story-arc-grid-reading"' in response.text
        assert "Read 1/3" in response.text
        assert 'data-testid="story-arc-grid-review"' in response.text
        assert "Search" in response.text
        assert "Open" in response.text

        authenticated_client.cookies.set("story_arc_view", "grid")
        persisted = await authenticated_client.get("/story-arcs?q=Registry")
        assert 'data-testid="story-arcs-collector-wall-view"' in persisted.text

    async def test_detail_matches_series_hero_reading_order_and_footer_contract(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        sec_user,
        tmp_path: Path,
    ) -> None:  # type: ignore[no-untyped-def]
        arc_id = await _seed_registry_metrics_arc(
            sec_db,
            user_id=sec_user.id,
            root_path=tmp_path,
        )

        response = await authenticated_client.get(f"/story-arcs/{arc_id}")

        assert response.status_code == 200
        assert 'data-testid="story-arc-detail-page"' in response.text
        assert 'class="series-domain-page space-y-4"' in response.text
        assert 'hx-history="false"' in response.text
        assert '<main data-testid="story-arc-detail-page"' not in response.text
        assert 'data-testid="story-arc-detail-hero"' in response.text
        assert 'class="detail-hero-shell"' in response.text
        assert 'class="series-domain-hero-inner story-arc-detail-hero-inner"' in response.text
        assert 'data-testid="story-arc-detail-cover-frame"' in response.text
        assert f'src="/api/v1/story-arcs/{arc_id}/cover?v=' in response.text
        assert 'data-testid="story-arc-detail-title-link"' in response.text
        assert 'href="https://comicvine.gamespot.com/story-arc/4045-31/"' in response.text
        assert 'href="https://comicvine.example/story-arc/31"' not in response.text
        assert "DC Comics" in response.text
        assert "Monitored" in response.text
        assert 'data-testid="story-arc-detail-meta-grid"' in response.text
        assert "Source" in response.text
        assert "Comic Vine" in response.text
        assert "Arc files" in response.text
        assert 'data-testid="story-arc-arc-files-summary"' in response.text
        assert "No separate folder" in response.text
        assert "No file synchronization" in response.text
        assert 'data-testid="story-arc-detail-hero-actions-panel"' in response.text
        assert (
            'class="series-domain-actions-panel series-domain-actions-panel-wide"' in response.text
        )
        assert 'data-testid="story-arc-action-monitor-control"' in response.text
        assert 'data-testid="story-arc-action-search-form"' in response.text
        assert 'class="series-domain-action-form"' in response.text
        assert 'data-testid="story-arc-action-search"' in response.text
        assert 'data-testid="story-arc-action-provider-review"' in response.text
        assert 'data-testid="story-arc-action-archive"' in response.text
        assert 'data-testid="story-arc-detail-reading-order-section"' in response.text
        assert 'class="series-domain-section-card series-domain-issues-card"' in response.text
        assert 'data-testid="story-arc-reading-order-summary"' in response.text
        assert "3 total" in response.text
        assert "1 owned" in response.text
        assert "Read 1/3" in response.text
        assert "0 unread and available" in response.text
        assert "2 unavailable" in response.text
        assert "33% owned" in response.text
        assert ">1 chapter review</span>" in response.text
        assert ">1 file review</span>" in response.text
        assert re.search(r'id="story-arc-review-footer"[^>]*>\s*2\s*</strong>', response.text)
        assert 'data-testid="story-arc-reading-order-progress"' in response.text
        assert 'data-testid="story-arc-reading-order-table"' in response.text
        assert "Order" in response.text
        assert "Issue" in response.text
        assert "Reading" in response.text
        assert "Status" in response.text
        assert "Actions" in response.text
        assert 'data-status-kind="issue" data-status-value="owned"' in response.text
        assert 'data-status-kind="issue" data-status-value="wanted"' in response.text
        assert 'data-status-kind="match" data-status-value="ambiguous"' in response.text
        assert 'data-tip="Open issue"' in response.text
        assert "Open issue / manual search" not in response.text
        assert 'data-testid="story-arc-membership-review-toggle-' in response.text
        assert "Find an existing library issue" in response.text
        assert 'data-testid="story-arc-detail-footer-dock"' in response.text
        assert "acquisition" in response.text
        assert "33%" in response.text
        assert "owned" in response.text
        assert "1/3" in response.text
        assert "review" in response.text
        assert "Comic Vine" in response.text.split('data-testid="story-arc-detail-footer-dock"')[1]
        assert "31" in response.text
        assert 'data-testid="story-arc-edit-form"' not in response.text
        assert 'name="include_upcoming"' not in response.text
        assert 'name="search_missing"' not in response.text
        assert 'data-testid="story-arc-add-membership-form"' not in response.text
        assert 'data-testid="story-arc-remove-membership-' not in response.text

        input_css = Path("src/pullbox/ui/static/css/input.css").read_text(encoding="utf-8")
        assert ".series-domain-actions-panel-wide" in input_css
        assert "min-width: 18rem;" in input_css
        assert ".story-arc-detail-hero-inner" in input_css
        assert "grid-template-columns: 130px minmax(0, 1fr) minmax(18rem, 19rem);" in input_css
        assert ".series-domain-action-form" in input_css

    async def test_detail_batches_reader_state_queries_at_the_supported_limit(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async with sec_db() as session:
            arc = StoryArc(name="Large reading order", normalized_name="large reading order")
            series = Series(title="Batch Series", sort_title="batch series")
            session.add_all([arc, series])
            await session.flush()
            issues = [
                Issue(
                    series_id=series.id,
                    issue_number=index,
                    issue_number_text=str(index),
                    status=IssueStatus.WANTED,
                )
                for index in range(1, 52)
            ]
            session.add_all(issues)
            await session.flush()
            session.add_all(
                IssueStoryArc(
                    story_arc_id=arc.id,
                    issue_id=issue.id,
                    sequence_number=index,
                    source_ordinal=index,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                )
                for index, issue in enumerate(issues, start=1)
            )
            await session.commit()
            arc_id = arc.id

        original_loader = story_arc_presenters.load_visible_issue_states
        batch_sizes: list[int] = []

        async def _recording_loader(session, *, user_id: int, issue_ids: tuple[int, ...]):
            batch_sizes.append(len(issue_ids))
            return await original_loader(session, user_id=user_id, issue_ids=issue_ids)

        monkeypatch.setattr(story_arc_presenters, "load_visible_issue_states", _recording_loader)

        response = await authenticated_client.get(
            f"/story-arcs/{arc_id}",
            params={"per_page": 100},
        )

        assert response.status_code == 200
        assert batch_sizes == [50, 1]
        assert "51 total" in response.text

    async def test_manual_creation_is_hidden_and_unreachable_when_feature_flag_is_off(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            story_arc_routes,
            "get_settings",
            lambda: get_settings().model_copy(update={"story_arc_manual_create_enabled": False}),
            raising=False,
        )

        page = await authenticated_client.get("/story-arcs/add")

        assert page.status_code == 200
        assert 'data-testid="story-arc-add-page"' in page.text
        assert 'data-testid="story-arc-catalog-search"' in page.text
        assert 'data-testid="story-arcs-create-form"' not in page.text

        response = await authenticated_client.post(
            "/story-arcs",
            data={"name": "Hidden empty arc"},
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )

        assert response.status_code == 404
        async with sec_db() as session:
            assert (
                await session.scalar(select(StoryArc.id).where(StoryArc.name == "Hidden empty arc"))
                is None
            )

    @pytest.mark.parametrize(
        ("prefix", "expected_template"),
        [(False, "{OriginalFilename}"), (True, "{ReadingOrder:02d} - {OriginalFilename}")],
    )
    async def test_create_arc_selects_source_preserving_copy_policy(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        prefix: bool,
        expected_template: str,
    ) -> None:
        async with sec_db() as session:
            root = LibraryRoot(name="Arc library", path=str(tmp_path), enabled=True)
            session.add(root)
            await session.commit()
            root_id = root.id
        destination = tmp_path / "Story Arcs"
        destination.mkdir()
        saved = await authenticated_client.put(
            "/api/v1/config",
            json={
                "values": {
                    "story_arc_files_enabled": "true",
                    "story_arc_files_library_root_id": str(root_id),
                    "story_arc_files_destination": str(destination),
                    "story_arc_files_prefix_reading_order": str(prefix).lower(),
                }
            },
            headers=_csrf_header_for(authenticated_client),
        )
        assert saved.status_code == 200
        form = {"name": "New copy arc"}
        response = await authenticated_client.post(
            "/story-arcs",
            data=form,
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert response.status_code == 303
        async with sec_db() as session:
            arc = (
                await session.scalars(select(StoryArc).where(StoryArc.name == form["name"]))
            ).one()
            assert arc.target_library_root_id == root_id
            assert arc.policy_snapshot["mode"] == "copy"
            assert arc.policy_snapshot["file_template"] == expected_template
            assert arc.policy_snapshot["destination_root"] == str(destination)
            assert arc.sync_enabled is True
            assert (await session.scalars(select(StoryArcPlacement))).all() == []
        assert list(destination.iterdir()) == []

        page = await authenticated_client.get("/story-arcs/add")
        assert 'data-testid="story-arc-create-storage"' in page.text
        assert 'name="prefix_reading_order"' not in page.text
        assert 'name="filename_style"' not in page.text
        assert 'name="file_defaults_fingerprint"' in page.text
        assert "Original files stay in their series folders" in page.text

    async def test_unavailable_saved_default_destination_does_not_leave_an_arc(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        root_path = tmp_path / "library"
        root_path.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        async with sec_db() as session:
            root = LibraryRoot(name="Arc library", path=str(root_path), enabled=True)
            session.add(root)
            await session.commit()
            root_id = root.id
        saved = await authenticated_client.put(
            "/api/v1/config",
            json={
                "values": {
                    "story_arc_files_enabled": "true",
                    "story_arc_files_library_root_id": str(root_id),
                    "story_arc_files_destination": str(root_path),
                }
            },
            headers=_csrf_header_for(authenticated_client),
        )
        assert saved.status_code == 200
        root_path.rename(tmp_path / "offline")
        response = await authenticated_client.post(
            "/story-arcs",
            data={
                "name": "Invalid copy arc",
                "mode": "copy",
                "target_library_root_id": str(root_id),
                "destination_root": str(outside),
            },
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
        async with sec_db() as session:
            assert (
                await session.scalar(select(StoryArc.id).where(StoryArc.name == "Invalid copy arc"))
                is None
            )
        assert list(outside.iterdir()) == []

    async def test_create_empty_arc_commits_and_redirects_to_detail(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
    ) -> None:
        response = await authenticated_client.post(
            "/story-arcs",
            data={
                "name": "  Batman   Endgame ",
                "description": "Created from the management page",
                "monitored": "true",
                "search_missing": "true",
            },
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )

        assert response.status_code == 303
        assert response.headers["location"].startswith("/story-arcs/")
        async with sec_db() as session:
            arc = (
                await session.scalars(select(StoryArc).where(StoryArc.name == "Batman Endgame"))
            ).one()
            assert response.headers["location"] == f"/story-arcs/{arc.id}?notice=created"
            assert arc.description == "Created from the management page"
            assert arc.monitored is True
            assert arc.search_missing is True
            assert arc.revision == 1
            assert (
                await session.scalars(
                    select(IssueStoryArc).where(IssueStoryArc.story_arc_id == arc.id)
                )
            ).all() == []

    async def test_detail_is_bounded_exact_and_keyboard_accessible(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
    ) -> None:
        ids = await _seed_detail_arc(sec_db)

        response = await authenticated_client.get(f"/story-arcs/{ids['arc']}?page=1&per_page=2")

        assert response.status_code == 200
        assert 'data-testid="story-arc-detail-page"' in response.text
        assert 'data-testid="story-arc-detail-back-link"' in response.text
        assert 'data-testid="story-arc-detail-breadcrumbs"' in response.text
        assert "Back to story arcs" in response.text
        assert "All Story Arcs" in response.text
        assert "DC Numbering" in response.text
        assert 'data-exact-issue-number="1000000"' in response.text
        assert 'data-exact-issue-number="1AU"' in response.text
        assert f'data-membership-id="{ids["million_membership"]}"' in response.text
        assert f'data-membership-id="{ids["annual_membership"]}"' in response.text
        assert f'data-membership-id="{ids["fractional_membership"]}"' not in response.text
        assert "1e+06" not in response.text
        assert "DC One Million" in response.text
        assert "The Final Hour" in response.text
        assert 'data-status-kind="issue" data-status-value="owned"' in response.text
        assert ">\n  Owned\n</span>" in response.text
        assert 'data-resolution-state="resolved"' in response.text
        assert 'data-resolution-state="missing"' in response.text
        assert 'role="status" aria-live="polite"' in response.text
        assert 'aria-label="Move issue 1000000 down"' in response.text
        assert 'aria-label="Move issue 1AU up"' in response.text
        assert 'aria-label="Move issue 1AU down"' in response.text
        assert 'data-testid="story-arc-edit-form"' not in response.text
        assert '<label for="story-arc-name"' not in response.text
        assert '<label for="story-arc-description"' not in response.text
        assert 'aria-label="Toggle monitoring for this Story Arc"' in response.text
        assert 'data-testid="story-arc-add-membership-form"' in response.text
        assert '<label for="story-arc-add-issue-id"' in response.text
        assert '<label for="story-arc-add-exact-number"' in response.text
        assert 'data-testid="story-arc-local-issue-search-' in response.text
        assert '<label for="story-arc-resolve-issue-' not in response.text
        assert 'data-testid="story-arc-remove-membership-' in response.text
        assert "Canonical issues stay in your library." in response.text
        assert "Canonical files stay in their current folders." in response.text
        assert "Monitoring and automation will be disabled." in response.text
        assert "pbConfirm" in response.text
        assert (
            f"/issues/{ids['million_issue']}?source=story-arc&amp;story_arc_id={ids['arc']}"
            "&amp;story_arc_page=1&amp;story_arc_per_page=2"
        ) in response.text

        issue_from_arc = await authenticated_client.get(
            f"/issues/{ids['million_issue']}",
            params={
                "source": "story-arc",
                "story_arc_id": ids["arc"],
                "story_arc_page": 1,
                "story_arc_per_page": 2,
            },
        )
        assert issue_from_arc.status_code == 200
        assert 'data-testid="issue-detail-back-link"' in issue_from_arc.text
        assert 'data-testid="issue-detail-breadcrumbs"' in issue_from_arc.text
        assert 'data-breadcrumb-origin="story-arc"' in issue_from_arc.text
        assert "Back to story arc" in issue_from_arc.text
        assert "All Story Arcs" in issue_from_arc.text
        assert f'href="/story-arcs/{ids["arc"]}?page=1&amp;per_page=2"' in issue_from_arc.text
        assert "DC Numbering" in issue_from_arc.text

        invalid_arc_origin = await authenticated_client.get(
            f"/issues/{ids['million_issue']}",
            params={"source": "story-arc", "story_arc_id": ids["arc"] + 10_000},
        )
        assert invalid_arc_origin.status_code == 200
        assert 'data-breadcrumb-origin="series"' in invalid_arc_origin.text
        assert "Back to series" in invalid_arc_origin.text
        assert "All Story Arcs" not in invalid_arc_origin.text

        second_page = await authenticated_client.get(f"/story-arcs/{ids['arc']}?page=2&per_page=2")
        assert second_page.status_code == 200
        assert f'src="/api/v1/issues/{ids["million_issue"]}/cover"' in second_page.text
        assert 'data-exact-issue-number="0.5"' in second_page.text
        assert f'data-membership-id="{ids["fractional_membership"]}"' in second_page.text
        assert f'data-membership-id="{ids["million_membership"]}"' not in second_page.text
        assert f'data-membership-id="{ids["annual_membership"]}"' not in second_page.text

    async def test_missing_entry_searches_bounded_local_issues_and_prefills_add_series(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
    ) -> None:
        ids = await _seed_detail_arc(sec_db)
        async with sec_db() as session:
            membership = await session.get(IssueStoryArc, ids["annual_membership"])
            assert membership is not None
            membership.source_series_name = "Batman Annual"
            membership.source_issue_title = "Annual Resolution Target"
            await session.commit()

        detail = await authenticated_client.get(f"/story-arcs/{ids['arc']}")

        assert detail.status_code == 200
        assert (
            f'data-testid="story-arc-local-issue-search-{ids["annual_membership"]}"' in detail.text
        )
        assert 'value="Batman Annual"' in detail.text
        assert 'href="/series/add?q=Batman+Annual"' in detail.text

        search = await authenticated_client.get(
            (f"/story-arcs/{ids['arc']}/memberships/{ids['annual_membership']}/local-issues"),
            params={"q": "Annual", "return_page": 1, "return_per_page": 25},
        )

        assert search.status_code == 200
        assert 'data-testid="story-arc-local-issue-results"' in search.text
        assert f'data-local-issue-id="{ids["annual_issue"]}"' in search.text
        assert "Batman Annual" in search.text
        assert "Annual Resolution Target" in search.text
        assert f'value="{ids["annual_issue"]}"' in search.text
        assert f'data-local-issue-id="{ids["million_issue"]}"' not in search.text
        assert "Showing 1 local match" in search.text

        oversized = await authenticated_client.get(
            (f"/story-arcs/{ids['arc']}/memberships/{ids['annual_membership']}/local-issues"),
            params={"q": "a" * 501},
        )
        assert oversized.status_code == 422

    async def test_detail_exposes_accessible_logical_and_separate_folder_policy_contract(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
    ) -> None:
        ids = await _seed_detail_arc(sec_db)

        response = await authenticated_client.get(f"/story-arcs/{ids['arc']}")

        assert response.status_code == 200
        assert 'data-testid="story-arc-placement-policy"' not in response.text
        assert 'data-testid="story-arc-placement-policy-form"' not in response.text
        assert "No separate folder" in response.text
        assert 'href="/settings?tab=media#story-arc-files"' in response.text
        assert 'data-testid="story-arc-placement-preview"' not in response.text
        assert 'data-testid="story-arc-placement-state"' not in response.text
        assert 'data-exact-issue-number="1000000"' in response.text
        async with sec_db() as session:
            context = await story_arc_presenters.load_story_arc_placement_context(
                session, story_arc_id=ids["arc"], page=999
            )
        assert context.page == 1
        assert all(item.classification == "logical_only" for item in context.preview.items)

        oversized_page = await authenticated_client.get(
            f"/story-arcs/{ids['arc']}?placement_page=999"
        )
        assert oversized_page.status_code == 200
        assert 'data-testid="story-arc-placement-preview"' not in oversized_page.text

    async def test_policy_preview_is_write_free_then_save_freezes_complete_policy(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        ids = await _seed_placement_arc(sec_db, tmp_path)
        form = _copy_policy_form(ids)

        preview = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placement-policy/preview",
            data=form,
            headers=_csrf_header_for(authenticated_client),
        )

        assert preview.status_code == 200, preview.text
        assert 'data-testid="story-arc-placement-preview-only"' in preview.text
        assert "Preview only — no policy or files were changed." in preview.text
        assert "Copy" in preview.text
        assert str(ids["destination"]) in preview.text
        assert 'data-classification="will_materialize"' in preview.text
        assert "001 - DC One Million 1000000 - The Final Hour.cbz" in preview.text
        assert "Copy" in preview.text
        assert "Managed" in preview.text
        assert "25 bytes" in preview.text

        async with sec_db() as session:
            arc = await session.get(StoryArc, int(ids["arc"]))
            assert arc is not None
            assert arc.revision == int(ids["revision"])
            assert arc.policy_schema_version is None
            assert arc.policy_snapshot == {}
            assert (await session.scalars(select(StoryArcPlacement))).all() == []

        saved = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placement-policy",
            data=form,
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert saved.headers["location"].endswith("?notice=placement-policy-updated")

        async with sec_db() as session:
            arc = await session.get(StoryArc, int(ids["arc"]))
            assert arc is not None
            assert arc.revision == int(ids["revision"]) + 1
            assert arc.sync_enabled is True
            assert arc.policy_snapshot == {
                "schema_version": 1,
                "mode": "copy",
                "target_library_root_id": int(ids["root"]),
                "destination_root": str(ids["destination"]),
                "folder_template": "{StoryArc}",
                "file_template": (
                    "{ReadingOrder:03d} - {Series} {IssueNumber}{IssueTitleOptional}"
                ),
                "symlink_style": None,
                "synchronize": True,
            }

        detail = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
        assert detail.status_code == 200
        assert "Copied to arc folder" in detail.text
        assert "Synchronized" in detail.text
        assert 'data-testid="story-arc-placement-policy-form"' not in detail.text
        assert str(ids["destination"]) in detail.text
        assert "Defaults for new arcs" in detail.text

    @pytest.mark.parametrize("trash_enabled", [True, False])
    async def test_managed_placement_actions_keep_working_without_diagnostic_cards(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        trash_enabled: bool,
    ) -> None:
        ids = await _seed_placement_arc(sec_db, tmp_path)
        placement_service = StoryArcPlacementSyncService()
        async with sec_db() as session:
            await placement_service.update_policy(
                session,
                int(ids["arc"]),
                expected_revision=int(ids["revision"]),
                proposal=StoryArcPlacementPolicyInput(
                    mode=StoryArcPlacementPolicyMode.COPY,
                    target_library_root_id=int(ids["root"]),
                    destination_root=str(ids["destination"]),
                    synchronize=True,
                ),
            )

        before = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
        assert before.status_code == 200
        assert 'data-testid="story-arc-placement-preview"' not in before.text
        async with sec_db() as session:
            preview = await placement_service.preview_arc(
                session, int(ids["arc"]), limit=10, offset=0
            )
        assert preview.items[0].classification == "will_materialize"

        synced = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/memberships/{ids['membership']}/placement-sync",
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert synced.status_code == 303
        assert synced.headers["location"].endswith("?notice=placement-synchronized")

        async with sec_db() as session:
            placement = (await session.scalars(select(StoryArcPlacement))).one()
            placement_id = placement.id
            target = Path(placement.placement_path)
        assert target.read_bytes() == Path(str(ids["canonical"])).read_bytes()

        current = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
        assert current.status_code == 200
        assert 'data-testid="story-arc-placement-state"' not in current.text
        async with sec_db() as session:
            preview = await placement_service.preview_arc(
                session, int(ids["arc"]), limit=10, offset=0
            )
        assert preview.items[0].classification == "managed_current"

        target.write_bytes(b"user replacement")
        drifted = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
        assert drifted.status_code == 200
        async with sec_db() as session:
            preview = await placement_service.preview_arc(
                session, int(ids["arc"]), limit=10, offset=0
            )
        assert preview.items[0].classification == "managed_drifted"
        assert f'data-testid="story-arc-placement-repair-{placement_id}"' not in drifted.text
        assert target.read_bytes() == b"user replacement"

        target.unlink()
        missing = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
        assert missing.status_code == 200
        async with sec_db() as session:
            preview = await placement_service.preview_arc(
                session, int(ids["arc"]), limit=10, offset=0
            )
        assert preview.items[0].classification == "managed_missing"
        assert 'data-testid="story-arc-placement-preview"' not in missing.text

        repaired = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placements/{placement_id}/repair",
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert repaired.status_code == 303
        assert repaired.headers["location"].endswith("?notice=placement-repaired")
        assert target.read_bytes() == Path(str(ids["canonical"])).read_bytes()

        removable = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
        assert removable.status_code == 200
        assert 'data-testid="story-arc-placement-state"' not in removable.text

        unconfirmed = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placements/{placement_id}/remove",
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert unconfirmed.status_code == 303
        assert unconfirmed.headers["location"].endswith("?error=placement")
        assert target.exists()

        stale = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placements/{placement_id}/remove",
            data={"confirm_managed_artifact_removal": "true", "expected_trash_enabled": "true"},
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert stale.headers["location"].endswith("?error=placement-trash-changed")
        assert target.exists()

        trash = tmp_path / "trash"
        if trash_enabled:
            async with sec_db.begin() as session:
                await session.merge(
                    SystemConfig(key="utility_trash_folder", value=str(trash), value_type="string")
                )
            unavailable = await authenticated_client.post(
                f"/story-arcs/{ids['arc']}/placements/{placement_id}/remove",
                data={"confirm_managed_artifact_removal": "true", "expected_trash_enabled": "true"},
                headers=_csrf_header_for(authenticated_client),
                follow_redirects=False,
            )
            assert unavailable.headers["location"].endswith("?error=placement-trash")
            assert target.exists()
            trash.mkdir()
        preview = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placement-policy/preview",
            data={
                "mode": "copy",
                "expected_revision": 1,
                "target_library_root_id": ids["root"],
                "destination_root": str(ids["destination"]),
            },
            headers=_csrf_header_for(authenticated_client),
        )
        assert preview.status_code == 200
        if trash_enabled:
            assert "The arc copy or link will go to Trash." in preview.text
            assert "Retry removal" in preview.text
            assert "confirmText: 'Move to Trash'" in preview.text
        else:
            assert "Trash is off. The arc copy or link will be permanently removed." in preview.text
            assert "confirmText: 'Remove arc file'" in preview.text
        removed = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placements/{placement_id}/remove",
            data={"confirm_managed_artifact_removal": "true"},
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert removed.status_code == 303
        if trash_enabled:
            assert removed.headers["location"].endswith("?notice=placement-trashed")
            assert next(trash.rglob(target.name)).read_bytes() == b"canonical story arc issue"
        else:
            assert removed.headers["location"].endswith("?notice=placement-managed-removed")
        assert not target.exists()
        assert Path(str(ids["canonical"])).read_bytes() == b"canonical story arc issue"
        async with sec_db() as session:
            assert await session.get(StoryArcPlacement, placement_id) is None

    async def test_representation_only_symlink_drift_has_no_repair_action(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        ids = await _seed_placement_arc(sec_db, tmp_path)
        placement_service = StoryArcPlacementSyncService()
        async with sec_db() as session:
            await placement_service.update_policy(
                session,
                int(ids["arc"]),
                expected_revision=int(ids["revision"]),
                proposal=StoryArcPlacementPolicyInput(
                    mode=StoryArcPlacementPolicyMode.SYMLINK,
                    target_library_root_id=int(ids["root"]),
                    destination_root=str(ids["destination"]),
                    symlink_style=StoryArcSymlinkStyle.RELATIVE,
                    synchronize=True,
                ),
            )
            synchronized = await placement_service.sync_membership(
                session,
                int(ids["arc"]),
                int(ids["membership"]),
            )
        assert synchronized.placement is not None
        target = Path(synchronized.placement.placement_path)
        target.unlink()
        target.symlink_to(Path(str(ids["canonical"])))
        assert target.readlink().is_absolute()

        response = await authenticated_client.get(f"/story-arcs/{ids['arc']}")

        assert response.status_code == 200
        async with sec_db() as session:
            preview = await placement_service.preview_arc(
                session, int(ids["arc"]), limit=10, offset=0
            )
        assert preview.items[0].classification == "managed_drifted"
        assert preview.items[0].inspection_code == "representation_changed"
        assert (
            f'data-testid="story-arc-placement-repair-{synchronized.placement.id}"'
            not in response.text
        )
        assert 'data-testid="story-arc-placement-preview"' not in response.text

    async def test_blocked_managed_removal_disables_durable_actions_and_explains_safety(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        ids = await _seed_placement_arc(sec_db, tmp_path)
        placement_service = StoryArcPlacementSyncService()
        async with sec_db() as session:
            await placement_service.update_policy(
                session,
                int(ids["arc"]),
                expected_revision=int(ids["revision"]),
                proposal=StoryArcPlacementPolicyInput(
                    mode=StoryArcPlacementPolicyMode.COPY,
                    target_library_root_id=int(ids["root"]),
                    destination_root=str(ids["destination"]),
                    synchronize=True,
                ),
            )
            synchronized = await placement_service.sync_membership(
                session,
                int(ids["arc"]),
                int(ids["membership"]),
            )
        assert synchronized.placement is not None
        target = Path(synchronized.placement.placement_path)
        target.write_bytes(b"user replacement")

        blocked = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placements/{synchronized.placement.id}/remove",
            data={"confirm_managed_artifact_removal": "true"},
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert blocked.status_code == 303
        assert blocked.headers["location"].endswith("?error=placement")

        response = await authenticated_client.get(f"/story-arcs/{ids['arc']}")

        assert response.status_code == 200
        assert 'data-testid="story-arc-placement-state"' not in response.text
        async with sec_db() as session:
            context = await story_arc_presenters.load_story_arc_placement_context(
                session, story_arc_id=int(ids["arc"]), page=1
            )
        placement_view = context.placements.items[0]
        assert placement_view.state == "drifted"
        assert (
            "no longer matches its recorded ownership evidence"
            in placement_view.safety_block_reason
        )
        assert not placement_view.can_remove
        assert (
            f'data-testid="story-arc-placement-retry-{synchronized.placement.id}"'
            not in response.text
        )
        assert (
            f'data-testid="story-arc-placement-remove-{synchronized.placement.id}"'
            not in response.text
        )
        assert target.read_bytes() == b"user replacement"
        assert Path(str(ids["canonical"])).read_bytes() == b"canonical story arc issue"

    async def test_untracked_identical_adoption_and_forget_preserve_user_artifact(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        ids = await _seed_placement_arc(sec_db, tmp_path)
        placement_service = StoryArcPlacementSyncService()
        async with sec_db() as session:
            await placement_service.update_policy(
                session,
                int(ids["arc"]),
                expected_revision=int(ids["revision"]),
                proposal=StoryArcPlacementPolicyInput(
                    mode=StoryArcPlacementPolicyMode.COPY,
                    target_library_root_id=int(ids["root"]),
                    destination_root=str(ids["destination"]),
                    synchronize=True,
                ),
            )
        async with sec_db() as session:
            preview = await placement_service.preview_arc(
                session,
                int(ids["arc"]),
                limit=1,
                offset=0,
            )
        target = Path(preview.items[0].target_path or "")
        target.parent.mkdir(parents=True)
        target.write_bytes(Path(str(ids["canonical"])).read_bytes())

        untracked = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
        assert untracked.status_code == 200
        assert 'data-testid="story-arc-placement-preview"' not in untracked.text
        async with sec_db() as session:
            preview = await placement_service.preview_arc(
                session, int(ids["arc"]), limit=10, offset=0
            )
        assert preview.items[0].classification == "untracked_identical"

        async def preview_actions() -> str:
            response = await authenticated_client.post(
                f"/story-arcs/{ids['arc']}/placement-policy/preview",
                data={
                    "mode": "copy",
                    "expected_revision": ids["revision"],
                    "target_library_root_id": ids["root"],
                    "destination_root": ids["destination"],
                },
                headers=_csrf_header_for(authenticated_client),
            )
            assert response.status_code == 200
            return response.text

        assert "confirmText: 'Reference artifact'" in await preview_actions()

        adopted = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/memberships/{ids['membership']}/placement-sync",
            data={"adopt_identical_existing": "true"},
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert adopted.status_code == 303
        async with sec_db() as session:
            placement = (await session.scalars(select(StoryArcPlacement))).one()
            placement_id = placement.id
            assert placement.ownership is StoryArcPlacementOwnership.REFERENCED

        referenced = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
        assert referenced.status_code == 200
        assert 'data-testid="story-arc-placement-state"' not in referenced.text
        async with sec_db() as session:
            preview = await placement_service.preview_arc(
                session, int(ids["arc"]), limit=10, offset=0
            )
        assert preview.items[0].classification == "referenced_current"
        assert "confirmText: 'Forget reference'" in await preview_actions()

        forgotten = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/placements/{placement_id}/remove",
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert forgotten.status_code == 303
        assert forgotten.headers["location"].endswith("?notice=placement-reference-forgotten")
        assert target.read_bytes() == Path(str(ids["canonical"])).read_bytes()
        async with sec_db() as session:
            assert await session.get(StoryArcPlacement, placement_id) is None

    async def test_durable_sync_work_survives_removing_the_diagnostic_cards(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        ids = await _seed_placement_arc(sec_db, tmp_path)
        await _seed_sync_work_summary(sec_db, ids)

        response = await authenticated_client.get(f"/story-arcs/{ids['arc']}")

        assert response.status_code == 200
        assert 'data-testid="story-arc-sync-work-summary"' not in response.text
        async with sec_db() as session:
            summary = await _load_sync_work_summary(session, story_arc_id=int(ids["arc"]))
        assert (
            summary.queued,
            summary.running,
            summary.retry_wait,
            summary.failed,
            summary.completed,
            summary.cancelled,
        ) == (1, 1, 1, 1, 1, 0)

    async def test_sync_work_summary_query_cardinality_is_constant_for_large_history(
        self,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
    ) -> None:
        ids = await _seed_placement_arc(sec_db, tmp_path)
        async with sec_db() as session:
            library_file = (await session.scalars(select(LibraryFile))).one()
            arc = await session.get(StoryArc, int(ids["arc"]))
            assert arc is not None
            states = tuple(StoryArcSyncWorkState)
            session.add_all(
                [
                    StoryArcSyncWork(
                        issue_story_arc_id=int(ids["membership"]),
                        library_file_id=library_file.id,
                        desired_generation=f"history-{index}",
                        source_signature_hash=f"{index:064x}",
                        source_file_path=library_file.file_path,
                        source_file_size=library_file.file_size,
                        source_file_modified_at=library_file.file_modified_at,
                        story_arc_revision=arc.revision,
                        membership_sequence=1,
                        policy_schema_version=1,
                        state=states[index % len(states)],
                    )
                    for index in range(250)
                ]
            )
            await session.commit()

        selects: list[str] = []

        def record_select(
            _conn: object,
            _cursor: object,
            statement: str,
            _parameters: object,
            _context: object,
            _executemany: bool,
        ) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                selects.append(statement)

        async_engine = sec_db.kw["bind"]
        event.listen(async_engine.sync_engine, "before_cursor_execute", record_select)
        try:
            async with sec_db() as session:
                summary = await _load_sync_work_summary(
                    session,
                    story_arc_id=int(ids["arc"]),
                )
        finally:
            event.remove(async_engine.sync_engine, "before_cursor_execute", record_select)

        assert summary.total == 250
        assert len(selects) == 1

    async def test_monitor_and_add_unresolved_entry_preserve_metadata(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
    ) -> None:
        ids = await _seed_detail_arc(sec_db)
        async with sec_db() as session:
            original = await session.get(StoryArc, ids["arc"])
            revision = original.revision
            metadata = (original.name, original.description)

        edited = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/monitor",
            data={
                "expected_revision": revision,
                "name": "DC Numbering Updated",
                "description": "Updated metadata",
                "monitored": "true",
            },
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert edited.status_code == 303
        assert edited.headers["location"].endswith("?notice=updated")

        added = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/memberships",
            data={
                "sequence_number": 4,
                "issue_id": "",
                "source_issue_number_text": "2AU",
            },
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert added.status_code == 303
        assert added.headers["location"].endswith("?notice=membership-added")

        async with sec_db() as session:
            arc = await session.get(StoryArc, ids["arc"])
            assert arc is not None
            assert (arc.name, arc.description) == metadata
            assert arc.monitored is True
            exact_values = list(
                await session.scalars(
                    select(IssueStoryArc.source_issue_number_text)
                    .where(IssueStoryArc.story_arc_id == arc.id)
                    .order_by(IssueStoryArc.sequence_number)
                )
            )
            assert exact_values == ["1000000", "1AU", "0.5", "2AU"]

    async def test_move_resolve_remove_and_archive_preserve_canonical_issue_and_file(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
    ) -> None:
        ids = await _seed_detail_arc(sec_db)

        async with sec_db() as session:
            arc = await session.get(StoryArc, ids["arc"])
            assert arc is not None
            revision = arc.revision
        moved = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/memberships/{ids['million_membership']}/move",
            data={"direction": "down", "expected_revision": revision},
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert moved.status_code == 303
        assert moved.headers["location"].endswith("?notice=moved-down")

        resolved = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/memberships/{ids['annual_membership']}/resolve",
            data={"issue_id": ids["annual_issue"]},
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert resolved.status_code == 303
        assert resolved.headers["location"].endswith("?notice=resolved")

        removed = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/memberships/{ids['annual_membership']}/remove",
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert removed.status_code == 303
        assert removed.headers["location"].endswith("?notice=membership-removed")

        async with sec_db() as session:
            ordered_ids = list(
                await session.scalars(
                    select(IssueStoryArc.id)
                    .where(IssueStoryArc.story_arc_id == ids["arc"])
                    .order_by(
                        IssueStoryArc.sequence_number,
                        IssueStoryArc.source_ordinal,
                        IssueStoryArc.id,
                    )
                )
            )
            assert ordered_ids == [
                ids["million_membership"],
                ids["fractional_membership"],
            ]
            assert await session.get(Issue, ids["annual_issue"]) is not None
            arc = await session.get(StoryArc, ids["arc"])
            assert arc is not None
            revision = arc.revision

        archived = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/archive",
            data={"expected_revision": revision},
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert archived.status_code == 303
        assert archived.headers["location"].endswith("?notice=archived")

        async with sec_db() as session:
            arc = await session.get(StoryArc, ids["arc"])
            assert arc is not None
            assert arc.lifecycle == StoryArcLifecycle.ARCHIVED
            assert await session.get(Issue, ids["million_issue"]) is not None
            assert await session.get(Issue, ids["annual_issue"]) is not None
            assert await session.get(IssueStoryArc, ids["million_membership"]) is not None
            library_file = await session.scalar(
                select(LibraryFile).where(LibraryFile.issue_id == ids["million_issue"])
            )
            assert library_file is not None
            assert library_file.file_path == "/tmp/story-arc-ui/DC One Million 1000000.cbz"

    @pytest.mark.parametrize("interrupted", [False, True])
    async def test_managed_move_renames_only_arc_placements_and_keeps_recovery(
        self,
        authenticated_client: AsyncClient,
        sec_db: async_sessionmaker[AsyncSession],
        tmp_path: Path,
        interrupted: bool,
    ) -> None:
        ids = await _seed_placement_arc(sec_db, tmp_path)
        second_canonical = tmp_path / "library" / "DC One Million 2.cbz"
        second_canonical.write_bytes(b"second canonical story arc issue")
        async with sec_db() as session:
            root = await session.get(LibraryRoot, int(ids["root"]))
            series = await session.scalar(select(Series).limit(1))
            assert root is not None and series is not None
            second_issue = Issue(
                series=series,
                issue_number=2,
                issue_number_text="2",
                title="The Second Hour",
                status=IssueStatus.OWNED,
            )
            session.add(
                LibraryFile(
                    issue=second_issue,
                    library_root=root,
                    file_path=str(second_canonical),
                    file_name=second_canonical.name,
                    file_size=second_canonical.stat().st_size,
                    file_format=FileFormat.CBZ,
                    file_modified_at=datetime.now(UTC),
                    match_confidence=MatchConfidence.MANUAL,
                )
            )
            await session.flush()
            second_membership = await StoryArcService().add_membership(
                session,
                int(ids["arc"]),
                issue_id=second_issue.id,
                sequence_number=2,
                source_issue_number_text="2",
            )
            await session.commit()
            arc = await session.get(StoryArc, int(ids["arc"]))
            assert arc is not None
            policy_revision = arc.revision

        placement_service = StoryArcPlacementSyncService()
        async with sec_db() as session:
            policy = await placement_service.update_policy(
                session,
                int(ids["arc"]),
                expected_revision=policy_revision,
                proposal=StoryArcPlacementPolicyInput(
                    mode=StoryArcPlacementPolicyMode.COPY,
                    target_library_root_id=int(ids["root"]),
                    destination_root=str(ids["destination"]),
                    folder_template="{StoryArc}",
                    file_template="{ReadingOrder:03d} - {Series} {IssueNumber}",
                    synchronize=True,
                ),
            )
            first_sync = await placement_service.sync_membership(
                session,
                int(ids["arc"]),
                int(ids["membership"]),
            )
            second_sync = await placement_service.sync_membership(
                session,
                int(ids["arc"]),
                second_membership.id,
            )
        assert first_sync.placement is not None
        assert second_sync.placement is not None
        old_targets = (
            Path(first_sync.placement.placement_path),
            Path(second_sync.placement.placement_path),
        )

        async with sec_db() as session:
            preview = await StoryArcManagedReorderService().preview_adjacent_move(
                session,
                int(ids["arc"]),
                int(ids["membership"]),
                direction="down",
                expected_revision=policy.revision,
            )
        preview_token = preview.preview_token
        assert preview.managed_rename_count == 2
        new_targets = tuple(
            Path(str(item.new_path)) for item in preview.items if item.action == "rename"
        )
        assert len(new_targets) == 2
        assert [path.read_bytes() for path in old_targets] == [
            b"canonical story arc issue",
            b"second canonical story arc issue",
        ]

        move_data = {"direction": "down", "expected_revision": policy.revision}
        if interrupted:
            # Simulate request/process loss immediately after the durable prepare
            # commit.  A normal fresh detail GET must rediscover the operation and
            # mint a usable recovery confirmation without the browser-held token.
            preparing_service = StoryArcManagedReorderService()
            async with sec_db() as session:
                await preparing_service._verify_and_prepare(
                    session,
                    preparing_service._decode_plan(preview_token),
                )
            recovered_page = await authenticated_client.get(f"/story-arcs/{ids['arc']}")
            assert recovered_page.status_code == 200
            assert "Reorder recovery" in recovered_page.text
            assert "interrupted request" in recovered_page.text
            assert "Retry recovery" in recovered_page.text
            recovered_token_match = re.search(
                r'name="preview_token" value="([^"]+)"',
                recovered_page.text,
            )
            assert recovered_token_match is not None
            preview_token = recovered_token_match.group(1)

            move_data["preview_token"] = preview_token

        confirmed = await authenticated_client.post(
            f"/story-arcs/{ids['arc']}/memberships/{ids['membership']}/move",
            data=move_data,
            headers=_csrf_header_for(authenticated_client),
            follow_redirects=False,
        )
        assert confirmed.status_code == 303
        assert confirmed.headers["location"].endswith("?notice=moved-down")
        assert [path.read_bytes() for path in new_targets] == [
            b"canonical story arc issue",
            b"second canonical story arc issue",
        ]
        assert not any(path.exists() for path in old_targets)
        assert Path(str(ids["canonical"])).read_bytes() == b"canonical story arc issue"
        assert second_canonical.read_bytes() == b"second canonical story arc issue"
        assert not list(Path(str(ids["destination"])).rglob(".pullbox-story-arc-reorder-*"))

        async with sec_db() as session:
            ordered_ids = list(
                await session.scalars(
                    select(IssueStoryArc.id)
                    .where(IssueStoryArc.story_arc_id == int(ids["arc"]))
                    .order_by(
                        IssueStoryArc.sequence_number,
                        IssueStoryArc.source_ordinal,
                        IssueStoryArc.id,
                    )
                )
            )
            assert ordered_ids == [second_membership.id, int(ids["membership"])]
            placements = list((await session.scalars(select(StoryArcPlacement))).all())
            assert {row.placement_path for row in placements} == {str(path) for path in new_targets}
