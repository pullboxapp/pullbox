"""Keep both embedded documents when a managed import's single-document update conflicts."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zipfile import ZipFile, ZipInfo

from pullbox.core.library_comicinfo import apply_comicinfo_to_imported_artifact
from pullbox.models import LibraryFile
from pullbox.services.import_comicinfo_pair import ImportPairReviewError, render_open_import_pair
from pullbox.utilities.comicinfo import (
    ComicInfoProgressCallback,
    PreserveOriginalComicArchiveError,
    materialize_cbz_with_comicinfo,
)


@dataclass
class ManagedComicInfoReview:
    details: dict[str, object] | None = None
    validate_members: Callable[[list[ZipInfo]], None] | None = None
    before_publish: Callable[[Path], None] | None = None

    def render(
        self, archive: ZipFile, payload: dict[str, Any], path: Path
    ) -> tuple[str, str, bool] | None:
        if self.validate_members is not None:
            self.validate_members(archive.infolist())
        try:
            return render_open_import_pair(archive, payload, path)
        except ImportPairReviewError as exc:
            self.details = {"reason": exc.code, **exc.diagnostics()}
            raise PreserveOriginalComicArchiveError from exc

    async def embed(self, path: Path, payload: dict[str, Any]) -> None:
        try:
            await apply_comicinfo_to_imported_artifact(path, payload, pair_renderer=self.render)
        except PreserveOriginalComicArchiveError:
            return

    async def materialize(
        self,
        source: Path,
        target: Path,
        payload: dict[str, Any],
        *,
        transfer_method: str,
        progress_callback: ComicInfoProgressCallback | None = None,
    ) -> bool:
        return await asyncio.to_thread(
            materialize_cbz_with_comicinfo,
            source,
            target,
            payload,
            transfer_method=transfer_method,
            progress_callback=progress_callback,
            pair_renderer=self.render,
            exclusive_copy=True,
            before_publish=self.before_publish,
        )

    def record(self, file: LibraryFile) -> None:
        if self.details is not None:
            file.naming_snapshot = {
                **(file.naming_snapshot or {}),
                "download_metadata_preserved": self.details,
            }
