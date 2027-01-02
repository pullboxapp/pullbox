"""Safety of saved scan selections after API retirement."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.core.exceptions import ValidationError
from pullbox.models.import_job import ImportedFile, ImportJob, ImportJobStatus, ImportSourceType
from pullbox.services.import_scan_selection import STAMP, inspect_selection
from tests.integration.metadata_identity.test_api_v2_foundation import sec_db as sec_db
from tests.integration.metadata_identity.test_import_paired_pipeline import prepare_pipeline_import

pytestmark = pytest.mark.usefixtures("paired_import_writer_setting")


@pytest.fixture
def dispatch(monkeypatch):
    scan = Mock()
    monkeypatch.setattr("pullbox.tasks.import_task.trigger_import_scan", scan)
    monkeypatch.setattr(
        "pullbox.tasks.import_task.trigger_import_execute",
        Mock(side_effect=AssertionError("unexpected execution")),
    )
    configure(monkeypatch, {})
    try:
        yield scan
    finally:
        get_settings.cache_clear()


def configure(monkeypatch, aliases):
    monkeypatch.setenv("PULLBOX_API_IMPORT_SOURCES", json.dumps(aliases))
    get_settings.cache_clear()


@pytest.mark.parametrize("change", ["alias", "selection", "file"])
async def test_worker_never_falls_back_to_directory_scan(
    sec_db, dispatch, tmp_path, monkeypatch, change
):
    request, originals, _, service, _ = await prepare_pipeline_import(
        sec_db, tmp_path, monkeypatch, source_type=ImportSourceType.FILESYSTEM, in_place=False
    )
    source = Path(request.source_path)
    configure(monkeypatch, {"incoming": str(source)})
    async with sec_db.begin() as s:
        checked = await inspect_selection(
            s,
            "incoming",
            [p.resolve().relative_to(source).as_posix() for p in originals],
            request.file_handling_mode,
            request.target_library_root_id,
        )
        job = await service.create_job(s, request)
        job.selected_file_paths = checked.paths
        job.monitored = job.search_on_add = False
        job.ingest_policy_snapshot = {
            **job.ingest_policy_snapshot,
            STAMP: {"source": "incoming", "digest": checked.digest},
        }
        j = job.id
    if change == "alias":
        configure(monkeypatch, {})
    elif change == "selection":
        async with sec_db.begin() as s:
            (await s.get(ImportJob, j)).selected_file_paths = []
    else:
        next(iter(originals)).unlink()
    async with sec_db() as s:
        with pytest.raises(ValidationError, match="reviewed scan"):
            await service.start_scan(s, j)
        assert (await s.get(ImportJob, j)).status == ImportJobStatus.FAILED
        assert await s.scalar(select(ImportedFile)) is None
