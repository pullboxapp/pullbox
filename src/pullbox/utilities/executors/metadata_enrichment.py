"""One library record per checkpoint, with catalog I/O outside the write transaction."""

import asyncio
import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from pullbox.core.exceptions import NotFoundError
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Series
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services import creator_profiles
from pullbox.services.character_discovery import discover
from pullbox.services.character_profiles import enrich_profile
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

_PROFILE_HOLDS = {
    SourceStatus.DISABLED: "Metron settings changed. Check access and preview again.",
    SourceStatus.AUTHENTICATION_FAILED: "Metron rejected the credentials. Check Metadata settings.",
    SourceStatus.RATE_LIMITED: "Metron rate limit reached. Wait and preview again.",
    SourceStatus.TIMEOUT: "Metron timed out. Preview again later.",
    SourceStatus.UNAVAILABLE: "Metron is unavailable. Preview again later.",
}
_PROFILE_NOTICES = {
    SourceStatus.OK: "Profile saved.",
    SourceStatus.NOT_MODIFIED: "Already cached.",
    SourceStatus.NOT_QUERIED: "This character is no longer verified in this selection.",
    SourceStatus.NOT_FOUND: "Profile not found on Metron.",
    **_PROFILE_HOLDS,
}


_DISCOVERY_HOLDS = {
    SourceStatus.DISABLED: "Provider settings changed. Preview again.",
    SourceStatus.AUTHENTICATION_FAILED: "Provider rejected the credentials. Check Settings.",
    SourceStatus.RATE_LIMITED: "Provider rate limit reached. Wait and preview again.",
    SourceStatus.TIMEOUT: "The provider timed out. Preview again later.",
    SourceStatus.UNAVAILABLE: "Provider unavailable. Preview again later.",
}


async def _appearance_item(
    item_id: str, target: dict[str, Any], context: dict[str, Any], *, creators: bool = False
) -> ProcessedItem:
    holds = context.setdefault("appearance_holds", {})
    status = holds.get(target["source"]) if target["mode"] in ("online", "local") else None
    count = 0
    if status is None:
        try:
            async with context["factory"]() as db:
                status, count = await discover(db, target, creators=creators)
        except (NotFoundError, ValueError):
            status = SourceStatus.NOT_QUERIED
        except TimeoutError:
            status = SourceStatus.TIMEOUT
        if status in _DISCOVERY_HOLDS:
            holds[target["source"]] = status
    notices = {
        **_DISCOVERY_HOLDS,
        SourceStatus.NOT_QUERIED: "The selection, link or cache changed. Preview again.",
        SourceStatus.EMPTY: "No verified creator IDs supplied."
        if creators
        else "No verified character IDs supplied.",
        SourceStatus.OK: f"{count} credit{'s' if count != 1 else ''} added.",
    }
    if target["mode"] == "local" and status == SourceStatus.NOT_FOUND:
        notices[status] = "This issue is not in the current GCD catalog."
    return ProcessedItem(
        item_id,
        ItemResult.COMPLETED if count else ItemResult.SKIPPED,
        after_state={
            "label": target["label"],
            "notice": notices.get(status, "This issue could not be verified."),
            "profile_result": "updated"
            if count
            else "unchanged"
            if status == SourceStatus.EMPTY
            or (status == SourceStatus.NOT_FOUND and target["mode"] == "local")
            else "attention",
            "credits_added": count,
        },
    )


async def _profile_item(
    item_id: str, target: dict[str, Any], config: dict[str, Any], context: dict[str, Any]
) -> ProcessedItem:
    status = context.get("profile_hold")
    refresh = config.get("refresh_profiles", False)
    if status is None:
        try:
            async with context["factory"]() as db:
                if config.get("creator_profiles"):
                    status = await creator_profiles.enrich_profile(
                        db,
                        target["id"],
                        target["external_id"],
                        config["series_id"],
                        config["creator_profiles"],
                        config["profile_revision"],
                        config["catalog_checksum"],
                        expected_checked_at=target["checked_at"] if refresh else None,
                    )
                else:
                    status = await enrich_profile(
                        db,
                        target["id"],
                        target["external_id"],
                        config["series_id"],
                        config["profile_revision"],
                        expected_checked_at=target["checked_at"] if refresh else None,
                    )
        except (NotFoundError, ValueError):
            status = SourceStatus.NOT_QUERIED
        except TimeoutError:
            status = SourceStatus.TIMEOUT
        if status in _PROFILE_HOLDS:
            context["profile_hold"] = status
    saved = status == SourceStatus.OK
    notice = _PROFILE_NOTICES.get(status, "The returned profile could not be verified.")
    if config.get("creator_profiles") == "gcd_local":
        if status == SourceStatus.NOT_FOUND:
            notice = "Creator not found in GCD Local."
        elif status in _PROFILE_HOLDS:
            notice = "GCD Local is unavailable or changed. Revalidate it, then preview again."
    if config.get("creator_profiles") and status == SourceStatus.NOT_QUERIED:
        notice = "This creator is no longer verified in this selection."
    if refresh:
        if saved:
            notice = "Profile refreshed."
        elif status == SourceStatus.NOT_MODIFIED:
            notice = "Profile changed since preview. Skipped."
        else:
            notice += " No saved profile was overwritten."
    return ProcessedItem(
        item_id,
        ItemResult.COMPLETED if saved else ItemResult.SKIPPED,
        after_state={
            "label": target["label"],
            "notice": notice,
            "profile_result": "updated"
            if saved
            else "unchanged"
            if status == SourceStatus.NOT_MODIFIED
            else "attention",
        },
    )


@dataclass
class _VerifiedItem(ProcessedItem):
    # Only the display rows and fingerprint are persisted. Never deserialize a write payload.
    reviewed: EnrichmentPreview | None = None


class EnrichmentExecutor(JobExecutor):
    execution_mode = ExecutionMode.ASYNC

    def independent_reads(self, job_config: dict[str, Any]) -> bool:
        return job_config.get("mode") == "preview" and not any(
            job_config.get(flag)
            for flag in (
                "online_source",
                "character_appearances",
                "creator_credits",
                "character_profiles",
                "creator_profiles",
            )
        )

    async def build_job_context(self, session: Any, job_config: dict[str, Any]) -> dict[str, Any]:
        return {"factory": async_sessionmaker(session.bind, expire_on_commit=False)}

    async def generate_items(
        self, job_config: dict[str, Any], job_context: dict[str, Any] | None = None
    ) -> Iterable[dict[str, Any]]:
        return (
            {"operation": job_config["mode"], "index": index}
            for index in range(len(job_config["targets"]))
        )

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
        if job_config.get("character_appearances") or job_config.get("creator_credits"):
            return await _appearance_item(
                item_id, target, job_context, creators=bool(job_config.get("creator_credits"))
            )
        if job_config.get("character_profiles") or job_config.get("creator_profiles"):
            return await _profile_item(item_id, target, job_config, job_context)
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
                    fields=EnrichmentFields.parse(
                        job_config.get("groups", "all"), mode=job_config.get("refresh_mode")
                    ),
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
            outcome=(lookup.outcome if lookup and lookup.outcome else record.outcome).value,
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
