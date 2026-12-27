"""Transfer helpers for download post-processing."""

from __future__ import annotations

from asyncio import get_running_loop
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pullbox.core.library_root_resolution import preferred_managed_root_id
from pullbox.services.managed_comicinfo_review import ManagedComicInfoReview
from pullbox.tasks.post_processing_progress import PostProcessingPhase

if TYPE_CHECKING:
    from pullbox.services.download_identity import VerifiedComic

RegisterLibraryFile = Callable[..., Awaitable[Any]]
SetTransferProgress = Callable[..., None]
InferEffectiveTransferMethod = Callable[..., str]


async def transfer_and_register_library_file(
    *,
    proof: VerifiedComic,
    session: Any,
    comic_file: Path,
    issue: Any,
    series: Any,
    download: Any,
    ingest_policy: Any,
    trace: Any,
    runtime: Any,
    log: Any,
    register_library_file: RegisterLibraryFile,
    set_transfer_progress: SetTransferProgress,
    infer_effective_transfer_method: InferEffectiveTransferMethod,
    replacement_trash_dir: Path | None = None,
    paired_metadata: bool = False,
) -> Path:
    """Transfer the completed download into the library and update trace state."""
    method = ingest_policy.post_processing_method
    trace.transfer_method = method
    trace.configured_transfer_method = method
    runtime.enter_phase(PostProcessingPhase.TRANSFERRING_FILE)
    register_phase_entered = False

    def _on_transfer_progress(done: int, total: int) -> None:
        nonlocal register_phase_entered
        trace.transferred_bytes = done
        if trace.file_size_bytes is None:
            trace.file_size_bytes = total
        if not register_phase_entered:
            set_transfer_progress(
                download.id,
                total_bytes=total,
                done_bytes=done,
            )
        if total > 0 and done >= total and not register_phase_entered:
            register_phase_entered = True
            runtime.enter_phase(PostProcessingPhase.REGISTERING_LIBRARY_FILE)

    review = ManagedComicInfoReview()

    def on_comicinfo_progress(stage: str, done: int, total: int, unit: str) -> None:
        if stage == "transferring" and unit == "bytes":
            _on_transfer_progress(done, total)

    metadata_options: dict[str, Any] = {}
    if paired_metadata:
        # Preserve original embedded evidence and every download/seeding source.
        # The journaled writer runs only after this managed copy is durable.
        metadata_options = {
            "transfer_method": "copy",
            "normalize_to_cbz": False,
            "update_embedded_comicinfo_from_match": False,
        }
    elif getattr(ingest_policy, "update_embedded_comicinfo_from_match", False):
        metadata_options["comicinfo_embedder"] = review.embed
        if getattr(download, "source_owned_by_quarantine", False) is True:
            # Only the acquisition owner releases quarantine after successful registration.
            metadata_options.update(
                transfer_method="copy",
                comicinfo_materializer=review.materialize,
                comicinfo_progress_callback=on_comicinfo_progress,
                strict_import_target=not bool(getattr(download, "replace_existing_file", False)),
            )
    await proof.recheck(comic_file)
    library_file = await register_library_file(
        session,
        comic_file,
        issue,
        proof.confidence,
        move_to_library=True,
        library_root_id=preferred_managed_root_id(series),
        transfer_progress_callback=_on_transfer_progress,
        # Seed-safe path-only planning may otherwise hardlink this copy and apply
        # library permissions to the original inode before paired publication.
        download_client=None if paired_metadata else download.download_client,
        replace_existing_library_file=bool(getattr(download, "replace_existing_file", False)),
        replacement_trash_dir=replacement_trash_dir,
        **metadata_options,
    )
    review.record(library_file)
    if paired_metadata:
        from pullbox.models.download import DownloadHistory
        from pullbox.services.post_processing_recovery import remember_registration

        if isinstance(download, DownloadHistory):
            remember_registration(download, library_file)
    dest_path = Path(library_file.file_path)
    trace.final_path = str(dest_path)
    trace.source_preserved = await get_running_loop().run_in_executor(
        None,
        comic_file.exists,
    )
    trace.effective_transfer_method = (
        "copy"
        if metadata_options.get("transfer_method") == "copy"
        else infer_effective_transfer_method(
            source_path=comic_file,
            destination_path=dest_path,
            configured_transfer_method=method,
            seed_safe_torrent_import=bool(trace.seed_safe_torrent_import),
        )
    )
    trace.file_size_bytes = library_file.file_size
    if trace.transferred_bytes is None:
        trace.transferred_bytes = library_file.file_size
    trace.finalize_current_phase()
    log.info("post_processing_transferred", method=method, final_path=str(dest_path))
    return dest_path
