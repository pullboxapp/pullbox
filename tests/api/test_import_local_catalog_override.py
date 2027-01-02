"""Series review must distinguish absent local issue IDs from a failed catalog."""
# ruff: noqa: F811 - use the fixtures from the owning import API tests.

from __future__ import annotations

import io
import json
import re
from typing import TYPE_CHECKING
from zipfile import ZipFile

import pytest
from httpx import AsyncHTTPTransport
from PIL import Image
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from tests.api.test_import_api import _db_factory, client, session_headers  # noqa: F401
from tests.catalog_fixtures import build_snapshot

if TYPE_CHECKING:
    from pathlib import Path


def _catalog(root: Path, *, updated: bool = False) -> None:
    version = "20260914T050000Z" if updated else "20260913T050000Z"
    (root / "bases").mkdir(parents=True, exist_ok=True)
    path = f"bases/{version}.db"
    manifest = build_snapshot(root / path, version=version, extra_issue=updated, legacy_series=True)
    (root / "active.json").write_text(
        json.dumps(
            {
                "path": path,
                "version": version,
                "base_version": version,
                "source_cutoff_at": manifest["source_cutoff_at"],
            }
        )
    )


def _archive(path: Path, issue_id: int, number: float) -> bytes:
    page = io.BytesIO()
    Image.new("RGB", (12, 12)).save(page, format="PNG")
    with ZipFile(path, "w") as archive:
        for name in ("01.png", "02.png"):
            archive.writestr(name, page.getvalue())
        archive.writestr(
            "ComicInfo.xml",
            f"<ComicInfo><Series>Batman</Series>"
            f"<Number>{number}</Number><Notes>[cv_issue_id:{issue_id}]</Notes></ComicInfo>",
        )
    return path.read_bytes()


@pytest.mark.parametrize(
    ("ids", "read_failure"),
    [((100, 101), False), ((998, 999), False), ((100, 272701), False), ((100, 101), True)],
    ids=["partial-and-updated", "all-missing", "wrong-parent", "catalog-lost"],
)
async def test_manual_match_keeps_only_verified_targets(
    ids,
    read_failure,
    client,
    _db_factory,
    tmp_path,
    monkeypatch,
):
    async def offline(*args, **kwargs):
        pytest.fail("Local import review must not contact a provider")

    monkeypatch.setattr(AsyncHTTPTransport, "handle_async_request", offline)
    settings = get_settings().model_copy(update={"data_dir": tmp_path.resolve()})
    monkeypatch.setattr("pullbox.services.catalog.reader.get_settings", lambda: settings)
    client._transport.raise_app_exceptions = False
    root = settings.data_dir / "catalog"
    _catalog(root)
    source = tmp_path / "Batman (2016)"
    source.mkdir()
    originals = {}
    async with _db_factory.begin() as session:
        job = ImportJob(
            source_path=str(source),
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.REVIEW,
        )
        session.add(job)
        await session.flush()
        for i, cv_id in enumerate(ids):
            series = ImportedSeries(
                import_job_id=job.id,
                raw_series_name=f"Batman bucket {i}",
                status=ImportSeriesStatus.MATCHED if i else ImportSeriesStatus.NO_MATCH,
                cv_id=10 if i else None,
                cv_title="Batman" if i else None,
                raw_year=2016,
                source_folder=str(source),
                file_count=1,
                has_files=True,
            )
            session.add(series)
            await session.flush()
            if not i:
                override = f"/api/v1/import/{job.id}/series/{series.id}/override"
            # Both unknown IDs carry a number for which a different valid issue exists.
            number = 2.0 if cv_id == 101 else 0.5
            path = source / f"Batman {number} copy {i}.cbz"
            originals[path] = _archive(path, cv_id, number)
            session.add(
                ImportedFile(
                    import_job_id=job.id,
                    import_series_id=series.id,
                    file_path=str(path),
                    file_name=path.name,
                    file_format="cbz",
                    file_size=path.stat().st_size,
                    parsed_series="Batman",
                    parsed_issue_number=number,
                    issue_number_raw=str(number),
                    comicvine_issue_id=cv_id,
                    has_comicinfo=True,
                )
            )
        job_id = job.id

    if read_failure:
        from pullbox.services.catalog.reader import CatalogReader

        original_read = CatalogReader.issue_batch

        async def lose_snapshot(reader, issue_ids):
            (root / "bases" / "20260913T050000Z.db").unlink(missing_ok=True)
            return await original_read(reader, issue_ids)

        monkeypatch.setattr(CatalogReader, "issue_batch", lose_snapshot)
    response = await client.post(override, json={"cv_id": 10})
    if read_failure:
        assert response.status_code == 500
        async with _db_factory() as session:
            job = await session.get(ImportJob, job_id)
            assert "issue targets were unavailable" in job.error_message
            assert {f.status for f in (await session.scalars(select(ImportedFile))).all()} == {
                ImportedFileStatus.PENDING
            }
        assert {p: p.read_bytes() for p in source.iterdir()} == originals
        return
    assert response.status_code == 200, response.text

    async def review(updated=False):
        async with _db_factory() as session:
            only = (
                await session.scalars(
                    select(ImportedSeries).where(ImportedSeries.import_job_id == job_id)
                )
            ).one()
            assert only.user_selected_cv_id == only.cv_id == 10
            assert only.status == ImportSeriesStatus.MATCHED
            files = (
                await session.scalars(
                    select(ImportedFile)
                    .where(ImportedFile.import_job_id == job_id)
                    .order_by(ImportedFile.id)
                )
            ).all()
            assert [file.comicvine_issue_id for file in files] == list(ids)
            for file in files:
                assert file.import_series_id == only.id
                if file.comicvine_issue_id == 100 or updated:
                    assert file.matched_issue_cv_id == file.comicvine_issue_id
                    assert (
                        file.status in {ImportedFileStatus.MATCHED, ImportedFileStatus.CONFIRMED}
                        and file.include_in_import
                    )
                    assert "rejection_reason" not in file.diagnostics
                else:
                    assert file.status == ImportedFileStatus.NO_MATCH and not file.include_in_import
                    assert file.matched_issue_cv_id is None and file.matched_issue_id is None
                    reason = file.diagnostics["rejection_reason"]
                    assert str(file.comicvine_issue_id) in reason
                    assert (
                        "different series" if file.comicvine_issue_id == 272701 else "local catalog"
                    ) in reason
        assert {p: p.read_bytes() for p in source.iterdir()} == originals
        sibling = files[0]
        return files[-1].id, (sibling.id, sibling.status, sibling.match_method, sibling.diagnostics)

    file_id, sibling_before = await review()
    if ids == (100, 101):
        del client.headers["Cookie"]
        del client.headers["X-CSRF-Token"]
        login = await client.post(
            "/api/v1/auth/login", json={"username": "importuser", "password": "Test@1234"}
        )
        assert login.is_success, login.text
        detail = await client.get(f"/import/{job_id}/review-partial?status=needs_issue")
        assert detail.is_success, detail.text
        assert "ComicVine issue ID 101 is not in the local catalog" in detail.text
        assert 'data-testid="import-review-choose-issue"' in detail.text
        _catalog(root, updated=True)
        assign = f"/import/{job_id}/files/{file_id}/assign"
        choices = await client.get(assign, params={"cv_id": 10, "inline": "true"})
        assert choices.is_success, choices.text
        assert 'name="issue_cv_id" value="101"' in choices.text
        token = re.search(r'name="token" value="([^"]+)"', choices.text)
        assert token
        from pullbox.services.auth_service import AuthService

        csrf = AuthService.get_csrf_token_from_session(client.cookies["pullbox_session"])
        applied = await client.post(
            assign,
            data={"cv_id": "10", "issue_cv_id": "101", "token": token[1]},
            headers={"X-CSRF-Token": csrf},
        )
        assert applied.is_success, applied.text
        assert await review(updated=True) == (file_id, sibling_before)
