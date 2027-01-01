"""Server-owned enrichment selections and expiring confirmation of completed previews."""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import JSON, Text, and_, case, cast, func, literal, select, tuple_, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source_account import MetadataSourceAccount
from pullbox.models.publisher import Publisher
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.metadata_acceptance import Decision
from pullbox.services.metadata_enrichment import (
    ALL_FIELDS,
    NO_ELIGIBLE_GAPS,
    NO_LOCAL_VALUES,
    NO_OFFLINE_VALUES,
    PAGE_SIZE,
    EnrichmentCatalog,
    EnrichmentFields,
    cached_policies,
    locg_cache_enabled,
)
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.series_metadata_links import SOURCE_LABELS
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

MAX_SELECTED_ISSUES = 100
_RUN_PAGE_SIZE = 8
_MATCH_FILTERS = {"links", "unmatched", "check_match"}
_JOB_CONFIG = type_coerce(cast(UtilityJob.config, JSON().with_variant(Text(), "sqlite")), JSON)
EnrichmentScope = Literal["series", "publisher", "library"]
RunFilter = Literal["all", "preview", "recheck", "apply"]
ResultFilter = Literal[
    "all",
    "suggestions",
    "updated",
    "links",
    "unmatched",
    "check_match",
    "attention",
    "deferred",
    "unchanged",
    "failed",
    "unfinished",
]


async def online_options(db: AsyncSession) -> dict[str, str]:
    return {
        p.source.value: SOURCE_LABELS[p.source]
        for p in cached_policies(await read_source_policies(db))
    }


class InvalidOnlineSelectionError(ValueError):
    """Do not silently substitute another provider or broaden online access."""


async def linked_issue_counts(
    db: AsyncSession, scope_ids: list[int], *, owned_only: bool, by: EnrichmentScope
) -> dict[int, dict[str, int]]:
    """Count verified issue/parent pairs for the visible search page, without opening catalogs."""
    if not scope_ids:
        return {}
    policies = await read_source_policies(db)
    enabled = {
        policy.identity_namespace
        for policy in policies
        if policy.source in EnrichmentCatalog.ALL.sources and policy.enabled
    }
    offline = enabled | {p.identity_namespace for p in cached_policies(policies)}
    if locg_cache_enabled():
        offline.add(IdentityNamespace.LOCG)
    if not offline:
        return {}

    namespace = IssueExternalIdentity.identity_namespace
    scope = Series.publisher_id if by == "publisher" else Issue.series_id
    # A dual-linked issue counts once in the combined estimate, not once per catalog.
    query = (
        select(
            literal(0) if by == "library" else scope,
            func.count(Issue.id.distinct()),
            func.count(Issue.id.distinct()).filter(namespace.in_(enabled)),
            func.count().filter(namespace == IdentityNamespace.COMICVINE),
            func.count().filter(namespace == IdentityNamespace.GCD),
        )
        .select_from(Issue)
        .join(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
        .join(
            SeriesExternalIdentity,
            and_(
                SeriesExternalIdentity.series_id == Issue.series_id,
                SeriesExternalIdentity.identity_namespace == namespace,
            ),
        )
        .where(
            namespace.in_(offline),
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    if by != "library":
        query = query.where(scope.in_(scope_ids)).group_by(scope)
    if by == "publisher":
        query = query.join(Series, Series.id == Issue.series_id)
    if owned_only:
        query = query.where(Issue.status == IssueStatus.OWNED)
    return {
        key: {
            "all": combined,
            "local_cached": linked,
            "comicvine_local": cv if IdentityNamespace.COMICVINE in enabled else 0,
            "gcd_local": gcd if IdentityNamespace.GCD in enabled else 0,
        }
        for key, linked, combined, cv, gcd in await db.execute(query)
        if key is not None
    }


async def queue_collection_preview(
    db: AsyncSession,
    manager: JobQueueManager,
    publisher_id: int | None,
    owner: int,
    name: str,
    *,
    owned_only: bool,
    fields: EnrichmentFields,
    catalog: EnrichmentCatalog,
) -> UtilityJob | None:
    """Freeze series/issue pairs in a single read, including unassigned series for the library."""
    whole_library = publisher_id is None
    query = (
        select(
            literal("Entire library") if whole_library else Publisher.name,
            Series.id,
            Series.title,
            Series.year_start,
            Issue.id,
            Issue.issue_number_text,
            Issue.issue_number,
        )
        .select_from(Series)
        .outerjoin(Issue, Issue.series_id == Series.id)
        .order_by(
            Series.sort_title, Series.id, Issue.issue_number, Issue.issue_number_text, Issue.id
        )
        .execution_options(yield_per=250)
    )
    if publisher_id is not None:
        query = query.join(Publisher, Series.publisher_id == Publisher.id).where(
            Publisher.id == publisher_id
        )
    if owned_only:
        query = query.where(Issue.status == IssueStatus.OWNED)
    include_series = fields.includes_series and not owned_only
    targets: list[dict[str, Any]] = []
    titles: dict[str, str] = {}
    scope_title = ""
    rows = await db.stream(query)
    async for collection, sid, title, year, pk, number, numeric in rows:
        if (pk is not None or include_series) and str(sid) not in titles:
            scope_title = collection
            titles[str(sid)] = f"{title} ({year})" if year else title
        if pk is not None:
            targets.append(
                {"series_id": sid, "id": pk, "label": f"#{number or format_issue_number(numeric)}"}
            )
    if not titles:
        return None
    # Finish the issues before filling their parent series, as in single-series previews.
    if include_series:
        targets.extend(
            {"series_id": int(sid_key), "id": 0, "label": "Series"} for sid_key in titles
        )
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        "Preview library metadata" if whole_library else f"Preview publisher: {scope_title}",
        {
            "mode": "preview",
            "owner": owner,
            "publisher_id": publisher_id,
            "whole_library": whole_library,
            "title": scope_title,
            "series_titles": titles,
            "owned_only": owned_only,
            "groups": fields.value,
            **fields.config,
            "catalog": catalog.value,
            "targets": targets,
        },
        name,
    )


async def queue_preview(
    db: AsyncSession,
    manager: JobQueueManager,
    series_id: int,
    owner: int,
    name: str,
    *,
    issue_ids: list[int] | None = None,
    owned_only: bool = False,
    fields: EnrichmentFields = ALL_FIELDS,
    catalog: EnrichmentCatalog = EnrichmentCatalog.ALL,
    online_source: str = "",
    retry_of: UtilityJob | None = None,
) -> UtilityJob | None:
    online = {}
    if online_source:
        policies = cached_policies(await read_source_policies(db))
        source = next((p for p in policies if p.source.value == online_source), None)
        if (
            issue_ids is None
            or catalog != EnrichmentCatalog.LOCAL_CACHED
            or fields.keys == ("ratings",)
            or source is None
            or (
                retry_of is not None
                and source.revision != json.loads(retry_of.config)["online_revision"]
            )
        ):
            raise InvalidOnlineSelectionError("Choose an available API for selected issues.")
        online = {"online_source": online_source, "online_revision": source.revision}
    series = await db.get(Series, series_id)
    if not series:
        raise ValueError("This series is no longer in the library.")
    query = (
        select(Issue.id, Issue.issue_number_text, Issue.issue_number)
        .where(Issue.series_id == series_id)
        .order_by(Issue.issue_number, Issue.issue_number_text, Issue.id)
    )
    if owned_only:
        query = query.where(Issue.status == IssueStatus.OWNED)
    if issue_ids is not None:
        if (
            not 1 <= len(issue_ids) <= MAX_SELECTED_ISSUES
            or len(set(issue_ids)) != len(issue_ids)
            or any(not 0 < pk < 2**63 for pk in issue_ids)
        ):
            raise ValueError("Invalid issue selection.")
        query = query.where(Issue.id.in_(issue_ids))
    issues = await db.execute(query)
    targets = [{"id": pk, "label": f"#{number or numeric}"} for pk, number, numeric in issues]
    label = "Preview owned issues" if owned_only else "Preview metadata"
    if issue_ids is not None:
        if len(targets) != len(issue_ids):
            raise ValueError("Some issues are no longer in this selection.")
        label = "Preview selected issues"
    elif not owned_only and fields.includes_series:
        # Series changes must not invalidate the parent evidence for the remaining issues.
        targets.append({"id": 0, "label": "Series"})
    elif not targets:
        return None
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        f"{label}: {series.title}",
        {
            "mode": "preview",
            "owner": owner,
            "series_id": series_id,
            "title": series.title,
            **online,
            "owned_only": owned_only,
            "groups": fields.value,
            **fields.config,
            "catalog": catalog.value,
            "targets": targets,
            # Apply narrows targets to proposals. Preview again needs the original selection.
            "selected_ids": [t["id"] for t in targets] if issue_ids is not None else [],
        },
        name,
        job_id=_retry_id(retry_of) if retry_of else None,
    )


async def run_history(db: AsyncSession, owner: int, runs: RunFilter, page: int) -> dict[str, Any]:
    """Page saved jobs without loading target lists or reading catalog results."""
    # Apply receipts keep the recheck origin for navigation, but are not previews.
    kind = case(
        (_JOB_CONFIG["mode"].as_string() == "apply", "apply"),
        (_JOB_CONFIG[("recheck", "job_id")].as_string().is_not(None), "recheck"),
        else_="preview",
    )
    filters = (
        UtilityJob.job_type == JobType.METADATA_ENRICHMENT,
        _JOB_CONFIG["owner"].as_integer() == owner,
    )
    totals = await db.execute(select(kind, func.count()).where(*filters).group_by(kind))
    counts = {key: count for key, count in totals}
    counts["all"] = sum(counts.values())
    pages = (counts.get(runs, 0) + _RUN_PAGE_SIZE - 1) // _RUN_PAGE_SIZE
    page = min(page, max(1, pages))
    query = select(
        UtilityJob.id,
        UtilityJob.display_name,
        UtilityJob.created_at,
        UtilityJob.state,
        UtilityJob.total_items,
    ).where(*filters)
    if runs != "all":
        query = query.where(kind == runs)
    rows = await db.execute(
        query.order_by(UtilityJob.created_at.desc(), UtilityJob.id.desc())
        .offset((page - 1) * _RUN_PAGE_SIZE)
        .limit(_RUN_PAGE_SIZE)
    )
    return {"rows": rows.all(), "counts": counts, "pages": pages, "page": page, "filter": runs}


async def owned_job(db: AsyncSession, job_id: str, owner: int) -> UtilityJob | None:
    job = await db.get(UtilityJob, job_id)
    if (
        job
        and job.job_type == JobType.METADATA_ENRICHMENT
        and json.loads(job.config).get("owner") == owner
    ):
        return job
    return None


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="metadata-enrichment-whole-v1")


def _apply_id(job: UtilityJob) -> str:
    return hashlib.sha256(f"apply-enrichment:{job.id}".encode()).hexdigest()[:32]


def _retry_id(job: UtilityJob) -> str:
    return hashlib.sha256(f"retry-enrichment:{job.id}".encode()).hexdigest()[:32]


@dataclass
class _Review:
    targets: list[dict[str, Any]] = field(default_factory=list)
    values: int = 0
    digest: str = ""
    counts: Counter[str] = field(default_factory=Counter)
    records: list[dict[str, Any]] = field(default_factory=list)
    overlapping: bool = False
    deferred_ids: list[int] = field(default_factory=list)
    retry_at: datetime | None = None

    def include(
        self,
        config: dict[str, Any],
        target: dict[str, Any],
        state: str,
        record: dict[str, Any],
        page: int,
        result: ResultFilter,
    ) -> None:
        categories = _categories(state, record, config["mode"] == "apply")
        if config.get("online_source") and record.get("deferred_until"):
            # Count the entire review, not just the visible page. Never trust a posted ID.
            self.deferred_ids.append(target["id"])
            due = datetime.fromisoformat(record["deferred_until"])
            self.retry_at = max(self.retry_at, due) if self.retry_at else due
            categories.append("deferred")
            if "attention" not in categories:
                categories.append("attention")
        self.overlapping |= len(categories) > 1
        self.counts.update(["all", *categories])
        if result != "all" and result not in categories:
            return
        if not (page - 1) * PAGE_SIZE < self.counts[result] <= page * PAGE_SIZE:
            return
        if not record:
            record = {
                "label": target["label"],
                "notice": "Could not finish this record. Preview again."
                if state == ItemState.FAILED
                else "Not processed.",
            }
        record["series_id"] = target.get("series_id", config.get("series_id"))
        record["library_target"] = target["id"]
        if "series_titles" in config:
            record["series_title"] = config["series_titles"][str(target["series_id"])]
        if result in ("unmatched", "check_match"):
            record["review_issue_id"] = None if record["match_review"]["series"] else target["id"]
        self.records.append(record)


def _categories(state: str, record: dict[str, Any], applying: bool) -> list[str]:
    if state == ItemState.FAILED:
        return ["failed"]
    if state not in (ItemState.COMPLETED, ItemState.SKIPPED):
        return ["unfinished"]
    if "profile_result" in record:
        return [record["profile_result"]]
    categories = []
    if record.get("proposals"):
        categories.append("updated" if applying else "suggestions")
    if not applying and record.get("link_options"):
        categories.append("links")
    elif record.get("outcome") == Decision.UNCHANGED or (
        # Historical receipts predate typed field decisions.
        "outcome" not in record
        and record.get("notice") in (NO_ELIGIBLE_GAPS, NO_LOCAL_VALUES, NO_OFFLINE_VALUES)
    ):
        categories.append("unchanged")
    elif record.get("notice") or not categories:
        categories.append("attention")
    if not applying and (review := record.get("match_review")):
        categories.append(review["kind"])
    return categories


async def _review(
    db: AsyncSession,
    job: UtilityJob,
    config: dict[str, Any],
    *,
    page: int | None = None,
    result: ResultFilter = "all",
) -> _Review:
    review = _Review()
    evidence = hashlib.sha256(job.config.encode())
    query = (
        select(
            UtilityJobItem.id,
            UtilityJobItem.item_index,
            UtilityJobItem.state,
            UtilityJobItem.after_state,
        )
        .where(UtilityJobItem.job_id == job.id)
        .order_by(UtilityJobItem.item_index)
        .execution_options(yield_per=250)
    )
    if page is None:
        query = query.where(UtilityJobItem.state == ItemState.COMPLETED)
    rows = await db.stream(query)
    async for item_id, index, state, raw in rows:
        target = config["targets"][index]
        record = (
            json.loads(raw) if raw and state in (ItemState.COMPLETED, ItemState.SKIPPED) else {}
        )
        # Sign every completed receipt in its original order, regardless of the displayed page.
        if (
            state == ItemState.COMPLETED
            and raw
            and (config.get("character_appearances") or config.get("creator_credits"))
        ):
            review.values += record["credits_added"]
        elif (
            state == ItemState.COMPLETED
            and raw
            and not (config.get("character_profiles") or config.get("creator_profiles"))
        ):
            evidence.update(raw.encode())
            review.values += len(record["proposals"])
            if page is None:
                review.targets.append({**target, "fingerprint": record["fingerprint"]})
        if page is None:
            continue
        if (
            record
            and job.state == JobState.COMPLETED
            and config["mode"] == "preview"
            and not config.get("recheck")
        ):
            record["source_item"] = item_id
        review.include(config, target, state, record, page, result)
    # Cancelling before dispatch leaves the frozen targets but no queue items.
    if page is not None and not review.counts:
        for target in config["targets"]:
            review.include(config, target, ItemState.PENDING, {}, page, result)
    review.digest = evidence.hexdigest()
    return review


def _page_proof(
    job: UtilityJob, config: dict[str, Any], review: _Review, result: ResultFilter, page: int
) -> str | None:
    # A receipt can contain fewer targets than the preview. Always repeat the original page.
    source = config.get("recheck")
    if source:
        if "items" not in source:
            return None
    elif (
        result in _MATCH_FILTERS
        and job.state == JobState.COMPLETED
        and config["mode"] == "preview"
        and len(review.records) > 1
    ):
        source = {
            "job_id": job.id,
            "result": result,
            "page": page,
            "items": [record["source_item"] for record in review.records],
        }
    else:
        return None
    return _signer().dumps(["recheck-page", config["owner"], source])


async def queue_recheck(
    db: AsyncSession,
    manager: JobQueueManager,
    job: UtilityJob,
    name: str,
    source_item: str,
    source_page: str,
    result: ResultFilter,
    page: int,
) -> UtilityJob:
    """Revisit one row or a signed match page without inheriting live access."""
    config = json.loads(job.config)
    if (
        job.state != JobState.COMPLETED
        or config["mode"] != "preview"
        or config.get("recheck")
        or bool(source_item) == bool(source_page)
    ):
        raise ValueError("Choose one record or one page of a completed preview.")
    source: dict[str, Any] = {"job_id": job.id, "result": result, "page": page}
    if source_page:
        try:
            kind, owner, saved = _signer().loads(source_page)
        except BadSignature as exc:
            raise ValueError("Invalid match page.") from exc
        if kind != "recheck-page" or owner != config["owner"] or result not in _MATCH_FILTERS:
            raise ValueError("Invalid match page.")
        ids = saved["items"]
        source["items"] = ids
        if saved != source or not 2 <= len(ids) <= PAGE_SIZE:
            raise ValueError("The match page changed.")
    else:
        ids = [source_item]
        source["item"] = source_item

    items = (
        await db.scalars(
            select(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id, UtilityJobItem.id.in_(ids))
            .order_by(UtilityJobItem.item_index)
        )
    ).all()
    if [item.id for item in items] != ids:
        raise ValueError("The original selection is unavailable.")
    targets = []
    titles = {}
    sid = config.get("series_id")
    title = config["title"]
    for item in items:
        if (
            item.state not in (ItemState.COMPLETED, ItemState.SKIPPED)
            or not item.after_state
            or not 0 <= item.item_index < len(config["targets"])
        ):
            raise ValueError("The original record is unavailable.")
        record = json.loads(item.after_state)
        target = config["targets"][item.item_index]
        allowed = set(_categories(item.state, record, False)) & _MATCH_FILTERS
        if result not in allowed and not (result == "all" and "links" in allowed):
            raise ValueError("Select a provider link or match to review.")
        if record.get("target") != target["id"]:
            raise ValueError("The saved target changed.")
        targets.append(target)
        if source_item:
            sid = target.get("series_id", sid)
            title = config.get("series_titles", {}).get(str(sid), title)
            if target["id"]:
                title = f"{title} {record['label']}"
        elif "series_titles" in config:
            key = str(target["series_id"])
            titles[key] = config["series_titles"][key]
    if source_page:
        title = f"{title} ({len(targets)} records)"
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        f"Recheck metadata: {title}",
        {
            "mode": "preview",
            "owner": config["owner"],
            "series_id": sid,
            **({"series_titles": titles} if titles else {}),
            "publisher_id": config.get("publisher_id"),
            "title": title,
            "owned_only": config.get("owned_only", False),
            "groups": config.get("groups", "all"),
            "refresh_mode": config.get("refresh_mode"),
            "catalog": config.get("catalog", "all"),
            "targets": targets,
            "recheck": source,
        },
        name,
    )


async def queue_apply(
    db: AsyncSession, manager: JobQueueManager, job: UtilityJob, token: str, name: str
) -> UtilityJob:
    config = json.loads(job.config)
    if config["mode"] != "preview" or job.state != JobState.COMPLETED:
        raise ValueError("Review a completed preview first.")
    review = await _review(db, job, config)
    try:
        proof = _signer().loads(token, max_age=900)
    except BadSignature:
        proof = None
    if not review.values or proof != [job.id, config["owner"], review.digest]:
        raise ValueError("The preview expired or changed. Reload it before applying.")
    key = _apply_id(job)
    existing = await db.get(UtilityJob, key)
    if existing:
        return existing
    label = "Refresh owned issues" if config.get("owned_only") else "Refresh metadata"
    if config.get("recheck"):
        label = "Refresh records" if "items" in config["recheck"] else "Refresh record"
    elif config.get("publisher_id"):
        label = "Refresh publisher"
    elif config.get("selected_ids"):
        label = "Refresh selected issues"
    config.pop("online_source", None)
    config.pop("online_revision", None)
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        "Refresh library metadata"
        if config.get("whole_library")
        else f"{label}: {config['title']}",
        {**config, "mode": "apply", "targets": review.targets, "preview_id": job.id},
        name,
        job_id=key,
    )


@dataclass(frozen=True)
class _RetryState:
    existing_id: str | None = None
    wait_until: datetime | None = None
    needs_settings: bool = False


async def _retry_state(
    db: AsyncSession, job: UtilityJob, config: dict[str, Any], review: _Review
) -> _RetryState | None:
    if (
        job.state != JobState.COMPLETED
        or config["mode"] != "preview"
        or not review.deferred_ids
        or not config.get("selected_ids")
        or config.get("catalog") != EnrichmentCatalog.LOCAL_CACHED
        or not set(review.deferred_ids).issubset(config["selected_ids"])
    ):
        return None
    existing = await db.get(UtilityJob, _retry_id(job))
    if existing:
        return _RetryState(existing_id=existing.id)
    source = config["online_source"]
    policies = cached_policies(await read_source_policies(db))
    if not any(p.source == source and p.revision == config["online_revision"] for p in policies):
        return _RetryState(needs_settings=True)
    # Read only the current hold. Normal account admission still runs on every lookup.
    account = await db.scalar(
        select(MetadataSourceAccount).where(MetadataSourceAccount.source == source)
    )
    due = review.retry_at
    if account:
        if account.status == SourceStatus.AUTHENTICATION_FAILED:
            return _RetryState(needs_settings=True)
        due = max(d for d in (due, account.retry_at, account.lease_until) if d)
    return _RetryState(wait_until=due if due and due > datetime.now(UTC) else None)


async def queue_deferred_preview(
    db: AsyncSession, manager: JobQueueManager, job: UtilityJob, name: str
) -> UtilityJob:
    config = json.loads(job.config)
    if not config.get("online_source") or not config.get("selected_ids"):
        raise ValueError("Only selected online previews can have deferred lookups.")
    review = await _review(db, job, config, page=1, result="deferred")
    retry = await _retry_state(db, job, config, review)
    if not retry or retry.needs_settings or retry.wait_until:
        raise ValueError("Deferred lookups are not ready.")
    if retry.existing_id:
        existing = await owned_job(db, retry.existing_id, config["owner"])
        if existing:
            return existing
        raise ValueError("Retry no longer available.")
    queued = await queue_preview(
        db,
        manager,
        config["series_id"],
        config["owner"],
        name,
        issue_ids=review.deferred_ids,
        owned_only=config["owned_only"],
        fields=EnrichmentFields.parse(config["groups"], mode=config.get("refresh_mode")),
        catalog=EnrichmentCatalog.LOCAL_CACHED,
        online_source=config["online_source"],
        retry_of=job,
    )
    if queued is None:
        raise ValueError("Nothing left to retry.")
    return queued


async def _check_record_links(db: AsyncSession, records: list[dict[str, Any]]) -> None:
    # Saved results outlive library records. Check just the visible page against
    # its original parents; target zero is the series itself, not a missing issue.
    targets = [(r["series_id"], r["library_target"]) for r in records]
    if not targets:
        return
    series_ids = [sid for sid, iid in targets if iid == 0]
    issue_ids = [iid for _, iid in targets if iid]
    query = (
        select(Series.id, literal(0))
        .where(Series.id.in_(series_ids))
        .union_all(select(Issue.series_id, Issue.id).where(Issue.id.in_(issue_ids)))
    )
    available = set((await db.execute(query)).tuples())
    for record, pair in zip(records, targets, strict=True):
        if pair not in available:
            record["library_target"] = None


def _recheck_summary(record: dict[str, Any]) -> str:
    count = len(record.get("proposals", []))
    parts = [f"{count} suggestion{'s' if count != 1 else ''}."] if count else []
    if match := record.get("match_review"):
        parts.append("Unmatched." if match["kind"] == "unmatched" else "Check match.")
    elif record.get("link_options"):
        parts.append("Review links.")
    elif notice := record.get("notice"):
        parts.append(notice)
    return " ".join(parts) or "Needs attention."


async def _show_last_rechecks(
    db: AsyncSession, job_id: str, owner: int, records: list[dict[str, Any]], result: ResultFilter
) -> None:
    pending = {
        r["source_item"]: r
        for r in records
        if r.get("source_item") and (r.get("link_options") or result in _MATCH_FILTERS)
    }
    if not pending:
        return

    # Page and single rechecks overlap. Match original queue items, not labels or issue
    # numbers (even the series targets all use ID 0), newest completed preview first.
    query = (
        select(UtilityJob.id, UtilityJob.completed_at, _JOB_CONFIG["recheck"])
        .where(
            UtilityJob.job_type == JobType.METADATA_ENRICHMENT,
            UtilityJob.state == JobState.COMPLETED,
            _JOB_CONFIG["owner"].as_integer() == owner,
            _JOB_CONFIG["mode"].as_string() == "preview",
            _JOB_CONFIG[("recheck", "job_id")].as_string() == job_id,
        )
        .order_by(
            UtilityJob.completed_at.desc().nulls_last(),
            UtilityJob.created_at.desc(),
            UtilityJob.id.desc(),
        )
        .execution_options(yield_per=PAGE_SIZE)
    )
    latest = {}
    rows = await db.stream(query)
    try:
        async for child, completed, source in rows:
            for index, key in enumerate(source.get("items", [source.get("item")])):
                if original := pending.pop(key, None):
                    latest[child, index] = original, completed
            if not pending:
                break
    finally:
        await rows.close()
    if not latest:
        return

    # Read only the selected receipts, never the proposals from every historical run.
    item = UtilityJobItem
    receipts = await db.execute(
        select(item.job_id, item.item_index, item.after_state).where(
            tuple_(item.job_id, item.item_index).in_(list(latest)),
            item.state.in_((ItemState.COMPLETED, ItemState.SKIPPED)),
        )
    )
    for child, index, raw in receipts:
        original, completed = latest[child, index]
        record = json.loads(raw or "{}")
        if record.get("target") == original["target"]:
            original["last_recheck"] = {
                "job_id": child,
                "completed": completed,
                "summary": _recheck_summary(record),
            }


async def job_view(
    db: AsyncSession, job: UtilityJob, page: int, result: ResultFilter = "all"
) -> dict[str, Any]:
    config = json.loads(job.config)
    applying = config["mode"] == "apply"
    profiles = config.get("character_profiles") or config.get("creator_profiles")
    discovery = config.get("character_appearances") or config.get("creator_credits")
    character_path = None
    if profiles or discovery:
        kind = "appearances" if discovery else "characters"
        if config.get("creator_credits"):
            kind = "creator-credits"
        elif config.get("creator_profiles"):
            kind = "creators"
        scope = (
            "scope=library" if config.get("whole_library") else f"series_id={config['series_id']}"
        )
        character_path = f"/utilities/enrich-metadata/{kind}?{scope}"
        if discovery or config.get("creator_profiles"):
            character_path += f"&source={discovery or config['creator_profiles']}"
        if config.get("missing_coverage"):
            character_path += "&coverage=missing"
        if config.get("refresh_profiles"):
            character_path += "&mode=refresh"
    total = len(config["targets"])
    done = (job.completed_items or 0) + (job.skipped_items or 0) + (job.failed_items or 0)
    token = None
    applied_id = None
    review = _Review()
    if job.is_terminal:
        review = await _review(db, job, config, page=page, result=result)
        if not character_path and result not in _MATCH_FILTERS:
            await _check_record_links(db, review.records)
        if not applying and (result == "all" or result in _MATCH_FILTERS):
            await _show_last_rechecks(db, job.id, config["owner"], review.records, result)
        if not applying and review.values and job.state == JobState.COMPLETED:
            if await db.get(UtilityJob, _apply_id(job)):
                applied_id = _apply_id(job)
            elif result in ("all", "suggestions") and review.records:
                token = _signer().dumps([job.id, config["owner"], review.digest])
    return {
        "job": job,
        "recheck": config.get("recheck"),
        "source_page": _page_proof(job, config, review, result, page),
        "single_issue": bool(config.get("recheck") and config["targets"][0]["id"]),
        "applying": applying,
        "character_profiles": config.get("character_profiles", False),
        "creator_profiles": config.get("creator_profiles"),
        "creator_credits": config.get("creator_credits"),
        "refresh_profiles": config.get("refresh_profiles", False),
        "character_appearances": config.get("character_appearances"),
        "character_path": character_path,
        "title": config["title"],
        "owned_only": config.get("owned_only", False),
        "selected_ids": config.get("selected_ids", []),
        "online_label": SOURCE_LABELS[MetadataSource(config["online_source"])]
        if config.get("online_source")
        else None,
        "fields": EnrichmentFields.parse(
            config.get("groups", "all"), mode=config.get("refresh_mode")
        ),
        "catalog": EnrichmentCatalog(config.get("catalog", "all")),
        "series_id": config.get("series_id"),
        "publisher_id": config.get("publisher_id"),
        "whole_library": config.get("whole_library", False),
        "total": total,
        "apply_records": review.counts["suggestions"],
        "done": done,
        "count": review.counts["updated"] if profiles else review.values,
        "page": page,
        "result": result,
        "result_counts": review.counts,
        "retry": await _retry_state(db, job, config, review) if result == "deferred" else None,
        "overlapping": review.overlapping,
        "total_pages": (review.counts[result] + PAGE_SIZE - 1) // PAGE_SIZE,
        "multiple_pages": total > PAGE_SIZE,
        "records": review.records,
        "preview_token": token,
        "applied_id": applied_id,
    }
