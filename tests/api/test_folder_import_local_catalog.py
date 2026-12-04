"""An untagged library can be matched offline and registered in place (#178)."""
# ruff: noqa: F811 - fixtures from the import API suite

import io
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from httpx import AsyncHTTPTransport
from PIL import Image
from sqlalchemy import select

from pullbox.composition.services import build_import_service
from pullbox.config import get_settings
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from tests.api.test_import_api import (  # noqa: F401
    _api_key_header,
    _db_factory,
    client,
    configured_managed_root,
)
from tests.catalog_fixtures import build_snapshot


async def test_untagged_title_year_folders_match_and_register_in_place(
    client, _db_factory, configured_managed_root, tmp_path, monkeypatch
):
    async def offline(*args, **kwargs):
        pytest.fail("Matching and registering from the installed catalog must not require HTTP")

    monkeypatch.setattr(AsyncHTTPTransport, "handle_async_request", offline)
    settings = get_settings().model_copy(update={"data_dir": tmp_path})
    monkeypatch.setattr("pullbox.services.catalog.reader.get_settings", lambda: settings)
    rows = [(78719, "Lady Demon", 2014, 201), (20, "Fathom", 1998, 202)]
    catalog = tmp_path / "catalog"
    (catalog / "bases").mkdir(parents=True)
    version = "20260913T050000Z"
    path = f"bases/{version}.db"
    manifest = build_snapshot(catalog / path, version=version, numbered_series=rows)
    (catalog / "active.json").write_text(
        json.dumps(
            {
                "path": path,
                "version": version,
                "base_version": version,
                "source_cutoff_at": manifest["source_cutoff_at"],
            }
        )
    )

    root = Path(configured_managed_root.path)
    page = io.BytesIO()
    Image.new("RGB", (12, 12)).save(page, format="PNG")
    originals = {}
    wanted = {}
    for _, title, year, issue_id in rows:
        folder = root / f"{title} ({year})"
        folder.mkdir()
        archive = folder / f"{folder.name} #001.cbz"
        with ZipFile(archive, "w") as comic:
            for name in ("01.png", "02.png"):
                comic.writestr(name, page.getvalue())
        originals[archive] = (archive.read_bytes(), archive.stat().st_mtime_ns)
        wanted[str(archive)] = issue_id

    # Run the production scan and import services in separate sessions without a live scheduler.
    scans, executions = [], []
    monkeypatch.setattr("pullbox.api.v1.import_jobs.trigger_import_scan", scans.append)
    monkeypatch.setattr("pullbox.api.v1.import_jobs.trigger_import_execute", executions.append)
    created = await client.post(
        "/api/v1/import",
        json={
            "source_path": str(root),
            "source_type": "filesystem",
            "file_handling_mode": "in_place",
            "target_library_root_id": configured_managed_root.id,
            "cv_match_threshold": 0.7,
        },
    )
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]
    assert scans == [job_id]
    async with _db_factory() as session:
        service = await build_import_service(session)
        await service.start_scan(session, job_id)
        await session.commit()

    url = f"/api/v1/import/{job_id}"
    review = await client.get(f"{url}/preview")
    assert review.is_success, review.text
    items = review.json()["items"]
    assert {(i["raw_series_name"], i["cv_id"], i["status"]) for i in items} == {
        (title, series_id, "matched") for series_id, title, _, _ in rows
    }
    assert all(i["user_selected_cv_id"] is None for i in items)
    confirmed = await client.post(f"{url}/confirm", json={"series_ids": [i["id"] for i in items]})
    assert confirmed.is_success, confirmed.text
    assert executions == [job_id]
    async with _db_factory() as session:
        service = await build_import_service(session)
        await service.run_import(session, job_id)
        await session.commit()

    completed = await client.get(url)
    assert completed.is_success, completed.text
    assert completed.json()["status"] == "completed"
    async with _db_factory() as session:
        files = (
            await session.execute(
                select(LibraryFile.file_path, Issue.comicvine_id, LibraryFile.storage_mode).join(
                    Issue, Issue.id == LibraryFile.issue_id
                )
            )
        ).all()
        assert {p: (i, mode) for p, i, mode in files} == {
            p: (i, LibraryFileStorageMode.REFERENCED) for p, i in wanted.items()
        }
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*.cbz")} == originals
