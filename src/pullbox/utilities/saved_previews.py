"""Durable, operator-owned analysis on the existing queue and item lifecycle."""

from __future__ import annotations

import hashlib
import json
from abc import abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import JSON, Text, cast, func, select, type_coerce

from pullbox.core.config_resolver import get_application_secret
from pullbox.utilities.base_executor import ExecutionMode, ItemResult, JobExecutor, ProcessedItem
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy import Select
    from sqlalchemy.ext.asyncio import AsyncSession

Result = Literal["all", "ready", "review", "applied"]
Order = Literal["asc", "desc"]
_VERSION = 1
_CONFIG = type_coerce(cast(UtilityJob.config, JSON().with_variant(Text(), "sqlite")), JSON)
_RECEIPT = type_coerce(
    cast(UtilityJobItem.after_state, JSON().with_variant(Text(), "sqlite")), JSON
)
UNAVAILABLE = "This saved preview is unavailable. Start a new preview."


@dataclass(frozen=True)
class Analysis:
    kind: str
    job_type: JobType
    title: str
    executor: type[JobExecutor]
    result_path: str
    unit: str = "series"

    async def enqueue(
        self,
        db: AsyncSession,
        owner: int,
        name: str,
        query: str = "",
        *,
        options: dict[str, Any] | None = None,
    ) -> UtilityJob:
        from pullbox.utilities.job_queue import JobQueueManager

        return await JobQueueManager.create_job(
            db,
            self.job_type,
            self.title,
            {
                "mode": "preview",
                "preview_kind": self.kind,
                "preview_version": _VERSION,
                "preview_owner": owner,
                "query": query.strip(),
                **({"options": options} if options is not None else {}),
            },
            name,
        )

    def owned_query(self, owner: int) -> Select[UtilityJob]:
        return select(UtilityJob).where(
            UtilityJob.job_type == self.job_type,
            _CONFIG["preview_owner"].as_integer() == owner,
            _CONFIG["preview_kind"].as_string() == self.kind,
            _CONFIG["preview_version"].as_integer() == _VERSION,
            _CONFIG["mode"].as_string() == "preview",
        )

    async def find(
        self, db: AsyncSession, owner: int, job_id: str | None = None, *, lock: bool = False
    ) -> UtilityJob | None:
        stmt = self.owned_query(owner)
        if job_id is not None:
            stmt = stmt.where(UtilityJob.id == job_id)
        if lock:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return await db.scalar(
            stmt.order_by(UtilityJob.created_at.desc(), UtilityJob.id.desc()).limit(1)
        )


def analysis_for(job_type: str, config: dict[str, Any]) -> Analysis | None:
    """Choose an internal adapter, never an executor or a URL supplied by the client."""
    kind = config.get("preview_kind")
    if kind is not None and job_type == JobType.METADATA_ENRICHMENT:
        from pullbox.services.library_sync import SYNC
        from pullbox.services.metadata_conflicts import CONFLICTS
        from pullbox.services.publication_previews import PUBLICATIONS

        if kind == SYNC.kind:
            return SYNC
        if kind == CONFLICTS.kind:
            return CONFLICTS

        if kind == PUBLICATIONS.kind:
            return PUBLICATIONS
        if isinstance(kind, str):
            from pullbox.utilities.report_previews import REPORTS

            return REPORTS.get(kind)
    if isinstance(kind, str):
        from pullbox.utilities.utility_previews import PLANS

        if (plan := PLANS.get(kind)) and job_type == plan.job_type:
            return plan
    return None


def saved_analysis(job: UtilityJob) -> Analysis | None:
    if not isinstance(job.config, str) or '"preview_kind"' not in job.config:
        return None
    return analysis_for(job.job_type, json.loads(job.config))


class PreviewExecutor(JobExecutor):
    """Only async read-only adapters can publish saved analyses."""

    execution_mode = ExecutionMode.ASYNC

    async def build_job_context(self, session: Any, job_config: dict[str, Any]) -> dict[str, Any]:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        if job_config.get("preview_version") != _VERSION or job_config.get("mode") != "preview":
            raise ValueError(UNAVAILABLE)
        return {"sessions": async_sessionmaker(session.bind, expire_on_commit=False)}

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        raise RuntimeError("Analysis requires the asynchronous queue.")

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        raise ValueError("Read-only analysis cannot be rolled back.")


class AnalysisExecutor(PreviewExecutor):
    """Adapters provide ordered targets and one bounded read for each batch."""

    batch_size = 20

    @abstractmethod
    async def targets(self, session: AsyncSession, query: str) -> Iterable[int]: ...

    @abstractmethod
    async def analyze(
        self, session: AsyncSession, targets: list[int]
    ) -> dict[int, dict[str, Any]]: ...

    async def generate_items(
        self, job_config: dict[str, Any], job_context: dict[str, Any] | None = None
    ) -> Iterable[dict[str, Any]]:
        assert job_context is not None
        async with job_context["sessions"]() as db:
            targets = await self.targets(db, job_config["query"])
        return ({"operation": "preview", "target": target} for target in targets)

    async def analyze_batch(
        self, payloads: list[dict[str, Any]], job_context: dict[str, Any] | None
    ) -> list[ProcessedItem]:
        assert job_context is not None
        if not payloads:
            return []
        targets = [item["target"] for item in payloads]
        async with job_context["sessions"]() as db:
            results = await self.analyze(db, targets)
        if len(results) != len(targets) or set(results) != set(targets):
            raise ValueError("The selection changed during analysis. Start a new preview.")
        return [
            ProcessedItem(
                item["id"], ItemResult.COMPLETED, after_state=results[item["target"]], worker_id=1
            )
            for item in payloads
        ]


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="utility-saved-page-v1")


@dataclass
class Page:
    job: UtilityJob
    rows: list[UtilityJobItem]
    total: int
    digest: str

    def confirmation(self) -> str:
        return _signer().dumps(self.digest)

    def verify(self, token: str, selected: list[str], allowed: tuple[str, ...]) -> None:
        try:
            digest = _signer().loads(token, max_age=900)
        except BadSignature as exc:
            raise ValueError(UNAVAILABLE) from exc
        if (
            digest != self.digest
            or not self.rows
            or not selected
            or len(set(selected)) != len(selected)
            or not set(selected).issubset(allowed)
        ):
            raise ValueError(UNAVAILABLE)


async def read_page(
    db: AsyncSession,
    job: UtilityJob,
    page: int,
    size: int,
    result: Result,
    order: Order,
    *,
    lock: bool = False,
) -> Page:
    """Only page through complete checkpoints, never regenerate or sign a partial plan."""
    if (
        result not in ("all", "ready", "review", "applied")
        or order not in ("asc", "desc")
        or page < 1
    ):
        raise ValueError(UNAVAILABLE)
    if job.state != JobState.COMPLETED or job.failed_items or job.skipped_items:
        return Page(job, [], 0, "")
    conditions = [UtilityJobItem.job_id == job.id, UtilityJobItem.state == ItemState.COMPLETED]
    count = func.count(UtilityJobItem.id)
    match = _RECEIPT[result].as_boolean().is_(True) if result != "all" else None
    completed, total = (
        await db.execute(
            select(count, count.filter(match) if match is not None else count).where(*conditions)
        )
    ).one()
    if completed != job.total_items:
        raise ValueError(UNAVAILABLE)
    if match is not None:
        conditions.append(match)
    index = UtilityJobItem.item_index
    stmt = (
        select(UtilityJobItem)
        .where(*conditions)
        .order_by(index.asc() if order == "asc" else index.desc(), UtilityJobItem.id)
        .limit(size)
        .offset((page - 1) * size)
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    rows = list(await db.scalars(stmt))
    evidence = [
        job.id,
        job.config,
        page,
        size,
        result,
        order,
        [(r.id, r.item_index, r.before_state, r.after_state) for r in rows],
    ]
    digest = hashlib.sha256(json.dumps(evidence).encode()).hexdigest()
    return Page(job, rows, total, digest)
