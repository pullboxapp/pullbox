"""Daily cleanup and the operator views must agree about retained work."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from pullbox.models.blocklist import BlocklistEntry, BlocklistReason
from pullbox.models.config import SystemConfig
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.blocklist_service import BlocklistService
from pullbox.services.intervention_policy import InterventionConflictError
from pullbox.services.intervention_service import InterventionService
from pullbox.tasks.blocklist_task import cleanup_expired_blocklist
from pullbox.tasks.intervention_task import _run_expiry
from pullbox.ui.blocklist_routes import load_blocklist_context
from pullbox.ui.intervention_context_loaders import load_intervention_context
from tests.integration.metadata_identity.test_intervention_decisions import review
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare


async def test_expiry_only_closes_ordinary_reviews(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        s.add(SystemConfig(key="search_intervention_expiry_days", value="3"))
        recoveries = [
            review(issue, kind, source_kind=kind, failure_class="user_action")
            for kind in ("dc", "client_file", "direct")
        ] + [
            review(issue, code, source_kind="direct", failure_code=code)
            for code in (
                "direct_file_identity",
                "direct_metadata_review_required",
                "artifact_resource_safety_review",
                "direct_pack_member_metadata",
            )
        ]
        held = [
            review(issue, "held", submission_hold={"download_id": 10}),
            review(issue, "incomplete", submission_hold={}),
        ]
        ordinary = [
            review(issue, f"{kind}-review", source_kind=kind)
            for kind in ("indexer", "dc", "direct")
        ]
        recent = review(issue, "recent", age_days=3000)
        for row in recoveries + held + ordinary:
            row.created_at = datetime.now(UTC) - timedelta(days=4)
        s.add_all([*recoveries, *held, *ordinary, recent])
        await s.flush()
        assert await _run_expiry(s) == len(ordinary)
        assert await _run_expiry(s) == 0
        assert set(
            await s.scalars(
                select(PendingMatch.id).where(PendingMatch.status == PendingMatchStatus.EXPIRED)
            )
        ) == {row.id for row in ordinary}
        ctx = await load_intervention_context(s, tab="recovery")
        assert {row.id for row in ctx["pending_matches"]} == {row.id for row in recoveries}
        assert all(meta["lane"] == "recovery" for meta in ctx["intervention_item_meta"].values())
        size = next(
            meta for meta in ctx["intervention_item_meta"].values() if meta["size_recovery"]
        )
        assert size["safety_recovery"] and not size["can_allow_size"]
        for row in [*held, *recoveries]:
            with pytest.raises(InterventionConflictError):
                await InterventionService().reject_match(s, row.id, bulk=True)
        queue = await load_intervention_context(s, tab="queue")
        assert queue["review_deadlines"] == {recent.id: recent.created_at + timedelta(days=3)}
        assert (await load_intervention_context(s, tab="history"))["history_expired_count"] == 3


async def test_only_automatic_blocks_have_cleanup_dates(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        await prepare(s, tmp_path)
        setting = SystemConfig(key="blocklist.expiry_days", value="0")
        s.add(setting)
        for reason in BlocklistReason:
            await BlocklistService.add_entry(s, reason.value, reason)
        await s.flush()
        entries = list(await s.scalars(select(BlocklistEntry)))
        for entry in entries:
            entry.created_at = datetime.now(UTC) - timedelta(days=5)
        await s.flush()
        assert await cleanup_expired_blocklist(s) == 0
        args = dict(reason=None, search=None, sort="", page=1)
        assert not (await load_blocklist_context(s, **args))["block_deadlines"]
        setting.value = "4"
        await s.flush()
        ctx = await load_blocklist_context(s, **args)
        (failed,) = [e for e in entries if e.reason == BlocklistReason.FAILED]
        assert ctx["block_deadlines"] == {failed.id: failed.created_at + timedelta(days=4)}
        assert await cleanup_expired_blocklist(s) == 1
        assert set(await s.scalars(select(BlocklistEntry.reason))) == {
            BlocklistReason.MANUAL,
            BlocklistReason.REJECTED,
        }


async def test_recovery_history_labels_counts_and_filters_agree(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        outcomes = {
            "queue_confirmed": ("queue_confirmed", "Queue confirmed"),
            "cancelled": ("queue_cancelled", "Request cancelled"),
            "post-processing": ("file_recovered", "File recovered"),
            "system": ("download_reconnected", "Download reconnected"),
        }
        for actor, (key, _label) in outcomes.items():
            details = {"resolution_reason": key} if actor == "system" else {}
            item = review(issue, key, **details)
            item.status = (
                PendingMatchStatus.REJECTED if actor == "cancelled" else PendingMatchStatus.APPROVED
            )
            item.resolved_by = actor
            s.add(item)
        await s.flush()
        history = await load_intervention_context(s, tab="history")
        assert history["history_outcomes"] == sorted((label, 1) for _, label in outcomes.values())
        for key, label in outcomes.values():
            view = await load_intervention_context(s, tab="history", outcome_filter=key)
            (row,) = view["history_items"]
            assert view["intervention_item_meta"][row.id]["outcome_label"] == label
        for key in ("approved", "rejected"):
            view = await load_intervention_context(s, tab="history", outcome_filter=key)
            assert not view["history_items"]
