"""Network-first catalog discovery and atomic, targeted story-arc adoption."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import false, select, update
from sqlalchemy.exc import IntegrityError

from pullbox.core.issue_numbers import parse_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.models.library import LibraryFile
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcExternalIdentity,
    StoryArcLifecycle,
    StoryArcResolutionState,
    StoryArcSourceKind,
)
from pullbox.services.metadata_arc_baselines import persist_arc_metadata
from pullbox.services.metadata_arc_catalog import (
    MAX_CATALOG_MEMBERS,
    MAX_CATALOG_PARENTS,
    project_source_arc_catalog,
)
from pullbox.services.metadata_arc_refresh import ArcMetadataRefresh, require_arc_refresh_state
from pullbox.services.metadata_assembly import MetadataAssemblyError
from pullbox.services.metadata_baselines import MetadataBaselineConflictError
from pullbox.services.story_arc_catalog_evidence import (
    record_catalog_crosswalks,
    require_crosswalk_ownership,
)
from pullbox.services.story_arc_catalog_identity import (
    catalog_owners,
    require_catalog_source_revision,
)
from pullbox.services.story_arc_catalog_persistence import (
    attach_arc_identity,
    canonical_root,
    publisher_id,
    seed_members,
)
from pullbox.services.story_arc_catalog_placement import initialize_catalog_placements
from pullbox.services.story_arc_catalog_types import (
    PreservedCatalogIssue,
    StoryArcCatalogError,
    StoryArcCatalogPreview,
    StoryArcCatalogRefreshPreview,
    StoryArcCatalogRefreshResult,
    UnnumberedGcdChapter,
    catalog_provider_id,
    catalog_snapshot,
    snapshot_fingerprint,
)
from pullbox.services.story_arc_placement_integration import (
    STORY_ARC_PLACEMENT_POLICY_SCHEMA_VERSION,
    StoryArcPlacementIntegrationError,
    StoryArcPlacementPolicyInput,
    validate_story_arc_placement_policy_input,
)
from pullbox.services.story_arc_service import StoryArcService
from pullbox.services.story_arc_sync_queue import enqueue_story_arc_sync_work

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.issue import Issue
    from pullbox.providers.base import IssueMetadata, SeriesMetadata
    from pullbox.providers.story_arcs import StoryArcMetadata, StoryArcSearchResult

__all__ = [
    "MAX_CATALOG_MEMBERS",
    "MAX_CATALOG_PARENTS",
    "StoryArcCatalogError",
    "StoryArcCatalogPreview",
    "StoryArcCatalogRefreshPreview",
    "StoryArcCatalogRefreshResult",
    "StoryArcCatalogService",
]


class _CatalogProvider(Protocol):
    async def search_story_arcs_page(
        self, query: str, *, limit: int = 20, offset: int = 0
    ) -> tuple[list[StoryArcSearchResult], int]: ...
    async def get_story_arc(self, provider_id: str) -> StoryArcMetadata: ...
    async def get_story_arc_issues(
        self, issue_provider_ids: Sequence[str]
    ) -> list[IssueMetadata]: ...
    async def get_series(self, provider_id: str) -> SeriesMetadata: ...


class StoryArcCatalogService:
    """Fetch before opening a writer; flush within the caller's transaction only.

    Never fetch full parent catalogs, toggle parent monitoring, mutate files, or
    dispatch searches. UI adapters commit adoption before scheduling acquisition.
    """

    def __init__(
        self,
        provider: _CatalogProvider | None = None,
        *,
        source: MetadataSource = MetadataSource.COMICVINE_API,
        source_revision: int | None = None,
    ) -> None:
        self.provider = provider
        self.source = source
        self.source_revision = source_revision
        self.domain = StoryArcService()

    async def search(
        self, query: str, *, limit: int = 20, offset: int = 0
    ) -> tuple[list[StoryArcSearchResult], int]:
        if self.provider is None:
            raise StoryArcCatalogError("provider_required", "Use the source registry to search")
        return await self.provider.search_story_arcs_page(query, limit=limit, offset=offset)

    async def find_existing(
        self, session: AsyncSession, provider_ids: Sequence[str]
    ) -> dict[str, int]:
        return await catalog_owners(
            session, MetadataEntityKind.STORY_ARC, provider_ids, self.source
        )

    async def preview(
        self, provider_id: str, *, known_series_provider_ids: Collection[str] = ()
    ) -> StoryArcCatalogPreview:
        if self.provider is None:
            raise StoryArcCatalogError("provider_required", "Use the source registry to preview")
        catalog_provider_id(provider_id, self.source)
        metadata = await self.provider.get_story_arc(provider_id)
        if metadata.provider_id != provider_id:
            raise StoryArcCatalogError(
                "identity_conflict", "Provider returned a different story arc"
            )
        ids = metadata.issue_provider_ids
        self._validate_ids(ids, self.source)
        preview = StoryArcCatalogPreview(
            metadata=metadata,
            issues=(),
            series=(),
            fingerprint="",
            source=self.source,
            source_revision=self.source_revision,
        )
        if metadata.membership_complete:
            issues = tuple(await self.provider.get_story_arc_issues(ids)) if ids else ()
            self._validate_hydration(ids, issues, self.source)
            parent_ids = tuple(dict.fromkeys(issue.series_provider_id for issue in issues))
            if len(parent_ids) > MAX_CATALOG_PARENTS:
                raise StoryArcCatalogError(
                    "catalog_limit_exceeded", "This arc exceeds the supported parent-series limit"
                )
            parents = []
            for parent_id in parent_ids:
                if parent_id in known_series_provider_ids:
                    continue
                parent = await self.provider.get_series(parent_id)
                catalog_provider_id(parent.provider_id, self.source)
                if parent.provider_id != parent_id or not parent.title.strip():
                    raise StoryArcCatalogError(
                        "identity_conflict", "Provider returned a different parent series"
                    )
                parents.append(parent)
            preview = replace(preview, issues=issues, series=tuple(parents))
        return replace(preview, fingerprint=snapshot_fingerprint(preview))

    async def add(
        self,
        session: AsyncSession,
        preview: StoryArcCatalogPreview,
        *,
        ordered_issue_provider_ids: Sequence[str],
        library_root_id: int,
        monitored: bool = False,
        search_missing: bool = False,
        include_upcoming: bool = False,
        placement_policy: StoryArcPlacementPolicyInput | None = None,
        skipped_issue_provider_ids: Collection[str] = (),
    ) -> StoryArc:
        self._validate_preview(preview)
        order = tuple(ordered_issue_provider_ids)
        if len(order) != len(set(order)) or set(order) != set(preview.metadata.issue_provider_ids):
            raise StoryArcCatalogError(
                "invalid_order", "Review a complete, nonduplicated member order"
            )
        if not set(skipped_issue_provider_ids).issubset(order):
            raise StoryArcCatalogError(
                "invalid_skip", "Skipped members must belong to the reviewed arc"
            )
        root = await canonical_root(session, library_root_id)
        try:
            if placement_policy is None:
                from pullbox.services.story_arc_file_defaults import load_story_arc_file_defaults

                placement_policy = (await load_story_arc_file_defaults(session)).proposal()
            policy = await validate_story_arc_placement_policy_input(
                session,
                placement_policy,
                revision=1,
            )
        except StoryArcPlacementIntegrationError as exc:
            raise StoryArcCatalogError(exc.code, str(exc)) from exc
        if await self.find_existing(session, [preview.metadata.provider_id]):
            raise StoryArcCatalogError(
                "already_added", "This provider story arc is already in the library"
            )
        await self._enclose_savepoint(session)
        try:
            async with session.begin_nested():
                await require_catalog_source_revision(session, preview)
                await require_crosswalk_ownership(session, preview)
                existing_identity = await session.scalar(
                    select(StoryArcExternalIdentity.id).where(
                        StoryArcExternalIdentity.source == preview.source.identity_namespace.value,
                        StoryArcExternalIdentity.namespace == "story_arc",
                        StoryArcExternalIdentity.external_id == preview.metadata.provider_id,
                    )
                )
                if existing_identity is not None:
                    raise StoryArcCatalogError(
                        "identity_conflict", "This provider story arc identity is already assigned"
                    )
                arc = await self.domain.create(
                    session,
                    name=preview.metadata.title,
                    description=preview.metadata.description,
                    monitored=monitored,
                    search_missing=search_missing,
                    include_upcoming=include_upcoming,
                    sync_enabled=policy.synchronize,
                    source_kind=StoryArcSourceKind.PROVIDER,
                )
                arc.comicvine_url = (
                    preview.metadata.comicvine_url
                    if preview.source.identity_namespace is IdentityNamespace.COMICVINE
                    else None
                )
                arc.cover_url = preview.metadata.cover_url
                arc.publisher_id = await publisher_id(session, preview.metadata.publisher)
                arc.target_library_root_id = policy.target_library_root_id
                arc.policy_schema_version = STORY_ARC_PLACEMENT_POLICY_SCHEMA_VERSION
                arc.policy_snapshot = policy.snapshot
                await attach_arc_identity(session, arc, preview)
                await persist_arc_metadata(session, arc, preview, created=True)
                issues = await seed_members(session, preview, root, order)
                await record_catalog_crosswalks(session, preview, seeded_issue_ids=issues.keys())
                for position, provider_id in enumerate(order, start=1):
                    member = await self._member(
                        session, arc, preview, issues.get(provider_id), provider_id, position
                    )
                    if provider_id in skipped_issue_provider_ids:
                        member.resolution_state = StoryArcResolutionState.SKIPPED
                        member.sync_eligible = False
                self._diagnostics(arc, preview, root.id, (), ())
                await session.flush()
                if arc.sync_enabled:
                    files = await session.scalars(
                        select(LibraryFile).where(
                            LibraryFile.issue_id.in_([issue.id for issue in issues.values()])
                        )
                    )
                    for library_file in files:
                        await enqueue_story_arc_sync_work(session, library_file)
                await initialize_catalog_placements(session, arc)
                return arc
        except (MetadataBaselineConflictError, MetadataAssemblyError) as exc:
            raise StoryArcCatalogError(
                "metadata_baseline_conflict",
                "Metadata baseline needs review; preview the arc again",
            ) from exc
        except IntegrityError as exc:
            raise StoryArcCatalogError(
                "identity_conflict", "Catalog identities changed; refresh the preview"
            ) from exc

    async def preview_refresh(
        self, session: AsyncSession, story_arc_id: int, preview: StoryArcCatalogPreview
    ) -> StoryArcCatalogRefreshPreview:
        self._validate_preview(preview)
        arc = await self._arc(session, story_arc_id, preview)
        from pullbox.services.metadata_arc_commands import saved_arc_source

        origin = saved_arc_source(arc)
        if arc.diagnostics.get("catalog_detached") or (
            origin and origin.source.identity_namespace != preview.source.identity_namespace
        ):
            raise StoryArcCatalogError(
                "linked_catalog_review",
                "Use Review chapter changes on the Story Arc to compare this linked provider. "
                "The original chapter catalog has not been replaced.",
            )
        rows = list(
            (
                await session.scalars(
                    select(IssueStoryArc)
                    .where(IssueStoryArc.story_arc_id == arc.id)
                    .order_by(
                        IssueStoryArc.sequence_number,
                        IssueStoryArc.source_ordinal,
                        IssueStoryArc.id,
                    )
                )
            ).all()
        )
        existing = {
            row.source_issue_id
            for row in rows
            if row.source_kind is StoryArcSourceKind.PROVIDER
            and row.source_arc_id == preview.metadata.provider_id
            and row.evidence.get("provider", "comicvine") == preview.source.identity_namespace.value
        }
        owners = await catalog_owners(
            session, MetadataEntityKind.ISSUE, preview.metadata.issue_provider_ids, preview.source
        )
        member_issue_ids = {row.issue_id for row in rows if row.issue_id is not None}
        represented_ids = existing | {
            key for key, owner in owners.items() if owner in member_issue_ids
        }
        incoming = set(preview.metadata.issue_provider_ids)
        return StoryArcCatalogRefreshPreview(
            arc.id,
            arc.revision,
            tuple(
                value
                for value in preview.metadata.issue_provider_ids
                if value not in represented_ids
            ),
            tuple(
                PreservedCatalogIssue(
                    row.source_issue_id,
                    row.source_series_name,
                    row.source_issue_number_text,
                    row.source_issue_title,
                )
                for row in rows
                if row.source_issue_id in existing
                and row.source_kind is StoryArcSourceKind.PROVIDER
                and row.source_arc_id == preview.metadata.provider_id
                and row.evidence.get("provider", "comicvine")
                == preview.source.identity_namespace.value
                and row.source_issue_id not in incoming
                and row.source_issue_id is not None
            ),
        )

    async def refresh(
        self,
        session: AsyncSession,
        story_arc_id: int,
        preview: StoryArcCatalogPreview,
        *,
        expected_revision: int,
        library_root_id: int | None = None,
        replace_metadata: bool = True,
        metadata_refresh: ArcMetadataRefresh | None = None,
    ) -> StoryArcCatalogRefreshResult:
        if metadata_refresh is not None and metadata_refresh.before.entity.local_id != story_arc_id:
            raise StoryArcCatalogError("metadata_changed", "Story arc changed; refresh the review")
        delta = await self.preview_refresh(session, story_arc_id, preview)
        if isinstance(expected_revision, bool) or delta.revision != expected_revision:
            raise StoryArcCatalogError("revision_conflict", "Story arc changed; refresh the review")
        arc = await self._arc(session, story_arc_id, preview)
        catalog = arc.diagnostics.get("provider_catalog", {})
        root_id = catalog.get("canonical_library_root_id")
        if root_id is None:
            root_id = library_root_id
        root = await canonical_root(session, root_id)
        await self._enclose_savepoint(session)
        try:
            async with session.begin_nested():
                if metadata_refresh is not None:
                    await require_arc_refresh_state(session, metadata_refresh)
                await require_catalog_source_revision(session, preview)
                await require_crosswalk_ownership(session, preview)
                claimed = await session.execute(
                    update(StoryArc)
                    .where(StoryArc.id == arc.id, StoryArc.revision == expected_revision)
                    .values(revision=expected_revision + 1)
                )
                if claimed.rowcount != 1:  # type: ignore[attr-defined]
                    raise StoryArcCatalogError(
                        "revision_conflict", "Story arc changed; refresh the review"
                    )
                await attach_arc_identity(session, arc, preview)
                await persist_arc_metadata(
                    session,
                    arc,
                    preview,
                    created=False,
                    replace_managed=replace_metadata,
                    candidates=metadata_refresh.fetched.candidates if metadata_refresh else None,
                )
                rows = list(
                    (
                        await session.scalars(
                            select(IssueStoryArc).where(IssueStoryArc.story_arc_id == arc.id)
                        )
                    ).all()
                )
                held_ids = {
                    row.source_issue_id
                    for row in rows
                    if row.source_kind is StoryArcSourceKind.PROVIDER
                    and row.evidence.get("provider") == preview.source.identity_namespace.value
                    and row.issue_id is None
                    and row.evidence.get("unnumbered_gcd_chapter") is True
                    and row.source_arc_id == preview.metadata.provider_id
                }
                issues = await seed_members(
                    session,
                    preview,
                    root,
                    [key for key in preview.metadata.issue_provider_ids if key not in held_ids],
                )
                await record_catalog_crosswalks(session, preview, seeded_issue_ids=issues.keys())
                position = max((row.sequence_number for row in rows), default=0)
                for row in rows:
                    if (
                        row.source_kind is StoryArcSourceKind.PROVIDER
                        and row.source_arc_id == preview.metadata.provider_id
                        and row.evidence.get("provider", "comicvine")
                        == preview.source.identity_namespace.value
                        and row.source_issue_id in issues
                        and row.issue_id is not None
                        and row.issue_id != issues[row.source_issue_id].id
                    ):
                        raise StoryArcCatalogError(
                            "identity_conflict",
                            "Membership disagrees with its exact provider identity",
                        )
                created = []
                for offset, provider_id in enumerate(delta.added_issue_provider_ids, start=1):
                    member = await self._member(
                        session,
                        arc,
                        preview,
                        issues.get(provider_id),
                        provider_id,
                        position + offset,
                    )
                    # Exact provider identity is sufficient for acquisition.
                    # Provider response order is not verified reading order, so
                    # keep placement paused until the user confirms this entry.
                    member.sync_eligible = False
                    member.evidence = {**member.evidence, "catalog_review_required": True}
                    created.append(member.id)
                pending = tuple(
                    row.id for row in rows if row.evidence.get("catalog_review_required") is True
                ) + tuple(created)
                if preview.source_evidence is None:
                    arc.cover_url = preview.metadata.cover_url
                self._diagnostics(arc, preview, root.id, delta.removed_issue_provider_ids, pending)
                if metadata_refresh is not None:
                    arc.diagnostics = {
                        **arc.diagnostics,
                        "metadata_refresh": {
                            "checked_at": datetime.now(UTC).isoformat(),
                            "outcomes": [
                                item.model_dump(
                                    mode="json",
                                    include={"source", "status", "retry_after_seconds"},
                                )
                                for item in metadata_refresh.fetched.outcomes
                            ],
                        },
                    }
                await session.flush()
                return StoryArcCatalogRefreshResult(
                    arc, tuple(created), delta.removed_issue_provider_ids
                )
        except (MetadataBaselineConflictError, MetadataAssemblyError) as exc:
            raise StoryArcCatalogError(
                "metadata_baseline_conflict",
                "Metadata baseline needs review; preview the arc again",
            ) from exc
        except IntegrityError as exc:
            raise StoryArcCatalogError(
                "identity_conflict", "Catalog identities changed; refresh the preview"
            ) from exc

    async def _arc(
        self, session: AsyncSession, story_arc_id: int, preview: StoryArcCatalogPreview
    ) -> StoryArc:
        arc = await session.get(StoryArc, story_arc_id)
        if arc is None or arc.lifecycle is not StoryArcLifecycle.ACTIVE:
            raise StoryArcCatalogError("arc_unavailable", "Story arc is unavailable or archived")
        owners = await self.find_existing(session, [preview.metadata.provider_id])
        if owners.get(preview.metadata.provider_id) != arc.id:
            raise StoryArcCatalogError(
                "identity_conflict",
                "Story arc identity needs review; the snapshot has no matching current owner",
            )
        return arc

    async def _member(
        self,
        session: AsyncSession,
        arc: StoryArc,
        preview: StoryArcCatalogPreview,
        issue: Issue | None,
        provider_id: str,
        position: int,
    ) -> IssueStoryArc:
        metadata = next(value for value in preview.issues if value.provider_id == provider_id)
        unnumbered = isinstance(metadata, UnnumberedGcdChapter) and issue is None
        if issue is None and not unnumbered:
            raise StoryArcCatalogError("identity_conflict", "Arc member identity needs review")
        member = await self.domain.add_membership(
            session,
            arc.id,
            issue_id=issue.id if issue is not None else None,
            sequence_number=position,
            source_ordinal=preview.metadata.issue_provider_ids.index(provider_id) + 1,
            source_kind=StoryArcSourceKind.PROVIDER,
            source_issue_number_text=(issue.effective_issue_number_text if issue else "[nn]")
            if isinstance(metadata, UnnumberedGcdChapter)
            else metadata.issue_number_text or metadata.issue_number,
            gcd_unnumbered_chapter=unnumbered,
        )
        member.source_entry_id = provider_id
        member.source_issue_id = provider_id
        member.source_series_id = metadata.series_provider_id
        member.source_arc_id = preview.metadata.provider_id
        member.source_issue_title = metadata.title
        member.source_release_date_text = metadata.release_date
        parent = next(
            (value for value in preview.series if value.provider_id == metadata.series_provider_id),
            None,
        )
        if parent is not None:
            member.source_series_name = parent.title
            member.source_publisher = parent.publisher
        if not unnumbered:
            member.resolution_method = f"exact_{preview.source.identity_namespace.value}_id"
            member.resolution_confidence = 1.0
        member.evidence = {
            "provider": preview.source.identity_namespace.value,
            "snapshot_fingerprint": preview.fingerprint,
            "order_basis": preview.order_basis,
            "provider_response_ordinal": member.source_ordinal,
            **({"unnumbered_gcd_chapter": True} if unnumbered else {}),
            **(
                {"provider_designation": "[nn]"}
                if isinstance(metadata, UnnumberedGcdChapter)
                else {}
            ),
        }
        return member

    @staticmethod
    async def _enclose_savepoint(session: AsyncSession) -> None:
        """Keep SQLite's deferred BEGIN from committing the outer savepoint.

        Legacy sqlite3 transaction control starts BEGIN on DML, not SELECT or
        SAVEPOINT. This zero-row statement establishes the caller-owned outer
        transaction without changing records, so releasing our savepoint cannot
        commit the caller's work. PostgreSQL already encloses savepoints correctly.
        """
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(
                update(StoryArc).where(false()).values(revision=StoryArc.revision)
            )

    @staticmethod
    def _diagnostics(
        arc: StoryArc,
        preview: StoryArcCatalogPreview,
        root_id: int,
        removed: tuple[str, ...],
        pending: tuple[int, ...],
    ) -> None:
        arc.diagnostics = {
            **arc.diagnostics,
            "provider_refresh_error": None,
            "provider_catalog": {
                "schema_version": 1,
                "snapshot": catalog_snapshot(preview),
                "snapshot_fingerprint": preview.fingerprint,
                "order_basis": preview.order_basis,
                "fetched_at": datetime.now(UTC).isoformat(),
                "canonical_library_root_id": root_id,
                "removed_issue_provider_ids": list(removed),
                "pending_membership_ids": list(pending),
            },
        }

    @staticmethod
    def _validate_ids(
        ids: Sequence[str], source: MetadataSource = MetadataSource.COMICVINE_API
    ) -> None:
        if len(ids) > MAX_CATALOG_MEMBERS:
            raise StoryArcCatalogError(
                "catalog_limit_exceeded", "This arc exceeds the supported membership limit"
            )
        if len(ids) != len(set(ids)):
            raise StoryArcCatalogError(
                "identity_conflict", "Provider returned duplicate arc members"
            )
        for value in ids:
            catalog_provider_id(value, source)

    @staticmethod
    def _validate_hydration(
        ids: Sequence[str],
        issues: Sequence[IssueMetadata | UnnumberedGcdChapter],
        source: MetadataSource = MetadataSource.COMICVINE_API,
    ) -> None:
        if tuple(issue.provider_id for issue in issues) != tuple(ids):
            raise StoryArcCatalogError(
                "incomplete_hydration", "Provider did not hydrate the exact complete arc membership"
            )
        for issue in issues:
            catalog_provider_id(issue.series_provider_id, source)
            if isinstance(issue, UnnumberedGcdChapter):
                if source.identity_namespace is not IdentityNamespace.GCD:
                    raise StoryArcCatalogError(
                        "invalid_issue_number", "Arc member designation needs review"
                    )
                continue
            try:
                parse_issue_number_text(issue.issue_number_text or issue.issue_number)
            except ValueError as exc:
                raise StoryArcCatalogError(
                    "invalid_issue_number", "Provider returned an invalid exact issue number"
                ) from exc

    def _validate_preview(self, preview: StoryArcCatalogPreview) -> None:
        if preview.source_evidence is not None:
            if preview.source_revision is None:
                raise StoryArcCatalogError(
                    "source_changed", "Source snapshot needs a current policy revision"
                )
            projected = project_source_arc_catalog(preview.source_evidence, preview.source_revision)
            if catalog_snapshot(projected) != catalog_snapshot(preview):
                raise StoryArcCatalogError(
                    "snapshot_changed",
                    "Catalog projection disagrees with source evidence; preview the arc again",
                )
        if preview.source is not self.source:
            raise StoryArcCatalogError(
                "identity_conflict", "Catalog snapshot belongs to another source"
            )
        if snapshot_fingerprint(preview) != preview.fingerprint:
            raise StoryArcCatalogError(
                "snapshot_changed", "Catalog snapshot changed; review it again"
            )
        if not preview.membership_complete:
            raise StoryArcCatalogError(
                "incomplete_membership", "Provider membership is incomplete; nothing was added"
            )
        count = preview.metadata.declared_issue_count
        if (
            not preview.metadata.title.strip()
            or len(preview.metadata.title) > 500
            or (count is not None and (type(count) is not int or count != len(preview.issues)))
        ):
            raise StoryArcCatalogError(
                "incomplete_membership",
                "Provider profile and membership disagree; review the arc again",
            )
        parent_ids = [parent.provider_id for parent in preview.series]
        if len(parent_ids) != len(set(parent_ids)) or len(parent_ids) > MAX_CATALOG_PARENTS:
            raise StoryArcCatalogError(
                "identity_conflict", "Provider returned duplicate or excessive parent series"
            )
        required_parents = {issue.series_provider_id for issue in preview.issues}
        for parent in preview.series:
            catalog_provider_id(parent.provider_id, preview.source)
            if (
                parent.provider_id not in required_parents
                or not parent.title.strip()
                or len(parent.title) > 500
            ):
                raise StoryArcCatalogError(
                    "identity_conflict", "Provider returned an invalid parent series"
                )
        catalog_provider_id(preview.metadata.provider_id, preview.source)
        self._validate_ids(preview.metadata.issue_provider_ids, preview.source)
        self._validate_hydration(
            preview.metadata.issue_provider_ids, preview.issues, preview.source
        )
