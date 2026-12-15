"""One library record per checkpoint, with catalog I/O outside the write transaction."""

import asyncio
import json
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from pullbox.core.exceptions import NotFoundError
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Series
from pullbox.services.metadata_enrichment import (
    EnrichmentCatalog,
    EnrichmentFields,
    EnrichmentPreview,
    IssueNoLongerOwnedError,
    preview_online_gaps,
    preview_series_enrichment,
    save_reviewed_enrichment,
)
from pullbox.utilities.base_executor import (
    ApplyResult,
    ExecutionMode,
    ItemResult,
    JobExecutor,
    JobRunSummary,
    ProcessedItem,
)
from pullbox.utilities.models import ItemState, UtilityJobItem

_CHANGED = "Changed since preview. Preview again to check the current values."


@dataclass
class _VerifiedItem(ProcessedItem):
    # Only the display rows and fingerprint are persisted. Never deserialize a write payload.
    reviewed: EnrichmentPreview | None = None


class EnrichmentExecutor(JobExecutor):
    execution_mode = ExecutionMode.ASYNC

    async def build_job_context(self, session: Any, job_config: dict[str, Any]) -> dict[str, Any]:
        return {"factory": async_sessionmaker(session.bind, expire_on_commit=False)}

    async def generate_items(
        self, job_config: dict[str, Any], job_context: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return [
            {"operation": job_config["mode"], "index": index}
            for index in range(len(job_config["targets"]))
        ]

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        raise RuntimeError("Enrichment requires the asynchronous queue.")

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        raise ValueError("Enrichment cannot roll back later edits.")

    async def process_item_async(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        assert job_context is not None
        target = job_config["targets"][item_data["index"]]
        item_id = item_data["id"]
        applying = job_config["mode"] == "apply"
        lookup = None
        result = {"target": target["id"], "label": target["label"]}
        publisher_id = job_config.get("publisher_id")
        series_id = target["series_id"] if "series_id" in target else job_config["series_id"]
        try:
            async with asyncio.timeout(15), job_context["factory"]() as db:
                if (
                    publisher_id is not None
                    and await db.scalar(select(Series.publisher_id).where(Series.id == series_id))
                    != publisher_id
                ):
                    result["notice"] = (
                        "This series no longer belongs to this publisher. Nothing changed."
                    )
                    return ProcessedItem(item_id, ItemResult.SKIPPED, after_state=result)
                preview = await preview_series_enrichment(
                    db,
                    series_id,
                    target=target["id"],
                    owned_only=job_config.get("owned_only", False),
                    fields=EnrichmentFields.parse(job_config.get("groups", "all")),
                    catalog=EnrichmentCatalog(job_config.get("catalog", "all")),
                )
                if (
                    job_config["mode"] == "preview"
                    and job_config.get("online_source")
                    and target["id"] in job_config.get("selected_ids", [])
                ):
                    lookup = await preview_online_gaps(
                        db,
                        preview,
                        MetadataSource(job_config["online_source"]),
                        job_config["online_revision"],
                    )
                    preview = lookup.preview
                    if lookup.deferred_until is not None:
                        result["deferred_until"] = lookup.deferred_until.isoformat()
        except IssueNoLongerOwnedError:
            result["notice"] = (
                "This issue is no longer owned in the selected series. Nothing changed."
            )
            return ProcessedItem(item_id, ItemResult.SKIPPED, after_state=result)
        except (ValueError, NotFoundError, TimeoutError):
            result["notice"] = "Could not verify this record. Check the series and preview again."
            return ProcessedItem(item_id, ItemResult.SKIPPED, after_state=result)
        (record,) = preview.records
        fingerprint = preview.fingerprint()
        if applying and (not preview.proposal_count or target["fingerprint"] != fingerprint):
            result["notice"] = _CHANGED
            return ProcessedItem(item_id, ItemResult.SKIPPED, after_state=result)
        notice = record.notice
        review = record.match_review
        if lookup and lookup.notice:
            notice, review = lookup.notice, lookup.match_review
        if not applying and review:
            result["match_review"] = asdict(review)
        result.update(
            label=record.label,
            proposals=[asdict(p) for p in record.proposals],
            notice=notice,
            fingerprint=fingerprint,
        )
        if not applying and record.link_options:
            result["link_options"] = [asdict(option) for option in record.link_options]
        return _VerifiedItem(
            item_id,
            ItemResult.COMPLETED if record.proposals else ItemResult.SKIPPED,
            after_state=result,
            reviewed=preview if applying else None,
        )

    async def apply_item_result(
        self,
        session: Any,
        item: UtilityJobItem,
        item_data: dict[str, Any],
        processed: ProcessedItem,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None,
        summary: JobRunSummary,
    ) -> ApplyResult:
        if isinstance(processed, _VerifiedItem) and processed.reviewed is not None:
            # The queue commits the library, baseline, progress and item receipt together.
            try:
                await save_reviewed_enrichment(
                    session, processed.reviewed, publisher_id=job_config.get("publisher_id")
                )
            except (ValueError, NotFoundError):
                processed.result = ItemResult.SKIPPED
                item.state = ItemState.SKIPPED
                item.after_state = json.dumps(
                    {"label": processed.after_state["label"], "notice": _CHANGED}
                )
        return ApplyResult()
