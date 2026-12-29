"""Series service — CRUD operations and monitoring logic for series."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import func, select, update

from pullbox.core.events import EventBus, IssueWanted, SeriesAdded
from pullbox.core.exceptions import NotFoundError, ValidationError
from pullbox.core.library_file_ownership import (
    require_mutable_library_target,
)
from pullbox.core.library_naming import build_series_relative_path
from pullbox.core.library_policy import (
    load_effective_library_ingest_policy,
    load_library_naming_policy,
)
from pullbox.core.library_root_resolution import preferred_managed_root_id
from pullbox.core.operation_logging import committed_event
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.import_job import ImportJob, ImportSourceType
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import (
    IssueCatalogState,
    Series,
    SeriesStatus,
    SeriesStatusOverride,
    SeriesType,
)
from pullbox.providers.base import IssueSummary, SeriesMetadata
from pullbox.services.cover_cache_service import (
    cache_imported_series_cover,
    find_imported_series_cover,
    purge_series_cover_cache,
)
from pullbox.services.deletion_recovery import pending_deletion
from pullbox.services.issue_file_service import resolve_configured_utility_trash_dir
from pullbox.services.library_disposal import dispose_files, verify_files
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.library_rename_service import _sync_folder_records, staged_rename
from pullbox.services.library_root_management import validate_managed_library_root
from pullbox.services.metadata_writer_identity import ImportIdentityOrigin
from pullbox.services.naming_context import folder_context
from pullbox.services.rename_targets import check_target, occupied, rename_identity, source_root
from pullbox.services.series_delete_targets import (
    SeriesDeleteContext as SeriesDeleteContext,
)
from pullbox.services.series_delete_targets import (
    SeriesDeleteTarget as SeriesDeleteTarget,
)
from pullbox.services.series_delete_targets import (
    build_series_delete_context,
    build_series_delete_target,
    dedupe_existing_paths,
    reclaim_transient_series_folder,
)
from pullbox.services.story_arc_series_detachment import (
    check_series_arc_work,
    detach_series_arc_entries,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.metadata_identity import ExternalIdentityRef
    from pullbox.models.import_job import ImportedSeries
    from pullbox.services.deletion_preview import DeleteReview
    from pullbox.services.metadata_service import MetadataService

logger = structlog.get_logger(__name__)

CANCELLABLE_DOWNLOAD_STATES = frozenset(
    {
        DownloadState.QUEUED,
        DownloadState.SENT,
        DownloadState.DOWNLOADING,
        DownloadState.FINALIZING,
        DownloadState.PAUSED,
        DownloadState.RETRY_PENDING,
    }
)


async def want_auto_skipped_issues(
    session: AsyncSession, series_ids: list[int]
) -> list[tuple[int, int]]:
    """Return only issues actually transitioned by this monitoring action."""
    changed = await session.execute(
        update(Issue)
        .where(
            Issue.series_id.in_(series_ids),
            Issue.status == IssueStatus.SKIPPED,
            Issue.manual_skip.is_(False),
        )
        .values(status=IssueStatus.WANTED)
        .returning(Issue.id, Issue.series_id)
    )
    return [(issue_id, series_id) for issue_id, series_id in changed]


@dataclass(frozen=True, slots=True)
class SeriesDeletionResult:
    trashed: bool
    managed_files_deleted: int
    referenced_files_detached: int
    folder_removed: bool = False


@dataclass(frozen=True, slots=True)
class SeriesFolderCreationResult:
    """Exact directory ownership captured while assigning a Series path."""

    folder_path: Path
    ownership_boundary_path: Path
    created_directory_paths: tuple[Path, ...]
    created_directory_identities: tuple[tuple[Path, int, int], ...] = ()

    def ownership_payload(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "folder_path": str(self.folder_path),
            "ownership_boundary_path": str(self.ownership_boundary_path),
            "created_directory_paths": [str(path) for path in self.created_directory_paths],
        }


def _create_series_folder_directories(
    folder_path: Path,
    ownership_boundary_path: Path,
    *,
    exclusive_leaf: bool = False,
) -> tuple[Path, ...]:
    """Create and return only strict descendant directory segments created here."""
    relative = folder_path.relative_to(ownership_boundary_path)
    if not relative.parts:
        raise ValueError("Series folder cannot be the library root")
    boundary_resolved = ownership_boundary_path.resolve(strict=True)
    if not boundary_resolved.is_dir():
        raise NotADirectoryError(ownership_boundary_path)

    created: list[Path] = []
    current = ownership_boundary_path
    try:
        for segment in relative.parts:
            current /= segment
            current_created = False
            try:
                current.mkdir()
            except FileExistsError:
                if exclusive_leaf and current == folder_path:
                    raise
                if not current.is_dir():
                    raise
            else:
                current_created = True
            resolved_current = current.resolve(strict=True)
            resolved_relative = resolved_current.relative_to(boundary_resolved)
            if not resolved_relative.parts:
                raise ValueError("Series folder segment cannot resolve to the library root")
            if current_created:
                created.append(resolved_current)
    except (OSError, ValueError):
        for directory in reversed(created):
            try:
                directory.rmdir()
            except OSError:
                continue
        raise
    return tuple(created)


def rollback_series_folder_creation(result: SeriesFolderCreationResult) -> None:
    """Remove only still-owned, empty directories; never remove library contents."""
    for path, device, inode in reversed(result.created_directory_identities):
        try:
            if path.is_symlink() or path.resolve(strict=True) != path:
                continue
            path.relative_to(result.ownership_boundary_path)
            current = path.stat()
            if path != result.ownership_boundary_path and (current.st_dev, current.st_ino) == (
                device,
                inode,
            ):
                path.rmdir()
        except OSError:
            logger.debug("series_folder_rollback_retained_directory", path=str(path))
        except ValueError:
            logger.warning("series_folder_rollback_boundary_changed", path=str(path))


async def _create_series_folder_owned(
    folder_path: Path, root_path: Path, *, exclusive_leaf: bool
) -> SeriesFolderCreationResult:
    def create() -> SeriesFolderCreationResult:
        paths = _create_series_folder_directories(
            folder_path, root_path, exclusive_leaf=exclusive_leaf
        )
        return SeriesFolderCreationResult(
            folder_path.resolve(strict=True),
            root_path.resolve(strict=True),
            paths,
            tuple((path, stat.st_dev, stat.st_ino) for path in paths for stat in [path.stat()]),
        )

    # Cancellation cannot stop mkdir in a worker. Collect its receipt before cleanup.
    worker = asyncio.create_task(asyncio.to_thread(create))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled() and worker.exception() is None:
            rollback_series_folder_creation(worker.result())
        raise


def _targeted_import_folder_type_hint(
    series: Series,
    issue_summaries: list[IssueSummary],
) -> SeriesType | None:
    """Return source-only folder naming evidence for a standalone one-shot.

    ComicVine can model a one-shot as issue #1 of an otherwise standard volume.
    Keep that catalog classification intact, but retain an explicit source hint
    in the initial folder name when the selected volume contains only that item.
    """
    if series.series_type != SeriesType.STANDARD or series.issue_count != 1:
        return None
    if len(issue_summaries) != 1:
        return None
    return (
        SeriesType.ONE_SHOT if issue_summaries[0].issue_type.strip().lower() == "one_shot" else None
    )


async def _cancel_download_on_client(download: DownloadHistory, session: AsyncSession) -> None:
    """Best-effort cancellation on the download client.

    Failures are logged but never raised — the user's intent is to delete
    the series regardless of client state.
    """
    if not download.external_id:
        return

    from pullbox.composition.providers import register_download_clients
    from pullbox.providers.base import ProviderRegistry

    registry = ProviderRegistry()
    await register_download_clients(session, registry)

    is_torrent = download.download_client == DownloadClientType.QBITTORRENT
    client = registry.get_torrent_client() if is_torrent else registry.get_nzb_client()

    if not client:
        logger.warning(
            "cancel_no_client_configured",
            download_id=download.id,
            client_type=download.download_client,
        )
        return

    try:
        removed = await client.remove_download(download.external_id, delete_files=True)
        if removed:
            logger.info("download_cancelled_on_client", download_id=download.id)
        else:
            logger.info(
                "download_not_found_on_client",
                download_id=download.id,
                external_id=download.external_id,
            )
    except Exception:
        logger.exception("cancel_client_error", download_id=download.id)


class SeriesService:
    """Manages series lifecycle: add, update, search, delete.

    Args:
        metadata_service: For fetching ComicVine data when adding series.
        event_bus: For emitting domain events.
    """

    def __init__(
        self,
        metadata_service: MetadataService,
        event_bus: EventBus,
    ) -> None:
        self._metadata = metadata_service
        self._event_bus = event_bus

    async def add_from_comicvine(
        self,
        session: AsyncSession,
        comicvine_id: int,
        library_root_id: int | None = None,
        *,
        search_on_add: bool = False,
    ) -> Series:
        """Full workflow: fetch metadata, create series + publisher, fetch issues.

        When *search_on_add* is True, monitored is set to True and all issues
        are marked WANTED with an auto-search triggered.  When False, monitored
        stays False and all issues remain SKIPPED.

        When *library_root_id* is provided, a series folder is created on disk
        using the configured naming template.  Folder collisions are resolved
        by appending ``[cv-{comicvine_id}]``.
        """
        log = logger.bind(comicvine_id=comicvine_id, search_on_add=search_on_add)
        log.info("series_add_from_comicvine")

        series_meta, issue_summaries = await self.prefetch_comicvine_bundle(comicvine_id)
        return await self.add_from_comicvine_prefetched(
            session,
            comicvine_id=comicvine_id,
            library_root_id=library_root_id,
            search_on_add=search_on_add,
            series_meta=series_meta,
            issue_summaries=issue_summaries,
        )

    async def add_from_import_review_targeted(
        self,
        session: AsyncSession,
        *,
        import_series: ImportedSeries,
        library_root_id: int | None = None,
        search_on_add: bool = False,
        issue_summaries: list[IssueSummary],
    ) -> Series:
        """Create a series from import-review metadata and targeted issue rows only."""
        cv_id = import_series.user_selected_cv_id or import_series.cv_id
        if cv_id is None:
            msg = "ComicVine ID is required for targeted import review series creation"
            raise ValidationError(msg)
        title = import_series.cv_title or import_series.raw_series_name
        series_meta = SeriesMetadata(
            provider_id=str(cv_id),
            title=title,
            sort_title=title,
            year_start=getattr(import_series, "cv_year", None)
            or getattr(import_series, "raw_year", None),
            year_end=None,
            status=None,
            publisher=getattr(import_series, "cv_publisher", None),
            description=None,
            cover_url=None,
            issue_count=getattr(import_series, "cv_issue_count", None),
            comicvine_url=getattr(import_series, "cv_url", None),
        )
        # Step 2 may already have fetched the complete series record. Reuse it
        # before folder creation so type-aware naming has the same metadata as
        # the later hydration pass, without adding a cold ComicVine request.
        cached_lookup = getattr(type(self._metadata), "get_cached_series_metadata", None)
        if cached_lookup is not None:
            cached_meta = await cached_lookup(self._metadata, cv_id)
            if cached_meta is not None:
                series_meta = cached_meta
        identity_origin = ImportIdentityOrigin(import_series.id)
        series = await self._metadata.upsert_series_metadata(
            session,
            cv_id,
            series_meta,
            identity_origin=identity_origin,
        )
        series.monitored = search_on_add
        series.issue_catalog_state = IssueCatalogState.HYDRATING
        series.issue_catalog_error = None
        series.issue_catalog_last_synced_at = None
        series.issue_catalog_last_checked_at = None
        if series.metadata_source != "pullbox_catalog":
            series.metadata_source = "comicvine_partial"

        diagnostics = dict(import_series.diagnostics or {})
        diagnostics.pop("series_folder_ownership", None)
        if library_root_id is not None and not series.path:
            folder_creation = await self._create_series_folder(
                session,
                series,
                library_root_id,
                cv_id,
                folder_series_type=_targeted_import_folder_type_hint(series, issue_summaries),
            )
            diagnostics["series_folder_ownership"] = folder_creation.ownership_payload()
        import_series.diagnostics = diagnostics

        local_cover = (
            find_imported_series_cover(Path(import_series.source_folder))
            if import_series.source_folder
            else None
        )
        if local_cover is not None:
            source_type = await session.scalar(
                select(ImportJob.source_type).where(ImportJob.id == import_series.import_job_id)
            )
            if source_type == ImportSourceType.MYLAR3:
                diagnostics = dict(import_series.diagnostics or {})
                diagnostics.pop("cover_cache_ownership", None)
                cached_cover = await cache_imported_series_cover(session, series, local_cover)
                if (
                    cached_cover is not None
                    and cached_cover.artifact_created
                    and cached_cover.artifact_signature is not None
                ):
                    diagnostics["cover_cache_ownership"] = {
                        "schema_version": 1,
                        "base_path": str(cached_cover.covers_base),
                        "ownership_boundary_path": str(cached_cover.ownership_boundary_path),
                        "created_directory_paths": [
                            str(path) for path in cached_cover.created_directory_paths
                        ],
                        "artifact_path": str(cached_cover.path),
                        "artifact_signature": dict(cached_cover.artifact_signature),
                    }
                import_series.diagnostics = diagnostics

        if issue_summaries:
            await self._metadata.upsert_issue_summaries(
                session,
                series,
                issue_summaries,
                identity_origin=identity_origin,
            )
        await session.flush()
        return series

    async def hydrate_series_catalog(
        self,
        session: AsyncSession,
        series_id: int,
        *,
        search_on_add: bool | None = None,
    ) -> Series:
        """Fetch the full ComicVine issue catalog for a targeted import series."""
        series = await session.get(Series, series_id)
        if series is None:
            raise NotFoundError("Series", series_id)
        if series.comicvine_id is None:
            raise ValidationError("Series has no ComicVine ID")

        series.issue_catalog_state = IssueCatalogState.HYDRATING
        series.issue_catalog_error = None
        await session.flush()
        try:
            series_meta, issue_summaries = await self.prefetch_comicvine_bundle(
                int(series.comicvine_id)
            )
            hydrated = await self.add_from_comicvine_prefetched(
                session,
                comicvine_id=int(series.comicvine_id),
                library_root_id=preferred_managed_root_id(series),
                search_on_add=series.monitored if search_on_add is None else search_on_add,
                series_meta=series_meta,
                issue_summaries=issue_summaries,
            )
            return hydrated
        except Exception as exc:
            failed = await session.get(Series, series_id)
            if failed is not None:
                failed.issue_catalog_state = IssueCatalogState.FAILED
                failed.issue_catalog_error = str(exc)
                failed.issue_catalog_last_synced_at = None
                failed.issue_catalog_last_checked_at = None
                await session.flush()
            raise

    async def prefetch_comicvine_bundle(
        self,
        comicvine_id: int,
    ) -> tuple[SeriesMetadata, list[IssueSummary]]:
        """Fetch the remote series bundle ahead of the Step 4 writer lane."""
        series_meta, issue_summaries = await asyncio.gather(
            self._metadata.get_series_metadata(comicvine_id),
            self._metadata.get_issue_summaries_for_series(comicvine_id),
        )
        return series_meta, issue_summaries

    async def prefetch_comicvine_profiles(
        self,
        comicvine_ids: list[int],
    ) -> dict[int, SeriesMetadata]:
        """Fetch provider profiles in bulk before the slower issue-catalog pass."""
        return await self._metadata.get_series_metadata_batch(comicvine_ids)

    async def prefetch_comicvine_issue_catalogs(
        self,
        comicvine_ids: list[int],
    ) -> dict[int, list[IssueSummary]]:
        """Fetch and group issue catalogs for multiple imported series."""
        return await self._metadata.get_issue_catalog_batch(comicvine_ids)

    async def upsert_comicvine_profile(
        self,
        session: AsyncSession,
        comicvine_id: int,
        series_meta: SeriesMetadata,
    ) -> Series:
        """Persist visible profile fields without claiming catalog completion."""
        series = await self._metadata.upsert_series_metadata(session, comicvine_id, series_meta)
        await session.flush()
        return series

    async def add_from_comicvine_prefetched(
        self,
        session: AsyncSession,
        comicvine_id: int,
        library_root_id: int | None = None,
        *,
        search_on_add: bool = False,
        series_meta: SeriesMetadata,
        issue_summaries: list[IssueSummary],
    ) -> Series:
        """Persist a series using provider data fetched outside the write-heavy section."""
        log = logger.bind(comicvine_id=comicvine_id, search_on_add=search_on_add)
        log.info("series_add_from_comicvine_prefetched")

        # Create/update the durable records after provider work is already in hand.
        series = await self._metadata.upsert_series_metadata(
            session,
            comicvine_id,
            series_meta,
        )

        # Set monitoring — driven by search_on_add
        series.monitored = search_on_add

        # Create a series folder when a library root was selected and the
        # series does not already have a canonical library location.
        if library_root_id is not None and not series.path:
            await self._create_series_folder(
                session,
                series,
                library_root_id,
                comicvine_id,
            )

        # Fetch all issues
        new_issues = await self._metadata.upsert_issue_summaries(
            session,
            series,
            issue_summaries,
            infer_series_type_from_summaries=True,
        )
        await session.flush()

        # Infer series status from issue release dates
        await self._metadata.infer_series_status(session, series)

        synced_at = datetime.now(UTC)
        series.issue_catalog_state = IssueCatalogState.COMPLETE
        series.issue_catalog_last_synced_at = synced_at
        series.issue_catalog_last_checked_at = synced_at
        series.issue_catalog_error = None

        # If monitored, mark all issues as WANTED
        if search_on_add:
            await self._apply_monitoring_on(session, series)

        await self._event_bus.emit(SeriesAdded(series_id=series.id, comicvine_id=comicvine_id))

        log.info(
            "series_added",
            series_id=series.id,
            title=series.title,
            new_issues=len(new_issues),
            path=series.path,
        )
        return series

    # ── Folder creation ───────────────────────────────────────────────

    @staticmethod
    async def _load_naming_config(
        session: AsyncSession,
        root: LibraryRoot | int | None = None,
    ) -> dict[str, str]:
        """Load naming-related config keys from the database."""
        policy = (
            await load_effective_library_ingest_policy(session, root)
            if root is not None
            else await load_library_naming_policy(session)
        )
        return {
            "series_folder_template": policy.series_folder_template,
            "series_path_template": policy.series_path_template,
            "replace_illegal_characters": "true" if policy.replace_illegal_characters else "false",
            "colon_replacement": policy.colon_replacement,
        }

    @staticmethod
    async def _create_series_folder(
        session: AsyncSession,
        series: Series,
        library_root_id: int,
        comicvine_id: int | None,
        *,
        folder_series_type: SeriesType | None = None,
        source_identity: ExternalIdentityRef | None = None,
    ) -> SeriesFolderCreationResult:
        """Create a series folder on disk inside the given library root.

        Sets the current and preferred series library roots. If a folder with
        the same name already exists, appends ``[cv-{comicvine_id}]`` to
        disambiguate.
        """
        root = await session.get(LibraryRoot, library_root_id)
        if root is None:
            raise ValidationError(f"Library root {library_root_id} not found")
        await validate_managed_library_root(root)

        # Load naming config
        cfg = await SeriesService._load_naming_config(session, root)

        # Resolve publisher name for the template
        if series.publisher_id:
            await session.refresh(series, attribute_names=["publisher"])

        folder_relative = build_series_relative_path(
            series,
            cfg,
            series_type_override=folder_series_type.value if folder_series_type else None,
            comicvine_id_override=comicvine_id,
            metadata=await folder_context(
                session,
                series,
                cfg.get("series_path_template") or cfg["series_folder_template"],
                source=source_identity,
                comicvine_id=comicvine_id,
            ),
        )

        root_path = Path(root.path)
        folder_path = root_path / folder_relative

        # Reclaim empty/progress-only collision folders left behind by prior interrupted work.
        if source_identity is None and folder_path.exists():
            reclaimed = await asyncio.to_thread(reclaim_transient_series_folder, folder_path)
            if reclaimed:
                logger.warning(
                    "series_folder_reclaimed_transient_collision",
                    path=str(folder_path),
                    comicvine_id=comicvine_id,
                )

        # Handle collision: append [cv-{id}] if folder already exists
        if folder_path.exists() or folder_path.is_symlink():
            suffix = (
                f"{source_identity.namespace.value}-{source_identity.external_id}"
                if source_identity is not None and source_identity.namespace.value != "comicvine"
                else f"cv-{comicvine_id}"
            )
            folder_name_cv = f"{folder_path.name} [{suffix}]"
            folder_path = folder_path.with_name(folder_name_cv)
            logger.info(
                "series_folder_collision",
                original=str(folder_relative),
                resolved=folder_name_cv,
                comicvine_id=comicvine_id,
            )

        # Create each missing segment independently so import rollback can
        # distinguish directories created here from pre-existing user paths.
        try:
            receipt = await _create_series_folder_owned(
                folder_path,
                root_path,
                exclusive_leaf=source_identity is not None,
            )
        except (OSError, ValueError) as exc:
            raise ValidationError("Series folder must be created inside its library root") from exc

        series.path = str(folder_path)
        series.library_root_id = library_root_id
        series.preferred_library_root_id = library_root_id

        logger.info(
            "series_folder_created",
            path=str(folder_path),
            series_title=series.title,
            library_root=root.name,
        )
        return receipt

    @staticmethod
    async def _build_series_folder_name(
        session: AsyncSession,
        series: Series,
    ) -> str | None:
        """Compute the canonical folder name for a series under its library root."""
        if series.library_root_id is None:
            return None

        root = await session.get(LibraryRoot, series.library_root_id)
        if root is None:
            return None
        cfg = await SeriesService._load_naming_config(session, root)

        if series.publisher_id:
            await session.refresh(series, attribute_names=["publisher"])

        data = await folder_context(
            session, series, cfg.get("series_path_template") or cfg["series_folder_template"]
        )
        return str(build_series_relative_path(series, cfg, metadata=data))

    # ── Folder renaming ─────────────────────────────────────────────

    async def rename_series_folder(
        self,
        session: AsyncSession,
        series_id: int,
    ) -> str | None:
        """Rename a series folder to match the current naming template.

        Reads the naming config, computes the expected folder name, and
        renames the directory on disk if it differs.  Updates ``series.path``.

        Returns:
            The new path if renamed, or ``None`` if no rename was needed.
        """
        await lock_file_mutation_admission(session)
        series = await session.get(Series, series_id)
        if not series or not series.path or not series.library_root_id:
            return None

        root = await session.get(LibraryRoot, series.library_root_id)
        if not root:
            return None
        await validate_managed_library_root(root)

        # Load naming config
        cfg = await self._load_naming_config(session, root)

        # Resolve publisher
        if series.publisher_id:
            await session.refresh(series, attribute_names=["publisher"])

        root_path = Path(root.path)
        current_path = Path(series.path)
        data = await folder_context(
            session, series, cfg.get("series_path_template") or cfg["series_folder_template"]
        )
        expected_path = root_path / build_series_relative_path(series, cfg, metadata=data)
        expected_name = expected_path.name

        # No rename needed if already correct
        if current_path == expected_path or not current_path.is_dir():
            return None

        await require_no_archive_publication(
            session,
            current_path,
            expected_path,
            expected_path.with_name(f"{expected_name} [cv-{series.comicvine_id}]"),
            include_descendants=True,
        )
        await require_mutable_library_target(
            session,
            current_path,
            include_descendants=True,
            operation="renamed",
        )

        roots = list(await session.scalars(select(LibraryRoot)))
        source_root(current_path, roots, True, root.id)
        check_target(current_path, expected_path, root, roots)
        identity = rename_identity(current_path)

        # Don't overwrite an existing different folder
        if occupied(current_path, expected_path):
            reclaimed = await asyncio.to_thread(reclaim_transient_series_folder, expected_path)
            if reclaimed:
                logger.warning(
                    "series_folder_reclaimed_transient_collision",
                    series_id=series_id,
                    path=str(expected_path),
                )

        if occupied(current_path, expected_path):
            if series.comicvine_id and f"[cv-{series.comicvine_id}]" not in expected_name:
                expected_name = f"{expected_name} [cv-{series.comicvine_id}]"
                expected_path = expected_path.with_name(expected_name)
            if expected_path.exists() and expected_path != current_path:
                logger.warning(
                    "series_folder_rename_collision",
                    series_id=series_id,
                    current=str(current_path),
                    target=str(expected_path),
                )
                return None

        async with staged_rename(
            session, source=current_path, target=expected_path, kind="folder", expected=identity
        ):
            await _sync_folder_records(
                session, before_path=str(current_path), after_path=str(expected_path)
            )
            await session.flush()
        logger.info(
            "series_folder_renamed",
            series_id=series_id,
            old_path=str(current_path),
            new_path=str(expected_path),
        )
        return str(expected_path)

    async def rename_all_series_folders(
        self,
        session: AsyncSession,
    ) -> dict[str, int]:
        """Rename all series folders to match the current naming template.

        Returns:
            Dict with ``renamed`` and ``skipped`` counts.
        """
        result = await session.execute(
            select(Series).where(
                Series.path.isnot(None),
                Series.library_root_id.isnot(None),
            )
        )
        series_list = list(result.scalars().all())

        renamed = 0
        skipped = 0
        for s in series_list:
            new_path = await self.rename_series_folder(session, s.id)
            if new_path:
                renamed += 1
            else:
                skipped += 1

        if renamed:
            await session.flush()
            logger.info("series_folders_rename_all", renamed=renamed, skipped=skipped)

        return {"renamed": renamed, "skipped": skipped}

    @staticmethod
    async def build_delete_target(
        session: AsyncSession,
        series: Series,
    ) -> SeriesDeleteTarget:
        """Resolve the actual delete target for one series."""
        return await build_series_delete_target(
            session,
            series,
            build_series_folder_name=SeriesService._build_series_folder_name,
        )

    @staticmethod
    async def build_delete_context(
        session: AsyncSession,
        series_ids: list[int],
    ) -> SeriesDeleteContext:
        """Build delete-modal UI state for one or more series."""
        return await build_series_delete_context(
            session,
            series_ids,
            target_builder=SeriesService.build_delete_target,
        )

    async def toggle_monitoring(
        self,
        session: AsyncSession,
        series_id: int,
        enabled: bool,
    ) -> Series:
        """Toggle monitoring for a series.

        When enabling: all SKIPPED issues (except manual_skip) become WANTED.
        When disabling: all WANTED issues become SKIPPED, DOWNLOADING issues
        are cancelled gracefully.  OWNED issues are never touched.
        """
        series = await session.get(Series, series_id)
        if not series:
            raise NotFoundError("Series", series_id)

        if series.monitored == enabled:
            return series  # No change needed

        series.monitored = enabled

        if enabled:
            await self._apply_monitoring_on(session, series)
        else:
            await self._apply_monitoring_off(session, series)

        logger.info(
            "series_monitoring_toggled",
            series_id=series_id,
            monitored=enabled,
        )
        return series

    async def set_status_override(
        self,
        session: AsyncSession,
        series_id: int,
        status_override: SeriesStatusOverride | None,
    ) -> Series:
        """Set or clear a user-owned series lifecycle status."""
        series = await session.get(Series, series_id)
        if not series:
            raise NotFoundError("Series", series_id)

        series.status_override = status_override
        if status_override is None:
            if series.comicvine_id is not None:
                series = await self._metadata.refresh_series(session, series_id, force=True)
            else:
                await self._metadata.infer_series_status(session, series)
        else:
            series.status = SeriesStatus(status_override.value)
            if status_override == SeriesStatusOverride.CONTINUING:
                series.year_end = None
            else:
                series.year_end = await self._metadata.derive_series_end_year(session, series)

        logger.info(
            "series_status_override_updated",
            series_id=series_id,
            status=series.status.value,
            status_override=status_override.value if status_override else None,
        )
        return series

    @staticmethod
    async def get_by_id(session: AsyncSession, series_id: int) -> Series:
        """Get a series by ID."""
        series = await session.get(Series, series_id)
        if not series:
            raise NotFoundError("Series", series_id)
        # noinspection PyTypeChecker
        return series

    @staticmethod
    async def get_all(
        session: AsyncSession,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[Series], int]:
        """Get all series with pagination. Returns (items, total)."""
        total = (await session.execute(select(func.count(Series.id)))).scalar_one()

        result = await session.execute(
            select(Series).order_by(Series.sort_title).limit(limit).offset(offset)
        )
        return list(result.scalars().all()), total

    @staticmethod
    async def search(
        session: AsyncSession,
        query: str,
        limit: int = 20,
    ) -> list[Series]:
        """Search series by title."""
        result = await session.execute(
            select(Series)
            .where(Series.title.ilike(f"%{query}%"))
            .order_by(Series.sort_title)
            .limit(limit)
        )
        return list(result.scalars().all())

    @staticmethod
    async def update_alternate_names(
        session: AsyncSession,
        series_id: int,
        alternate_names: list[str],
    ) -> Series:
        """Replace the alternate names list for a series."""
        series = await session.get(Series, series_id)
        if not series:
            raise NotFoundError("Series", series_id)

        # Deduplicate and strip whitespace, preserving order
        seen: set[str] = set()
        cleaned: list[str] = []
        for name in alternate_names:
            stripped = name.strip()
            if stripped and stripped not in seen:
                seen.add(stripped)
                cleaned.append(stripped)

        series.alternate_names = cleaned
        logger.info(
            "series_alternate_names_updated",
            series_id=series_id,
            count=len(cleaned),
        )
        # noinspection PyTypeChecker
        return series

    @staticmethod
    async def stage_series_files(
        session: AsyncSession,
        series_ids: list[int],
        *,
        delete_folder: bool,
        trash_dir: Path | None,
        folder_path_override: Path | None = None,
        review: DeleteReview | None = None,
    ) -> dict[int, SeriesDeletionResult]:
        """Plan every selected series before any client, arc or disk mutation."""
        await check_series_arc_work(session, series_ids)
        rows = (
            await session.execute(
                select(LibraryFile, Issue.series_id)
                .join(Issue, LibraryFile.issue_id == Issue.id)
                .where(Issue.series_id.in_(series_ids))
            )
        ).all()
        files = [file for file, _ in rows]
        verified = await verify_files(session, files)
        folders: dict[int, tuple[Path, ...]] = {}
        for series in await session.scalars(select(Series).where(Series.id.in_(series_ids))):
            target = await SeriesService.build_delete_target(session, series)
            folders[series.id] = (
                ()
                if not delete_folder
                else (
                    dedupe_existing_paths([folder_path_override.expanduser()])
                    if folder_path_override is not None
                    else target.folder_paths
                )
            )
        await check_series_arc_work(session, series_ids)
        removed = await dispose_files(
            session,
            files,
            trash=trash_dir,
            series_folders=folders,
            verified=verified,
            review=review,
        )
        results = {}
        for sid, paths in folders.items():
            managed = sum(
                file.id in verified and verified[file.id].stamp is not None
                for file, owner in rows
                if owner == sid
            )
            folder_removed = any(folder in removed for folder in paths)
            results[sid] = SeriesDeletionResult(
                trashed=trash_dir is not None and (managed > 0 or folder_removed),
                managed_files_deleted=managed,
                referenced_files_detached=sum(
                    file.storage_mode == LibraryFileStorageMode.REFERENCED
                    for file, owner in rows
                    if owner == sid
                ),
                folder_removed=folder_removed,
            )
        return results

    @staticmethod
    async def delete(
        session: AsyncSession,
        series_id: int,
        *,
        delete_files: bool = False,
        delete_folder: bool = False,
        trash_dir: Path | None = None,
        folder_path_override: Path | None = None,
        staged: dict[int, SeriesDeletionResult] | None = None,
        review: DeleteReview | None = None,
    ) -> SeriesDeletionResult:
        """Stage verified files, remove the records and defer external effects to commit."""
        effective_delete_files = delete_files or delete_folder
        if not effective_delete_files:
            await lock_file_mutation_admission(session)
        series = await session.get(Series, series_id)
        if not series:
            raise NotFoundError("Series", series_id)

        series_title = series.title
        await check_series_arc_work(session, [series_id])
        issue_ids_subq = select(Issue.id).where(Issue.series_id == series_id)
        linked_files = (
            await session.scalars(
                select(LibraryFile).where(LibraryFile.issue_id.in_(issue_ids_subq))
            )
        ).all()
        if linked_files and not effective_delete_files:
            try:
                await require_no_archive_publication(
                    session,
                    *(Path(file.file_path) for file in linked_files),
                    include_descendants=False,
                )
            except ValidationError as exc:
                raise ValidationError(
                    "A file has pending work. Finish or recover it before removing the series."
                ) from exc
        if effective_delete_files:
            if staged is None:
                if trash_dir is None:
                    trash_dir = await resolve_configured_utility_trash_dir(session)
                staged = await SeriesService.stage_series_files(
                    session,
                    [series_id],
                    delete_folder=delete_folder,
                    trash_dir=trash_dir,
                    folder_path_override=folder_path_override,
                    review=review,
                )
            if series_id not in staged:
                raise ValidationError("The selected series changed. Review the deletion again.")
            await detach_series_arc_entries(session, series)
        # Capture client references before the download rows cascade away.
        dl_result = await session.execute(
            select(DownloadHistory).where(
                DownloadHistory.issue_id.in_(issue_ids_subq),
                DownloadHistory.state.in_(CANCELLABLE_DOWNLOAD_STATES),
            )
        )
        active_downloads = list(dl_result.scalars().all())

        async def on_commit(db: AsyncSession) -> None:
            from pullbox.tasks.download_task import _clear_progress

            # A rolled-back delete must not cancel transfers or purge cached artwork.
            if await db.get(Series, series_id) is None:
                await purge_series_cover_cache(db, series_id)
            for dl in active_downloads:
                _clear_progress(dl.id)
                if dl.external_id:
                    try:
                        await _cancel_download_on_client(dl, db)
                    except Exception:
                        logger.warning(
                            "series_download_cancel_failed",
                            series_id=series_id,
                            download_id=dl.id,
                            exc_info=True,
                        )

        pending_deletion(session).callbacks.append(on_commit)
        # File placement and ownership changes commit together.
        referenced = 0
        for lf in linked_files:
            if lf.storage_mode == LibraryFileStorageMode.REFERENCED:
                referenced += 1
                logger.info(
                    "referenced_file_detached",
                    series_id=series_id,
                    library_file_id=lf.id,
                    path=lf.file_path,
                )
            elif not effective_delete_files:
                continue
            await session.delete(lf)

        # Delete the series record and retire its download history.
        from pullbox.services.download_operation_reconciliation import retire_download_operations
        from pullbox.services.series_removal import removing_series_records

        download_ids = await session.scalars(
            select(DownloadHistory.id).where(DownloadHistory.issue_id.in_(issue_ids_subq))
        )
        for download_id in download_ids:
            await retire_download_operations(session, download_id)
        if not effective_delete_files:
            await detach_series_arc_entries(session, series)
        async with removing_series_records(session, [series_id]):
            await session.delete(series)
        result = staged[series_id] if staged else SeriesDeletionResult(False, 0, referenced)
        committed_event(
            session,
            logger,
            "series_deleted",
            series_id=series_id,
            title=series_title,
            files_deleted=bool(result.managed_files_deleted),
            folder_deleted=result.folder_removed,
            trashed=result.trashed,
            managed_files_deleted=result.managed_files_deleted,
            referenced_files_detached=result.referenced_files_detached,
        )
        return result

    async def _apply_monitoring_on(
        self,
        session: AsyncSession,
        series: Series,
    ) -> None:
        """Enable monitoring: SKIPPED → WANTED (respects manual_skip).

        Issues with manual_skip=True are left as SKIPPED.
        OWNED issues are never touched.
        """
        for issue_id, series_id in await want_auto_skipped_issues(session, [series.id]):
            await self._event_bus.emit(IssueWanted(issue_id=issue_id, series_id=series_id))

    async def _apply_monitoring_off(
        self,
        session: AsyncSession,
        series: Series,
    ) -> None:
        """Disable monitoring: WANTED/DOWNLOADING → SKIPPED.

        OWNED issues are never touched.  manual_skip flags are preserved.
        DOWNLOADING issues are set to SKIPPED — the download client may
        finish but Pullbox won't process the result.
        """
        result = await session.execute(
            select(Issue).where(
                Issue.series_id == series.id,
                Issue.status.in_([IssueStatus.WANTED, IssueStatus.DOWNLOADING]),
            )
        )
        for issue in result.scalars().all():
            issue.status = IssueStatus.SKIPPED
