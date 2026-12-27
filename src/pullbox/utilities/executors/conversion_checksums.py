"""Checksum handoff for the conversion workers that run outside the database."""

from __future__ import annotations

from threading import Event
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import load_only

from pullbox.core.exceptions import ValidationError
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.services.archive_metadata_publication import _fingerprint
from pullbox.services.library_conversion_files import (
    ConversionFile,
    matches,
    verify_conversion_source,
)
from pullbox.services.library_convert_service import _sync_converted_file_record
from pullbox.services.rescan_checksums import digest_evidence
from pullbox.utilities.cancellation import check_cancelled
from pullbox.utilities.executors.rollback_registration import registration

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession


async def conversion_claims(session: AsyncSession, paths: list[str]) -> dict[str, dict[str, Any]]:
    """Read only registrations involved in this run, in bounded batches."""
    claims = {}
    for start in range(0, len(paths), 400):
        files = (
            await session.scalars(
                select(LibraryFile)
                .where(LibraryFile.file_path.in_(paths[start : start + 400]))
                .options(
                    load_only(
                        LibraryFile.id,
                        LibraryFile.issue_id,
                        LibraryFile.library_root_id,
                        LibraryFile.file_path,
                        LibraryFile.file_hash,
                        LibraryFile.source_signature,
                        LibraryFile.storage_mode,
                    )
                )
            )
        ).all()
        digests, _ = await digest_evidence(session, files)
        for file in files:
            claims[file.file_path] = {
                "file_id": file.id,
                "issue_id": file.issue_id,
                "root_id": file.library_root_id,
                "storage": file.storage_mode.value,
                "digest": digests[file.id],
            }
    return claims


def check_input(
    source: Path, item: dict[str, Any], context: dict[str, Any] | None
) -> ConversionFile:
    claim = (context or {}).get("conversion_claims", {}).get(str(source))
    if "conversion_claim" in item and item["conversion_claim"] != claim:
        raise ValidationError("The library match changed. Review this file before converting it.")
    if claim and claim["storage"] != LibraryFileStorageMode.MANAGED.value:
        raise ValidationError("Referenced files cannot be converted.")
    return verify_conversion_source(source, claim["digest"] if claim else None, Event())


def check_output(source: ConversionFile, output: Path) -> ConversionFile:
    """Finish hashing before moving the original. A repack is still at its staging path."""
    check_cancelled()
    converted = verify_conversion_source(output, None, Event())
    if _fingerprint(source.path) != source.fingerprint:
        raise ValidationError("The source changed during conversion. Review it before retrying.")
    return converted


def published_output(converted: ConversionFile, target: Path) -> dict[str, Any]:
    # Only the staging rename may change ctime. Pin it again for database registration.
    final = _fingerprint(target)
    if final != converted.fingerprint and (
        converted.path == target or not matches(final, converted.fingerprint)
    ):
        raise ValidationError("The converted output changed. Review the file before retrying.")
    return converted.model_copy(update={"path": target, "fingerprint": final}).model_dump(
        mode="json"
    )


async def register_output(
    session: AsyncSession,
    before_path: str,
    after: dict[str, Any],
    context: dict[str, Any] | None,
) -> int | None:
    if "conversion_plan" in after:
        # Paired Mass Convert already registered its output in the publication transaction.
        return None
    claims = (context or {}).get("conversion_claims")
    recorded = claims.get(before_path) if claims is not None else None
    current = (await conversion_claims(session, [before_path])).get(before_path)
    if claims is not None and current != recorded:
        raise ValidationError("The library match changed. Review the converted file.")
    if current is None:
        return None
    if current["digest"] and current["digest"] != after["source_digest"]:
        raise ValidationError("The registered checksum changed. Review the converted file.")
    file_id = await _sync_converted_file_record(
        session,
        before_path=before_path,
        after_path=after["path"],
        expected_file_id=current["file_id"],
        metadata_embedded=bool(after.get("metadata_embedded")),
        verified_output=ConversionFile.model_validate(after["output_proof"]),
    )
    file = await session.get(LibraryFile, file_id) if file_id is not None else None
    if file is None:
        raise ValidationError("The library registration changed during conversion.")
    after["registration"] = registration(file)
    return file_id
