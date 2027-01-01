"""Typed, read-only reports for utility pages with their own Apply workflows."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from pullbox.services import (
    imprint_reconciliation,
    language_reconciliation,
    library_artwork,
    metadata_cache_admin,
    publisher_reconciliation,
    publisher_relationships,
)
from pullbox.utilities.base_executor import ItemResult, ProcessedItem
from pullbox.utilities.models import JobType
from pullbox.utilities.saved_previews import UNAVAILABLE, Analysis, PreviewExecutor, read_page

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.utilities.models import UtilityJob


class Publishers(BaseModel):
    names: publisher_reconciliation.Preview
    relationships: publisher_relationships.Report
    imprints: imprint_reconciliation.Preview


class Languages(BaseModel):
    languages: language_reconciliation.Preview


class Cache(BaseModel):
    cache: metadata_cache_admin.CacheReport


class CoverRow(BaseModel):
    iid: int
    issue_id: int
    label: str
    reason: str
    eligible: bool
    sources: list[dict[str, str]]


class Covers(BaseModel):
    sid: int
    title: str
    online: bool | None
    include_skipped: bool
    excluded_skipped: int
    online_counts: dict[str, int]
    online_first: int
    fallback_count: int
    unavailable: int
    token: str
    items: list[CoverRow]

    @property
    def repairs(self) -> list[CoverRow]:
        return [item for item in self.items if item.eligible]


async def build(kind: str, options: dict[str, Any], db: AsyncSession) -> BaseModel:
    if kind == "languages":
        return Languages(languages=await language_reconciliation.preview(db))
    if kind == "publishers":
        names = await publisher_reconciliation.preview(db)
        relationships = await publisher_relationships.preview(db)
        return Publishers(
            names=names,
            relationships=relationships,
            imprints=await imprint_reconciliation.preview(db, relationships),
        )
    if kind == "metadata-cache":
        from pullbox.config import get_settings

        return Cache(
            cache=await metadata_cache_admin.report(
                db, locg=get_settings().metadata_locg_experimental_enabled
            )
        )
    if kind == "covers":
        worker = library_artwork.active_queue(db.bind)
        if not worker:
            raise ValueError("Cover worker unavailable. Try again after startup.")
        plan = await worker.rebuild_preview(
            options["series_id"],
            online=options["online"],
            include_skipped=options["include_skipped"],
        )
        # Never persist fetch URLs or source paths. Rebuild rechecks the complete
        # plan and token against the current library before submitting any work.
        return Covers(
            sid=plan.sid,
            title=plan.title,
            token=plan.token,
            online=plan.online,
            include_skipped=plan.include_skipped,
            excluded_skipped=plan.excluded_skipped,
            online_counts=plan.online_counts,
            online_first=plan.online_first,
            fallback_count=plan.fallback_count,
            unavailable=plan.unavailable,
            items=[
                CoverRow(
                    iid=item.iid,
                    issue_id=item.issue_id,
                    label=item.label,
                    reason=item.reason,
                    eligible=item.eligible,
                    sources=[{"label": source.label} for source in item.sources],
                )
                for item in plan.items
            ],
        )
    raise ValueError(UNAVAILABLE)


class ReportExecutor(PreviewExecutor):
    async def generate_items(
        self, job_config: dict[str, Any], job_context: dict[str, Any] | None = None
    ) -> Iterable[dict[str, Any]]:
        return [{"operation": "preview"}]

    async def process_item_async(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        assert job_context is not None
        async with job_context["sessions"]() as db:
            report = await build(job_config["preview_kind"], job_config["options"], db)
        return ProcessedItem(
            item_data["id"], ItemResult.COMPLETED, after_state=report.model_dump(mode="json")
        )


_TYPES: dict[str, type[BaseModel]] = {
    "languages": Languages,
    "publishers": Publishers,
    "metadata-cache": Cache,
    "covers": Covers,
}
REPORTS = {
    kind: Analysis(
        kind,
        JobType.METADATA_ENRICHMENT,
        title,
        ReportExecutor,
        f"/utilities/analysis/{kind}/{{job_id}}",
        unit="reports",
    )
    for kind, title in (
        ("languages", "Series language preview"),
        ("publishers", "Publisher and imprint preview"),
        ("metadata-cache", "Metadata cache analysis"),
        ("covers", "Cover cache preview"),
    )
}


async def read(db: AsyncSession, job: UtilityJob) -> BaseModel:
    page = await read_page(db, job, 1, 1, "all", "asc")
    if page.total != 1 or not page.rows or not page.rows[0].after_state:
        raise ValueError(UNAVAILABLE)
    return _TYPES[json.loads(job.config)["preview_kind"]].model_validate_json(
        page.rows[0].after_state
    )
