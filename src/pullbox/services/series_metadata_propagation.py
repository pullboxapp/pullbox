"""Durable, selected-field propagation using the existing file writer and job lane."""

import hashlib
import json
from collections import Counter
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import JSON, Text, case, cast, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import Issue, LibraryFile
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.schemas.series_metadata_propagation import (
    PropagationPlan,
    PropagationReceipt,
    PropagationReview,
    PropagationTarget,
    SyncSibling,
)
from pullbox.services.metadata_series_refresh_state import (
    read_series_refresh_state,
)
from pullbox.services.series_metadata_propagation_preview import stable_propagation_evidence
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from pullbox.services.archive_metadata_publication import ArchivePublicationReceipt

KEY = "series_propagation"
PUBLICATION_REVIEW = "publication_review"


def read_plan(config: dict[str, Any]) -> PropagationPlan:
    if set(config) != {KEY}:
        raise ValueError("Invalid propagation job")
    plan = PropagationPlan.model_validate(config[KEY])
    ids = [t.issue_id for t in plan.targets] + [r.issue_id for r in plan.previous_results]
    ids.extend(row.issue_id for row in plan.sync_siblings)
    if (
        len(ids) > 10000
        or len(set(ids)) != len(ids)
        or (plan.previous_results and plan.mode != "write")
        or (plan.size_approval is not None and (plan.mode != "sync" or len(plan.targets) != 1))
        or ((plan.sync_siblings or plan.remember_size) and plan.size_approval is None)
        or (plan.include_rescan and not plan.remember_size)
        or (plan.refresh_paths is not None and plan.mode != "sync")
        or (
            any(t.rescan_key for t in plan.targets)
            and (
                plan.mode != "sync"
                or plan.refresh_paths != frozenset()
                or not all(t.rescan_key for t in plan.targets)
            )
        )
        or ((plan.previous_xml is not None) != (plan.mode == "sync"))
        or any((t.file_id is not None) != (plan.mode == "sync") for t in plan.targets)
        or any((t.review_key is not None) != (plan.mode == "write") for t in plan.targets)
    ):
        raise ValueError("Invalid propagation targets")
    return plan


async def series_key(session: AsyncSession, series_id: int) -> str:
    state = await read_series_refresh_state(session, series_id, include_issues=False)
    return hashlib.sha256(stable_propagation_evidence(state.series)).hexdigest()


async def preview_plan(
    session: AsyncSession, series_id: int, review: PropagationReview
) -> PropagationPlan:
    key = await series_key(session, series_id)
    rows = (
        await session.execute(
            select(Issue.id, Issue.issue_number_text)
            .where(
                Issue.series_id == series_id,
                select(LibraryFile.id).where(LibraryFile.issue_id == Issue.id).exists(),
            )
            .order_by(Issue.issue_number, Issue.id)
            .limit(10001)
        )
    ).all()
    if not rows:
        raise ValueError("This series has no registered comic files. Import an issue first.")
    if len(rows) > 10000:
        raise ValueError(
            "This series exceeds the 10,000-issue preview limit. Update issues individually."
        )
    return PropagationPlan(
        series_id=series_id,
        series_key=key,
        fields=review.fields,
        mode="preview",
        targets=tuple(
            PropagationTarget(
                issue_id=row.id, label=f"Issue {row.issue_number_text}", operation_id=uuid4().hex
            )
            for row in rows
        ),
    )


async def latest_job(session: AsyncSession, series_id: int) -> UtilityJob | None:
    return await session.scalar(
        select(UtilityJob)
        .where(
            UtilityJob.job_type == JobType.FILE_METADATA,
            type_coerce(cast(UtilityJob.config, JSON().with_variant(Text(), "sqlite")), JSON)[KEY][
                "series_id"
            ].as_integer()
            == series_id,
        )
        .order_by(UtilityJob.created_at.desc(), UtilityJob.id.desc())
        .limit(1)
    )


async def job_items(session: AsyncSession, job: UtilityJob) -> list[UtilityJobItem]:
    return list(
        await session.scalars(
            select(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id)
            .order_by(UtilityJobItem.item_index)
        )
    )


async def interrupted_write_item(
    session: AsyncSession,
    job: UtilityJob,
    receipt: "ArchivePublicationReceipt",
    *,
    automatic_only: bool = False,
) -> UtilityJobItem | None:
    """Retries retain the publication UUID; worker item IDs are unrelated."""
    from pullbox.services.series_metadata_propagation_rendering import INTERNAL_FIELDS

    try:
        plan = read_plan(json.loads(job.config))
    except (ValueError, TypeError):
        return None
    bound = receipt.plan.target.binding.metadata
    fields = receipt.plan.propagation_fields
    if fields and not fields.isdisjoint(INTERNAL_FIELDS):
        if plan.mode != "sync" or plan.refresh_paths is None:
            return None
        fields = fields - INTERNAL_FIELDS
    # Only sync may complete a missing pair or preserve an agreed edition format.
    sync_scope = plan.mode == "sync" and (
        (fields is None and receipt.plan.issue_only)
        or (plan.refresh_paths is not None and fields == plan.fields - {"format"})
    )
    if (
        receipt.plan.metadata_job_id != job.id
        or plan.mode not in {"write", "sync"}
        or (automatic_only and plan.mode != "sync")
        or plan.series_id != bound.series.local_id
        or (plan.fields != fields and not sync_scope)
    ):
        return None
    for index, target in enumerate(plan.targets):
        if (
            target.operation_id == receipt.operation_id.hex
            and target.issue_id == bound.issues[0].local_id
            and (
                plan.mode != "sync" or target.file_id == receipt.plan.target.binding.library_file_id
            )
        ):
            rows = (
                await session.scalars(
                    select(UtilityJobItem)
                    .where(
                        UtilityJobItem.job_id == job.id,
                        UtilityJobItem.item_index == index,
                        UtilityJobItem.operation == "series_propagation",
                        UtilityJobItem.state.in_(
                            (ItemState.IN_PROGRESS, ItemState.FAILED, ItemState.PENDING)
                        ),
                    )
                    .limit(2)
                )
            ).all()
            if len(rows) != 1:
                return None
            try:
                before = json.loads(rows[0].before_state or "{}")
            except ValueError:
                return None
            if (
                isinstance(before, dict)
                and type(before.get("target_index")) is int
                and before["target_index"] == index
            ):
                return rows[0]
            return None
    return None


def _cancelled_before_dispatch(job: UtilityJob, item_count: int) -> bool:
    # Missing rows alone are not proof that a worker never handled these files.
    return (
        job.state == JobState.CANCELLED
        and job.started_at is None
        and job.total_items == job.completed_items == job.failed_items == job.skipped_items == 0
        and item_count == 0
    )


async def approved_plan(
    session: AsyncSession,
    series_id: int,
    job_id: str,
    selected: list[int] | None,
    *,
    retry: bool = False,
) -> PropagationPlan:
    if not retry and not selected:
        raise ValueError("Select at least one ready issue from this preview.")
    job = await session.get(UtilityJob, job_id)
    if job is None or job.job_type != JobType.FILE_METADATA or KEY not in json.loads(job.config):
        raise ValueError("Open a completed comic metadata preview first.")
    plan = read_plan(json.loads(job.config))
    if (
        plan.series_id != series_id
        or not job.is_terminal
        or plan.mode != ("write" if retry else "preview")
    ):
        raise ValueError("Wait for this series' preview or write to finish before continuing.")
    targets: list[PropagationTarget] = []
    completed = list(plan.previous_results)
    items = await job_items(session, job)
    if retry and _cancelled_before_dispatch(job, len(items)):
        targets.extend(plan.targets)
    for item in items:
        data = json.loads(item.after_state or "{}")
        before = json.loads(item.before_state or "{}")
        original = plan.targets[before["target_index"]]
        if retry:
            if isinstance(data, dict) and data.get("outcome") == PUBLICATION_REVIEW:
                raise ValueError("A file needs review. Preview comic files to update other issues.")
            if item.state != "COMPLETED":
                targets.append(original)
            else:
                outcome = data.get("outcome") if isinstance(data, dict) else None
                if outcome not in ("current", "written"):
                    raise ValueError(
                        "A completed file has no confirmed write result. Preview comic files again."
                    )
                completed.append(
                    PropagationReceipt(
                        issue_id=original.issue_id, label=original.label, outcome=outcome
                    )
                )
        elif data.get("outcome") == "ready":
            targets.append(original.model_copy(update={"review_key": data["review_key"]}))
    if selected is not None:
        issue_ids = set(selected)
        if len(issue_ids) != len(selected) or not issue_ids <= {t.issue_id for t in targets}:
            raise ValueError("Select only ready issues from this completed preview.")
        targets = [target for target in targets if target.issue_id in issue_ids]
    if not targets:
        raise ValueError(
            "No unfinished eligible files are selected. Preview again or review the issue details."
        )
    return plan.model_copy(
        update={"mode": "write", "targets": tuple(targets), "previous_results": tuple(completed)}
    )


async def _resolved_sync_files(
    session: AsyncSession,
    plan: PropagationPlan,
    completed_at: str | None,
    failed: list[PropagationTarget | SyncSibling],
) -> set[int]:
    """Keep the job history intact. A later publication warrants a fresh check, not dismissal."""
    if not failed or not completed_at or plan.mode != "sync":
        return set()
    from pullbox.services.issue_file_metadata import prepare_file_metadata
    from pullbox.services.series_metadata_propagation_rendering import REFRESH_FIELDS

    # SQLite CURRENT_TIMESTAMP omits ".000000", which sorts before the
    # equivalent bound datetime string. Compare in the stored precision.
    completed = datetime.fromisoformat(completed_at)
    since = (
        func.datetime(completed.replace(microsecond=0))
        if session.get_bind().dialect.name == "sqlite"
        else completed
    )
    newer = set(
        await session.scalars(
            select(ArchiveMetadataPublication.library_file_id)
            .join(LibraryFile, ArchiveMetadataPublication.library_file_id == LibraryFile.id)
            .join(Issue, LibraryFile.issue_id == Issue.id)
            .where(
                Issue.series_id == plan.series_id,
                ArchiveMetadataPublication.state == PublicationState.FINALIZED,
                ArchiveMetadataPublication.updated_at >= since,
            )
            .distinct()
        )
    )
    resolved = set()
    for target in failed:
        if target.file_id not in newer:
            continue
        try:
            prepared = await prepare_file_metadata(
                session,
                target.issue_id,
                expected_series_id=plan.series_id,
                check_catalog_count=plan.refresh_paths is not None,
                automatic_pair=target.rescan_key is not None,
                propagation_fields=None
                if target.rescan_key
                else (REFRESH_FIELDS if plan.refresh_paths is not None else plan.fields),
            )
        except (ValueError, OSError):
            continue
        if (
            prepared.preview.file_id == target.file_id
            and prepared.preview.ready
            and not prepared.preview.conflicts
            and not prepared.preview.changes
        ):
            resolved.add(target.issue_id)
    return resolved


async def job_details(session: AsyncSession, job: UtilityJob, page: int) -> dict[str, object]:
    plan = read_plan(json.loads(job.config))
    document = JSON().with_variant(Text(), "sqlite")
    before = type_coerce(cast(UtilityJobItem.before_state, document), JSON)
    after = type_coerce(cast(UtilityJobItem.after_state, document), JSON)
    start = (page - 1) * 20
    stop = start + 20
    # A one-file approval queues only that file. Keep the other rows visible from
    # their original attempts without copying their XML diffs into the new plan.
    siblings = {row.item_id: row for row in plan.sync_siblings}
    positions = {item_id: index for index, item_id in enumerate(siblings, 1)}
    current = UtilityJobItem.job_id == job.id
    include = current
    visible = current & UtilityJobItem.item_index.between(start, stop - 1)
    if siblings:
        include = current | UtilityJobItem.id.in_(siblings.keys())
        visible = visible | UtilityJobItem.id.in_(
            [key for key, pos in positions.items() if start <= pos < stop]
        )
    # One snapshot for totals and the visible page; do not load every XML diff on each poll.
    items = (
        await session.execute(
            select(
                UtilityJobItem.id,
                UtilityJobItem.item_index,
                UtilityJobItem.state,
                UtilityJobItem.error_message,
                before["target_index"].as_integer().label("target_index"),
                after["outcome"].as_string().label("outcome"),
                case(
                    (
                        visible,
                        UtilityJobItem.after_state,
                    ),
                    else_=None,
                ).label("details"),
            )
            .where(include)
            .order_by(UtilityJobItem.item_index)
        )
    ).all()
    if siblings:
        items = sorted(items, key=lambda row: positions.get(row.id, 0))
    results = [
        (item, siblings[item.id] if item.id in siblings else plan.targets[item.target_index])
        for item in items
    ]
    resolved = await _resolved_sync_files(
        session,
        plan,
        job.completed_at if job.is_terminal else None,
        [
            target
            for i, target in results
            if (i.error_message and not i.outcome) or i.outcome == "attention"
        ],
    )
    counts: Counter[str] = Counter()
    targets = []
    ready_ids = []
    for item, target in results:
        outcome = item.outcome or ("attention" if item.error_message else item.state.lower())
        if item.outcome == PUBLICATION_REVIEW:
            outcome = "attention"
        elif (
            job.state == JobState.FAILED
            and not item.outcome
            and not item.error_message
            and item.state in {ItemState.PENDING, ItemState.IN_PROGRESS}
        ):
            outcome = "unfinished"
        if (
            job.state == JobState.CANCELLED
            and item.state == ItemState.PENDING
            and not item.outcome
            and not item.error_message
        ):
            outcome = "cancelled"
        if outcome == "attention" and target.issue_id in resolved:
            outcome = "current"
        counts[outcome] += 1
        if outcome == "ready":
            ready_ids.append(target.issue_id)
        if not start <= positions.get(item.id, item.item_index) < stop:
            continue
        if target.issue_id in resolved:
            targets.append(_summary_row(target, "current"))
            continue
        details = json.loads(item.details or "{}")
        targets.append(
            {
                "issue_id": target.issue_id,
                "label": target.label,
                "outcome": outcome,
                "file_name": details.get("file_name", ""),
                "changes": details.get("changes", []),
                "reason": item.error_message or details.get("reason", ""),
                **(
                    {
                        "size_review": {
                            key: details["size_review"][key]
                            for key in ("limit_bytes", "expanded_bytes")
                        }
                    }
                    if plan.mode == "sync"
                    and job.is_terminal
                    and outcome == "attention"
                    and details.get("size_review")
                    else {}
                ),
                **(
                    {"protected_titles": details["protected_titles"]}
                    if plan.mode == "preview"
                    and outcome == "attention"
                    and "protected_titles" in details
                    else {}
                ),
            }
        )
    offset = len(items)
    unstarted = _cancelled_before_dispatch(job, sum(i.id not in siblings for i in items))
    if unstarted:
        offset = len(plan.targets) + len(siblings)
        counts["cancelled"] = offset
        for target in plan.targets[start:stop]:
            targets.append(_summary_row(target, "cancelled"))
    counts.update(row.outcome for row in plan.previous_results)
    # Put this attempt first. Only build prior-result rows for the requested page.
    for row in plan.previous_results[max(0, start - offset) : max(0, stop - offset)]:
        targets.append(_summary_row(row, row.outcome))
    return {
        "mode": plan.mode,
        "rescan": plan.targets[0].rescan_key is not None,
        "fields": sorted(plan.fields),
        "counts": dict(counts),
        "sync_resolved": bool(resolved)
        and counts["current"] + counts["written"] + counts["recovered"]
        == len(plan.targets) + len(siblings),
        "targets": targets,
        "page": page,
        "pages": max(1, (offset + len(plan.previous_results) + 19) // 20),
        "ready_ids": ready_ids,
        "retryable": plan.mode == "write"
        and job.is_terminal
        and not any(i.outcome == PUBLICATION_REVIEW for i in items)
        and (unstarted or any(i.state != "COMPLETED" for i in items)),
    }


def _summary_row(
    target: PropagationTarget | PropagationReceipt | SyncSibling, outcome: str
) -> dict[str, Any]:
    return {
        "issue_id": target.issue_id,
        "label": target.label,
        "outcome": outcome,
        "file_name": "",
        "changes": [],
        "reason": "",
    }
