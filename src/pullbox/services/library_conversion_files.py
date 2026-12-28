"""Private conversion preparation and immutable evidence for short publication."""

import asyncio
import hashlib
import json
import os
import stat
import tempfile
import zipfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from pullbox.core.archive import ArchiveReader, comicinfo_member_name
from pullbox.core.archive_format import cbz_output_path
from pullbox.core.exceptions import ValidationError
from pullbox.core.file_publication import publish_file_without_overwrite
from pullbox.core.metadata_identity import ExternalIdentityRef
from pullbox.core.metadata_pdf_source import PdfQuality
from pullbox.schemas.issue_file_metadata import SharedXmlChoices
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.acquisition_projection import InitialProjection
from pullbox.services.archive_metadata_binding import (
    FileFingerprint,
    assemble_archive_metadata_state,
)
from pullbox.services.archive_metadata_publication import _digest, _file_work, _fingerprint
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
from pullbox.utilities.executors.archive_metadata_staging import stage_cbz_metadata_interruptible
from pullbox.utilities.executors.archive_subprocess import (
    ControlCheck,
    ProgressCallback,
    convert_file_interruptible,
    transfer_file_interruptible,
)

if TYPE_CHECKING:
    from pullbox.services.issue_file_metadata import PreparedFileMetadata


class ConversionFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    path: Path
    fingerprint: FileFingerprint
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class ConversionBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    root_id: int
    root_path: str
    file_id: int | None
    issue_id: int | None
    file_format: str | None
    file_size: int | None
    file_modified_at: datetime | None
    expected_digest: str | None = Field(default=None, exclude_if=lambda v: v is None)


class ConversionSelection(BaseModel):
    """One-off converter input. Revalidate both the physical file and its library owner."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    fingerprint: FileFingerprint
    root_id: int
    file_id: int | None
    issue_id: int | None
    expected_digest: str | None

    def check(self, source: Path, binding: ConversionBinding) -> None:
        if (
            self.root_id != binding.root_id
            or self.file_id != binding.file_id
            or self.issue_id != binding.issue_id
            or self.expected_digest != binding.expected_digest
            or (self.file_id is not None and not self.expected_digest)
            or _regular(source) != self.fingerprint
        ):
            raise ValidationError(
                "The selected file or library match changed. Refresh the preview."
            )
        require_writable_conversion_source(source)


class ConversionPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1] = 1
    binding: ConversionBinding
    original: ConversionFile
    output: ConversionFile
    backup: ConversionFile
    output_stage: Path
    backup_stage: Path
    directories: tuple[tuple[Path, int, int, int], ...]
    metadata_state_digest: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    reviewed_metadata: tuple[MetadataSnapshot, MetadataSnapshot] | None = None
    projection: InitialProjection | None = Field(default=None, exclude_if=lambda v: v is None)
    issue_only: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    used_sync_exemption: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    preserved_comicinfo: bool | None = Field(
        default=None, strict=True, exclude_if=lambda v: v is None
    )

    @property
    def same_path(self) -> bool:
        return self.original.path == self.output.path

    def matches_original(self, current: ConversionBinding) -> bool:
        # Older journals predate expected_digest, but still prove the original bytes.
        if current.expected_digest and current.expected_digest != self.original.digest:
            return False
        if self.binding.expected_digest is None:
            current = current.model_copy(update={"expected_digest": None})
        return current == self.binding

    @property
    def paths(self) -> tuple[Path, ...]:
        return (
            self.original.path,
            self.output.path,
            self.backup.path,
            self.output_stage,
            self.backup_stage,
        )


def decode_plan(encoded: str) -> ConversionPlan:
    if not isinstance(encoded, str) or len(encoded.encode("utf-8")) > 65536:
        raise ValidationError("Conversion recovery evidence exceeds its limit.")
    plan = ConversionPlan.model_validate_json(encoded)
    if (
        any(not path.is_absolute() or ".." in path.parts for path in plan.paths)
        or len(set(plan.paths)) != (4 if plan.same_path else 5)
        or (
            plan.same_path
            and plan.preserved_comicinfo is None
            and (
                plan.metadata_state_digest is None
                or plan.binding.file_id is None
                or plan.binding.issue_id is None
            )
        )
        or (
            plan.preserved_comicinfo is not None
            and (
                plan.metadata_state_digest is not None
                or (plan.binding.file_id is not None and not plan.binding.expected_digest)
            )
        )
        # Earlier journals always recorded lowercase .cbz, even for .CBZ sources.
        or plan.output.path
        not in {cbz_output_path(plan.original.path), plan.original.path.with_suffix(".cbz")}
        or not plan.original.path.is_relative_to(Path(plan.binding.root_path).resolve())
        or plan.output_stage.parent.parent != plan.output.path.parent
        or plan.backup_stage.parent.parent != plan.backup.path.parent
        or any(
            not stage.parent.name.startswith(".pullbox-conversion-")
            for stage in (plan.output_stage, plan.backup_stage)
        )
        or (plan.reviewed_metadata is not None and plan.metadata_state_digest is None)
        or (plan.projection is not None and plan.metadata_state_digest is None)
        or (plan.issue_only and plan.reviewed_metadata is None)
        or (plan.used_sync_exemption and not plan.same_path)
    ):
        raise ValidationError("Conversion recovery evidence is invalid.")
    return plan


def conversion_metadata_digest(state: SeriesRefreshState, limit: int, block_dangerous: bool) -> str:
    payload = TypeAdapter(SeriesRefreshState).dump_python(state, mode="json")
    for entity in (payload["series"], *payload["issues"]):
        entity["overrides"] = sorted(entity["overrides"])
    evidence = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(evidence + f"/{limit}/{block_dangerous}".encode("ascii")).hexdigest()


def _regular(path: Path) -> FileFingerprint:
    evidence = _fingerprint(path)
    if evidence is None or not stat.S_ISREG(evidence[5]) or path.resolve() != path:
        raise ValidationError("Conversion requires an unchanged regular file.")
    return evidence


def verify_conversion_source(source: Path, expected: str | None, stop: Event) -> ConversionFile:
    fingerprint = _regular(source)
    digest = _digest(source, fingerprint, stop)
    if expected and digest != expected:
        raise ValidationError(
            "The file checksum changed. Review the source before converting it. "
            "The original was left unchanged."
        )
    return ConversionFile(path=source, fingerprint=fingerprint, digest=digest)


def require_writable_conversion_source(source: Path) -> None:
    if (
        not source.lstat().st_mode & 0o222
        or not source.parent.stat().st_mode & 0o222
        or not os.access(source, os.R_OK | os.W_OK)
        or not os.access(source.parent, os.W_OK | os.X_OK)
    ):
        raise ValidationError(
            "Read-only files cannot be converted; the original was left unchanged."
        )


def directories(*paths: Path) -> tuple[tuple[Path, int, int, int], ...]:
    result = []
    for path in sorted(set(parent for value in paths for parent in value.parents)):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
            raise ValidationError("Conversion locations must not contain symbolic links.")
        result.append((path, info.st_dev, info.st_ino, info.st_mode))
    return tuple(result)


def check_directories(plan: ConversionPlan) -> None:
    for path, device, inode, mode in plan.directories:
        info = path.lstat()
        if (info.st_dev, info.st_ino, info.st_mode) != (device, inode, mode):
            raise ValidationError("Conversion locations changed; review before retrying.")


def matches(actual: FileFingerprint | None, expected: FileFingerprint) -> bool:
    # Exclusive rename/link publication may change ctime, but not content identity.
    return bool(actual and actual[:4] == expected[:4] and actual[5] == expected[5])


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(plan: ConversionPlan) -> None:
    check_directories(plan)
    if _fingerprint(plan.original.path) != plan.original.fingerprint:
        raise ValidationError("The original changed during conversion.")
    for stage, destination in ((plan.backup_stage, plan.backup), (plan.output_stage, plan.output)):
        if stage.resolve(strict=True) != stage or _fingerprint(stage) != destination.fingerprint:
            raise ValidationError("Prepared conversion files changed.")
        if plan.same_path and destination == plan.output:
            # Backup is durable before replacing the exact original, never an unrelated file.
            if _fingerprint(plan.original.path) != plan.original.fingerprint:
                raise ValidationError("The original changed during conversion.")
            os.replace(stage, destination.path)
        else:
            publish_file_without_overwrite(stage, destination.path)
        sync_directory(destination.path.parent)


@asynccontextmanager
async def prepare_conversion(
    source: Path,
    backup: Path,
    binding: ConversionBinding,
    *,
    metadata_state: SeriesRefreshState | None = None,
    max_uncompressed_bytes: int | None = None,
    metadata_policy_limit: int | None = None,
    block_dangerous: bool = True,
    reviewed: tuple[MetadataSnapshot, MetadataSnapshot] | None = None,
    projection: InitialProjection | None = None,
    issue_only: bool = False,
    file_sync: "PreparedFileMetadata | None" = None,
    used_sync_exemption: bool = False,
    verified_collection: bool = False,
    corrections: frozenset[str] = frozenset(),
    shared_choices: SharedXmlChoices | None = None,
    primary_identity: ExternalIdentityRef | None = None,
    expected_source: FileFingerprint | None = None,
    file_converter: bool = False,
    pdf_quality: PdfQuality = "medium",
    check_control: ControlCheck | None = None,
    progress: ProgressCallback | None = None,
) -> AsyncIterator[ConversionPlan]:
    """No public destination or source mutation; workers are reaped before cleanup."""
    source = source.absolute()
    before = _regular(source)
    if expected_source is not None and before != expected_source:
        raise ValidationError("The approved comic changed before conversion.")
    metadata_digest = None
    if metadata_state is not None:
        require_writable_conversion_source(source)
        if max_uncompressed_bytes is None:
            raise ValidationError("Paired conversion requires a configured archive size limit.")
        # Recovery checks global policy; a reviewed per-file budget must not redefine it.
        metadata_digest = conversion_metadata_digest(
            metadata_state,
            metadata_policy_limit if metadata_policy_limit is not None else max_uncompressed_bytes,
            block_dangerous,
        )
    original = await _file_work(
        lambda stop: verify_conversion_source(source, binding.expected_digest, stop)
    )
    if original.fingerprint != before:
        raise ValidationError("The original changed before conversion.")
    backup.parent.mkdir(parents=True, exist_ok=True)
    dirs = directories(source, backup)
    with (
        tempfile.TemporaryDirectory(prefix=".pullbox-conversion-", dir=source.parent) as output_dir,
        tempfile.TemporaryDirectory(prefix=".pullbox-conversion-", dir=backup.parent) as backup_dir,
    ):
        output_stage = Path(output_dir) / "output.cbz"
        backup_stage = Path(backup_dir) / "original"
        if metadata_state is None:
            await convert_file_interruptible(
                source,
                "cbz",
                output_path=output_stage,
                pdf_quality=pdf_quality,
                cancellation_check=check_control,
            )
        else:
            assert max_uncompressed_bytes is not None
            series, issue = reviewed or assemble_archive_metadata_state(
                metadata_state, None, now=datetime.now(UTC)
            )
            from pullbox.services.issue_file_metadata import _for_render
            from pullbox.services.verified_issue_sync import repair_fields

            async with stage_cbz_metadata_interruptible(
                source,
                Path(output_dir),
                _for_render(series, corrections),
                _for_render(issue, corrections),
                pdf_quality=pdf_quality,
                reviewed_xml_fields=repair_fields(corrections),
                preserve_genre_variants=file_sync.preserve_genre_variants
                if file_sync
                else issue_only,
                verified_collection=verified_collection,
                verified_series_title=file_sync.verified_series_title if file_sync else None,
                legacy_artist_projection=file_sync.legacy_artist_projection if file_sync else False,
                expected_file_pages=file_sync.preview.file_page_count if file_sync else None,
                genre_projection=projection.genre_projection if projection else None,
                arc_projection=projection.arc_projection if projection else None,
                max_uncompressed_bytes=max_uncompressed_bytes,
                block_dangerous=block_dangerous,
                metadata_state=metadata_state if reviewed is None else None,
                primary_identity=primary_identity,
                previous_series=metadata_state.series.baseline,
                previous_issue=metadata_state.issues[0].baseline,
                cancellation_check=check_control,
                progress_callback=progress,
                shared_choices=shared_choices,
            ) as staged:
                staged.check_unchanged()
                projection = staged.projection or projection
                await asyncio.to_thread(publish_file_without_overwrite, staged.path, output_stage)
        await transfer_file_interruptible(
            source, backup_stage, "copy", cancellation_check=check_control
        )

        def inspect(stop: Event) -> ConversionPlan:
            if _regular(source) != before:
                raise ValidationError("The original changed during conversion.")
            comicinfo = None
            if file_converter:
                with zipfile.ZipFile(output_stage) as archive:
                    entries = {
                        e.filename: e.file_size for e in archive.infolist() if not e.is_dir()
                    }
                    if archive.testzip() is not None:
                        raise ValidationError("The converted CBZ failed verification.")
                    if metadata_state is None:
                        comicinfo = comicinfo_member_name(entries) is not None
                        reader = ArchiveReader(source)
                        if reader.format != "pdf" and entries != {
                            m.name: m.size for m in reader.list_members() if m.is_regular_file
                        }:
                            raise ValidationError(
                                "The converted archive did not preserve every file."
                            )
            # Permission metadata is applied only to new owned stages, never to the source.
            os.chmod(output_stage, stat.S_IMODE(before[5]) & 0o777)
            now = datetime.now(UTC).timestamp()
            os.utime(backup_stage, (now, now))
            files = [original]
            for path in (output_stage, backup_stage):
                info = _regular(path)
                digest = _digest(path, info, stop)
                with path.open("rb") as stream:
                    os.fsync(stream.fileno())
                files.append(ConversionFile(path=path, fingerprint=info, digest=digest))
            if original.digest != files[2].digest or _regular(source) != before:
                raise ValidationError("The original changed while its backup was prepared.")
            plan = ConversionPlan(
                binding=binding,
                original=files[0],
                output=files[1].model_copy(update={"path": cbz_output_path(source)}),
                backup=files[2].model_copy(update={"path": backup}),
                output_stage=output_stage,
                backup_stage=backup_stage,
                directories=dirs,
                metadata_state_digest=metadata_digest,
                # A conversion may project the library into XML, not adopt file values
                # into the library. Only editor-approved writes persist those snapshots.
                reviewed_metadata=None if file_sync else reviewed,
                used_sync_exemption=used_sync_exemption,
                preserved_comicinfo=comicinfo,
                projection=projection,
                issue_only=issue_only,
            )
            check_directories(plan)
            return decode_plan(plan.model_dump_json())

        yield await _file_work(inspect)


async def inspect_conversion(plan: ConversionPlan) -> dict[str, ConversionFile | None]:
    def inspect(stop: Event) -> dict[str, ConversionFile | None]:
        check_directories(plan)
        result: dict[str, ConversionFile | None] = {}
        for name in ("original", "output", "backup"):
            expected: ConversionFile = getattr(plan, name)
            actual = _fingerprint(expected.path)
            result[name] = None
            if actual is not None:
                digest = "0" * 64
                if matches(actual, expected.fingerprint):
                    digest = _digest(expected.path, actual, stop)
                result[name] = ConversionFile(path=expected.path, fingerprint=actual, digest=digest)
        return result

    return await _file_work(inspect)


async def remove_original(plan: ConversionPlan, inspected: ConversionFile | None) -> None:
    def remove() -> None:
        check_directories(plan)
        if _fingerprint(plan.original.path) != (inspected.fingerprint if inspected else None):
            raise ValidationError("The original changed before conversion cleanup.")
        if inspected:
            plan.original.path.unlink()
            sync_directory(plan.original.path.parent)

    await asyncio.to_thread(remove)
