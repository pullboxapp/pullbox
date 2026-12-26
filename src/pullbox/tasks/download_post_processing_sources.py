"""Source discovery and path mapping helpers for download post-processing."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.client import DownloadClientConfig
    from pullbox.models.download import DownloadHistory

logger = structlog.get_logger(__name__)

_POST_PROCESSING_SOURCE_RETRY_DELAYS = (0.0, 0.5, 1.0, 2.0, 4.0)


def _is_windows_origin_path(path: str) -> bool:
    """Identify configured paths using Windows drive or UNC syntax."""
    windows_path = PureWindowsPath(path)
    return bool(windows_path.drive)


def _map_configured_download_path(
    raw_path: str,
    *,
    remote_root: str,
    local_root: str,
) -> str | None:
    """Map a client path by path components without weakening POSIX semantics."""
    windows_origin = _is_windows_origin_path(remote_root)
    path_type = PureWindowsPath if windows_origin else PurePosixPath
    candidate = path_type(raw_path)
    configured_remote = path_type(remote_root)

    try:
        remainder = candidate.relative_to(configured_remote)
    except ValueError:
        return None

    if ".." in remainder.parts:
        raise FileNotFoundError(
            "The download client reported an unsafe parent traversal outside "
            "the configured Remote Path."
        )

    local_base = Path(local_root)
    mapped = local_base.joinpath(*remainder.parts)
    resolved_base = local_base.expanduser().resolve(strict=False)
    resolved_mapped = mapped.expanduser().resolve(strict=False)
    if resolved_mapped != resolved_base and not resolved_mapped.is_relative_to(resolved_base):
        raise FileNotFoundError(
            "The mapped download path resolves outside the configured Download Directory."
        )

    return str(mapped)


def _find_comic_file(
    download_path: Path,
    allowed_extensions: set[str] | None = None,
) -> Path | None:
    """Never use directory ordering to resolve an ambiguous download."""
    from pullbox.core.file_safety import DEFAULT_ALLOWED_EXTENSIONS

    files = comic_files(download_path, allowed_extensions or DEFAULT_ALLOWED_EXTENSIONS)
    if len(files) > 1:
        raise DiscoveryReviewError("More than one comic is available. Review the downloaded files.")
    return next(iter(files), None)


class DiscoveryReviewError(RuntimeError):
    """A retained client job requires an operator choice, not another submission."""


def comic_files(path: Path, extensions: set[str] | frozenset[str]) -> list[Path]:
    if path.is_symlink():
        raise DiscoveryReviewError(
            "The completed download is a symbolic link. Review its location."
        )
    if path.is_file():
        return [path] if path.suffix.lower() in extensions else []
    files = []
    for entry in path.rglob("*"):
        if entry.is_symlink():
            raise DiscoveryReviewError(
                "The download folder contains a symbolic link. Review its location."
            )
        if entry.suffix.lower() in extensions and entry.is_file():
            files.append(entry)
    return files


def _reject_filesystem_root_probe(probe_root: Path) -> None:
    """Fail before recursive discovery can inspect the container filesystem root."""
    if probe_root.expanduser().resolve(strict=False) != Path("/"):
        return

    logger.error(
        "post_processing_root_probe_rejected",
        probe_root=str(probe_root),
        hint="Verify Remote Path and Download Directory before retrying post-processing.",
    )
    raise RuntimeError(
        "Refusing to inspect the container filesystem root during post-processing. "
        "Verify the download client's Remote Path and Download Directory."
    )


@dataclass(frozen=True)
class PostProcessingSourceProbe:
    """Resolved source visibility for post-processing on local/network storage."""

    comic_file: Path | None
    probe_root: Path
    source_seen: bool
    attempts: int
    members: tuple[tuple[int, Path], ...] = ()


def _build_post_processing_integrity_exception(
    comic_file: Path,
    errors: list[str],
) -> Exception:
    """Classify integrity failures as corrupt release vs transient file access."""
    primary_error = errors[0] if errors else "Quick integrity check failed"
    lowered = primary_error.lower()

    if lowered.startswith("file not found:") or "[errno 2]" in lowered:
        return FileNotFoundError(
            f"Source file became unreadable during the quick integrity check: {comic_file}"
        )

    return RuntimeError(
        f"Release failed quick integrity check: {primary_error}. Try another release."
    )


async def _probe_post_processing_source(
    source_path: Path,
    allowed_extensions: set[str],
    *,
    find_comic_file: Callable[[Path, set[str]], Path | None] | None = None,
) -> PostProcessingSourceProbe:
    """Retry source discovery briefly to smooth over shared-storage visibility lag."""
    from asyncio import get_running_loop

    source_seen = False
    last_probe_root = source_path
    attempts = len(_POST_PROCESSING_SOURCE_RETRY_DELAYS)
    finder = find_comic_file or _find_comic_file

    for attempt, delay_seconds in enumerate(_POST_PROCESSING_SOURCE_RETRY_DELAYS, start=1):
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)

        source_exists = await get_running_loop().run_in_executor(None, source_path.exists)
        probe_root = source_path

        if not source_exists and source_path.suffix:
            _reject_filesystem_root_probe(source_path.parent)

        source_seen = source_seen or source_exists
        last_probe_root = probe_root

        if source_exists:
            _reject_filesystem_root_probe(probe_root)
            comic_file = await get_running_loop().run_in_executor(
                None,
                finder,
                probe_root,
                allowed_extensions,
            )
            if comic_file is not None:
                return PostProcessingSourceProbe(
                    comic_file=comic_file,
                    probe_root=probe_root,
                    source_seen=True,
                    attempts=attempt,
                )

    return PostProcessingSourceProbe(
        comic_file=None,
        probe_root=last_probe_root,
        source_seen=source_seen,
        attempts=attempts,
    )


async def _client_config(
    session: AsyncSession, download: DownloadHistory
) -> DownloadClientConfig | None:
    from pullbox.models.client import DownloadClientConfig

    config_id = getattr(download, "download_client_config_id", None)
    query = select(DownloadClientConfig).where(
        DownloadClientConfig.client_type == download.download_client,
        DownloadClientConfig.enabled.is_(True),
    )
    if config_id is not None:
        query = query.where(DownloadClientConfig.id == config_id)
    try:
        client = (await session.execute(query.limit(2))).scalar_one_or_none()
    except MultipleResultsFound as exc:
        raise ValueError(
            "Multiple download clients match this job. Verify its original client."
        ) from exc
    if client is None and config_id is not None:
        raise ValueError(
            "The original download client is missing or disabled. Check Download Clients."
        )
    return client


async def _resolve_local_path(
    session: AsyncSession,
    download: DownloadHistory,
) -> str | None:
    """Translate the download client's reported path to a local path."""
    raw_path = download.downloaded_path
    if not raw_path:
        return None

    from pullbox.models.client import DownloadClientConfig
    from pullbox.models.download import DownloadClientType

    if download.download_client is DownloadClientType.AIRDCPP:
        from pullbox.services.airdcpp_path_mapping import map_airdcpp_completed_path

        config_id = download.download_client_config_id
        if config_id is None:
            raise ValueError("AirDC++ completed download has no exact client identity")
        result = await session.execute(
            select(DownloadClientConfig).where(
                DownloadClientConfig.id == config_id,
                DownloadClientConfig.client_type == DownloadClientType.AIRDCPP,
            )
        )
        client_cfg = result.scalar_one_or_none()
        if client_cfg is None or not client_cfg.remote_path or not client_cfg.download_dir:
            raise ValueError("AirDC++ completed download path mapping is incomplete")
        mapped = await asyncio.to_thread(
            map_airdcpp_completed_path,
            remote_target=raw_path,
            remote_root=client_cfg.remote_path,
            local_root=client_cfg.download_dir,
            require_file=False,
        )
        logger.info(
            "airdcpp_path_mapping_applied",
            client_config_id=config_id,
        )
        return str(mapped)

    client_cfg = await _client_config(session, download)

    if client_cfg and client_cfg.remote_path and client_cfg.download_dir:
        resolved = _map_configured_download_path(
            raw_path,
            remote_root=client_cfg.remote_path,
            local_root=client_cfg.download_dir,
        )
        if resolved is not None:
            if Path(resolved) == Path(client_cfg.download_dir):
                raise DiscoveryReviewError(
                    "The client reported its shared download directory, not a job path."
                )
            logger.info(
                "path_mapping_applied",
                raw=raw_path,
                remote_prefix=client_cfg.remote_path,
                local_prefix=client_cfg.download_dir,
                resolved=resolved,
            )
            return resolved
        logger.warning(
            "path_mapping_prefix_mismatch",
            raw=raw_path,
            remote_prefix=client_cfg.remote_path,
            hint="The download client's path does not start with the "
            "configured Remote Path. Check that Remote Path matches "
            "the root of where the client stores completed downloads.",
        )
        raise FileNotFoundError(
            "The download client's path does not match the configured Remote Path. "
            "Verify both paths in Settings > Download Clients."
        )
    elif client_cfg and (client_cfg.remote_path or client_cfg.download_dir):
        logger.warning(
            "path_mapping_incomplete",
            has_remote_path=bool(client_cfg.remote_path),
            has_download_dir=bool(client_cfg.download_dir),
            hint="Both Remote Path and Download Directory must be set for path mapping to work.",
        )

    path = Path(raw_path)
    if not path.is_absolute() or ".." in path.parts:
        raise FileNotFoundError("Check the completed path in Settings > Download Clients.")
    if client_cfg and client_cfg.download_dir:
        root = Path(client_cfg.download_dir).expanduser().resolve(strict=False)
        resolved_path = path.resolve(strict=False)
        if resolved_path == root:
            raise DiscoveryReviewError(
                "The client reported its shared download directory, not a job path."
            )
        if not resolved_path.is_relative_to(root):
            label = (
                "NZBGet"
                if download.download_client == DownloadClientType.NZBGET
                else download.download_client.value
            )
            raise FileNotFoundError(
                f"{label} reported: {raw_path}. Check Remote Path and Download Directory, "
                "then retry post-processing."
            )
    return raw_path


async def _resolve_local_download_root(
    session: AsyncSession,
    download: DownloadHistory,
) -> Path | None:
    """Return the configured local root that bounds source cleanup."""
    client_cfg = await _client_config(session, download)
    if client_cfg is None or not client_cfg.download_dir:
        return None
    download_dir = client_cfg.download_dir.strip()
    if not download_dir:
        return None

    return Path(download_dir).expanduser().resolve(strict=False)
