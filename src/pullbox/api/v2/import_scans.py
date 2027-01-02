"""Explicit, single-use admission to the existing scan-to-review workflow."""

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal, Self

import structlog
from fastapi import APIRouter, Response
from pydantic import BaseModel, Field, StrictBool, model_validator
from pydantic import ValidationError as SchemaError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession
from pullbox.api.v2.contracts import Input
from pullbox.api.v2.metadata_workflows import Publisher, publish
from pullbox.composition.services import build_import_control_service
from pullbox.core.exceptions import ConfigurationError, PullboxError, ValidationError
from pullbox.models.import_job import ImportFileHandlingMode, ImportJob, ImportSourceType
from pullbox.schemas.api_imports import ImportRecord
from pullbox.schemas.import_job import ImportJobCreate
from pullbox.services import import_scan_selection as selection
from pullbox.services.api_acquisition import ReviewStore
from pullbox.services.api_import_controls import scan_owner
from pullbox.services.api_imports import job_records
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.import_workflow_state import ACTIVE_IMPORT_JOB_STATUSES
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.tasks import import_task

router = APIRouter(prefix="/imports")
logger = structlog.get_logger(__name__)


class ScanSources(BaseModel):
    sources: list[str]


class ScanRequest(Input):
    source: str = Field(pattern=selection.ALIAS)
    files: list[Annotated[str, Field(min_length=1, max_length=1000)]] = Field(
        min_length=1, max_length=selection.MAX_FILES
    )
    handling: ImportFileHandlingMode
    target_library_root_id: int | None = Field(default=None, strict=True, ge=1, le=2**31 - 1)

    @model_validator(mode="after")
    def exact_selection(self) -> Self:
        if len(set(self.files)) != len(self.files) or not all(
            map(selection.valid_name, self.files)
        ):
            raise ValueError("Select unique relative source files.")
        if (self.handling == ImportFileHandlingMode.MANAGED_COPY) != (
            self.target_library_root_id is not None
        ):
            raise ValueError("Only managed copies require a target library root.")
        return self


class ScanApproval(ScanRequest):
    confirmation: str = Field(min_length=1, max_length=128)
    confirm: StrictBool
    confirm_provider_matching: StrictBool

    @model_validator(mode="after")
    def approved(self) -> Self:
        if not self.confirm or not self.confirm_provider_matching:
            raise ValueError("Confirm the scan and provider matching.")
        return self


class ScanFile(BaseModel):
    name: str
    size_bytes: int


class ScanPreview(BaseModel):
    source: str
    handling: ImportFileHandlingMode
    target_library_root_id: int | None
    files: list[ScanFile]
    source_bytes: int
    provider_matching: Literal[True] = True
    confirmation: str


@dataclass(frozen=True)
class _Choice:
    key: ApiPrincipal
    digest: str
    created: float = field(default_factory=lambda: monotonic())


_reviews = ReviewStore[_Choice]()
_BLOCKED = (ConfigurationError, ValidationError, SchemaError, OSError, ValueError, IntegrityError)


def _conflict() -> PullboxError:
    return PullboxError(
        "Check the source, selected files, library root and active imports. Preview again.",
        "IMPORT_SCAN_CHANGED",
        409,
    )


@router.get("/sources", openapi_extra=publish.schema)
async def import_scan_sources(key: Publisher) -> ScanSources:
    return ScanSources(sources=sorted(selection.aliases()))


@router.post("/scan/preview", openapi_extra=publish.schema)
async def preview_import_scan(
    session: DbSession, key: Publisher, body: ScanRequest, response: Response
) -> ScanPreview:
    response.headers["Cache-Control"] = "no-store"
    if await session.scalar(
        select(ImportJob.id).where(ImportJob.status.in_(ACTIVE_IMPORT_JOB_STATUSES)).limit(1)
    ):
        raise _conflict()
    try:
        checked = await selection.inspect_selection(
            session, body.source, body.files, body.handling, body.target_library_root_id
        )
    except _BLOCKED as exc:
        raise _conflict() from exc
    return ScanPreview(
        source=body.source,
        handling=body.handling,
        target_library_root_id=body.target_library_root_id,
        files=[
            ScanFile(name=Path(name).name, size_bytes=size)
            for name, size in zip(body.files, checked.sizes, strict=True)
        ],
        source_bytes=sum(checked.sizes),
        confirmation=_reviews.offer(_Choice(key, checked.digest)),
    )


@router.post("/scan/confirm", openapi_extra=publish.schema, status_code=202)
async def confirm_import_scan(
    session: DbSession, key: Publisher, body: ScanApproval
) -> ImportRecord:
    choice = _reviews.consume(body.confirmation, lambda item: item.key == key)
    if choice is None:
        raise _conflict()
    try:
        await lock_file_mutation_admission(session)
        checked = await selection.inspect_selection(
            session, body.source, body.files, body.handling, body.target_library_root_id, lock=True
        )
        if checked.digest != choice.digest:
            raise selection.changed()
        request = await asyncio.to_thread(
            ImportJobCreate,
            source_type=ImportSourceType.FILESYSTEM,
            source_path=str(checked.root),
            file_paths=checked.paths,
            file_handling_mode=body.handling,
            target_library_root_id=body.target_library_root_id,
        )
        if request.file_paths != checked.paths or request.source_path != str(checked.root):
            raise selection.changed()
        job = await build_import_control_service().create_job(session, request)
        # Execution approval evaluates current acquisition settings independently.
        job.monitored = job.search_on_add = False
        job.ingest_policy_snapshot = {
            **job.ingest_policy_snapshot,
            selection.STAMP: {
                "source": body.source,
                "digest": choice.digest,
                "owner": scan_owner(job, key),
            },
        }
        await session.flush()
        await session.refresh(job, ["updated_at"])
        record = (await job_records(session, [job]))[0]
        await session.commit()
    except _BLOCKED as exc:
        await session.rollback()
        logger.info("import_api_scan_blocked", actor=key.user_id, reason=type(exc).__name__)
        raise _conflict() from exc
    logger.info(
        "import_api_scan_confirmed", actor=key.user_id, job_id=record.id, file_count=len(body.files)
    )
    import_task.trigger_import_scan(record.id)
    return record
