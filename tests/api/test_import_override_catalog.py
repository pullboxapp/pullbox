"""Authenticated series override with exact local catalog issue IDs."""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile

import pytest
from httpx import ASGITransport, AsyncHTTPTransport
from PIL import Image
from sqlalchemy import select

from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.user import User
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from pullbox.services.catalog import reader as catalog_reader
from pullbox.services.catalog.contract import CatalogError
from tests.api.test_import_api import _api_key_header, _db_factory, client  # noqa: F401
from tests.catalog_fixtures import build_snapshot
from tests.conftest_security import create_session_token_for_user


def _activate(root, *, complete):
    version = "20260914T050000Z" if complete else "20260913T050000Z"
    relative = f"bases/{version}.db"
    manifest = build_snapshot(
        root / relative, version=version, extra_issue=complete, legacy_series=True
    )
    (root / "active.json").write_text(
        json.dumps(
            {
                "path": relative,
                "version": version,
                "base_version": version,
                "source_cutoff_at": manifest["source_cutoff_at"],
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "case",
    [
        "partial",
        "partial-picker",
        "partial-collection",
        "safety-block",
        "complete",
        "all-missing",
        "other-series",
        "read-error",
    ],
)
async def test_manual_override_checks_each_catalog_id(
    case,
    client,  # noqa: F811
    _db_factory,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    async def reject_network(*_args, **_kwargs):
        pytest.fail("Unexpected external request during local catalog matching")

    monkeypatch.setattr(AsyncHTTPTransport, "handle_async_request", reject_network)
    root = tmp_path / "catalog"
    (root / "bases").mkdir(parents=True)
    _activate(root, complete=case in {"complete", "safety-block"})
    reader = catalog_reader.CatalogReader(root)
    monkeypatch.setattr(catalog_reader, "get_catalog_reader", lambda: reader)
    if case == "read-error":

        async def unreadable(*_args, **_kwargs):
            raise CatalogError("Catalog snapshot cannot be read.")

        monkeypatch.setattr(reader, "issue", unreadable)
        monkeypatch.setattr(reader, "issue_batch", unreadable)
    # For all-missing, ID 100 still exists with the same number as file 999.
    first_id = 999 if case == "all-missing" else 100
    second_id = 272701 if case == "other-series" else 101
    source = tmp_path / "Batman (2016)"
    source.mkdir()
    source_hashes = {}
    async with _db_factory() as session:
        job = ImportJob(
            source_path=str(source),
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.REVIEW,
        )
        session.add(job)
        await session.flush()
        main = ImportedSeries(
            import_job_id=job.id,
            raw_series_name="Batman",
            raw_year=2016,
            status=ImportSeriesStatus.NO_MATCH,
            source_folder=str(source),
            file_count=1,
            has_files=True,
        )
        second = ImportedSeries(
            import_job_id=job.id,
            raw_series_name="Batman alternate bucket",
            status=ImportSeriesStatus.MATCHED,
            cv_id=10,
            cv_title="Batman",
            cv_year=2016,
            source_folder=str(source),
            file_count=1,
            has_files=True,
        )
        session.add_all([main, second])
        await session.flush()
        for bucket, issue_id, issue_number in ((main, first_id, 0.5), (second, second_id, 2)):
            file_name = "Batman #" + str(issue_number) + ".cbz"
            path = source / file_name
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
                for page in range(1, 3):
                    png = io.BytesIO()
                    Image.new("RGB", (24, 24), (issue_id % 256, page, 0)).save(png, format="PNG")
                    archive.writestr(f"page{page:03}.png", png.getvalue())
                archive.writestr(
                    "ComicInfo.xml",
                    f"<ComicInfo><Series>Batman</Series><Number>{issue_number}</Number>"
                    f"<Volume>2016</Volume><Notes>[cv_issue_id:{issue_id}]</Notes></ComicInfo>",
                )
            source_hashes[path] = hashlib.sha256(path.read_bytes()).hexdigest()
            session.add(
                ImportedFile(
                    import_job_id=job.id,
                    import_series_id=bucket.id,
                    file_path=str(path),
                    file_name=file_name,
                    file_size=path.stat().st_size,
                    file_format="cbz",
                    parsed_series="Batman",
                    parsed_issue_number=issue_number,
                    has_comicinfo=True,
                    comicvine_issue_id=issue_id,
                    issue_number_raw=str(issue_number),
                    status=ImportedFileStatus.SAFETY_BLOCKED
                    if case == "safety-block" and bucket is second
                    else ImportedFileStatus.PENDING,
                    diagnostics=(
                        {"kind": "archive_safety", "rejection_reason": "Unsafe archive content."}
                        if case == "safety-block" and bucket is second
                        else {
                            "source_issue_type": "tpb",
                            "metadata_signals": {"comicvine_issue_id": "comicinfo"},
                        }
                        if case == "partial-collection" and bucket is second
                        else {}
                    ),
                )
            )
        job_id, series_id = job.id, main.id
        await session.commit()

    assert isinstance(client._transport, ASGITransport)
    client._transport.raise_app_exceptions = False
    url = f"/api/v1/import/{job_id}/series/{series_id}/override"
    resp = await client.post(url, json={"cv_id": 10})
    assert resp.status_code == (500 if case == "read-error" else 200), resp.text
    async with _db_factory() as session:
        job = await session.get(ImportJob, job_id)
        assert job.status == ImportJobStatus.REVIEW
        bucket = (
            await session.scalars(
                select(ImportedSeries).where(ImportedSeries.import_job_id == job_id)
            )
        ).one()
        assert bucket.cv_id == bucket.user_selected_cv_id == 10
        files = (
            await session.scalars(
                select(ImportedFile)
                .where(ImportedFile.import_job_id == job_id)
                .order_by(ImportedFile.id)
            )
        ).all()
        assert len(files) == 2
        assert {row.import_series_id for row in files} == {bucket.id}
        if case == "read-error":
            assert "issue targets were unavailable" in job.error_message
            assert all(row.status == ImportedFileStatus.PENDING for row in files)
        elif case == "safety-block":
            assert files[0].matched_issue_cv_id == 100
            assert files[1].status == ImportedFileStatus.SAFETY_BLOCKED
            assert files[1].diagnostics["rejection_reason"] == "Unsafe archive content."
            assert files[1].matched_issue_cv_id is None and not files[1].include_in_import
        else:
            assert not job.error_message
            assert bucket.status == ImportSeriesStatus.MATCHED
            expected = [None if case == "all-missing" else 100, 101 if case == "complete" else None]
            assert [row.matched_issue_cv_id for row in files] == expected
            assert (resp.json()["files_matched"], resp.json()["files_no_match"]) == (
                2 - expected.count(None),
                expected.count(None),
            )
            for row, target in zip(files, expected, strict=True):
                if target is not None:
                    assert row.status == ImportedFileStatus.MATCHED
                    continue
                assert row.status == ImportedFileStatus.NO_MATCH
                assert not row.include_in_import
                assert row.comicvine_issue_id in (first_id, second_id)
                reason = row.diagnostics["rejection_reason"]
                assert str(row.comicvine_issue_id) in reason
                assert (
                    "different series" if case == "other-series" else "update"
                ) in reason.lower()
    if case == "partial":
        _activate(root, complete=True)
        retry = await client.post(url, json={"cv_id": 10})
        assert retry.status_code == 200 and retry.json()["files_matched"] == 2
        async with _db_factory() as session:
            recovered = await session.scalar(
                select(ImportedFile).where(ImportedFile.comicvine_issue_id == 101)
            )
            assert recovered.matched_issue_cv_id == 101
            assert "rejection_reason" not in recovered.diagnostics
    if case == "partial-picker":
        async with _db_factory() as session:
            user = await session.scalar(select(User).where(User.username == "importuser"))
            token = create_session_token_for_user(user)
        del client.headers["X-Api-Key"]
        client.cookies.set(SESSION_COOKIE_NAME, token)
        client.headers["X-CSRF-Token"] = AuthService.get_csrf_token_from_session(token)
        review = await client.get(f"/import/{job_id}/review-partial?status=needs_issue")
        assert review.status_code == 200
        assert "ComicVine issue ID 101 is missing from the local catalog." in review.text
        _activate(root, complete=True)
        picker = f"/import/{job_id}/files/{files[1].id}/assign"
        choices = await client.get(picker, params={"cv_id": 10, "inline": "true", "q": "Second"})
        assert choices.status_code == 200
        assert 'name="issue_cv_id" value="101"' in choices.text
        scope = re.search(r'name="token" value="([^"]+)"', choices.text)
        assert scope
        chosen = await client.post(
            picker, data={"cv_id": 10, "issue_cv_id": 101, "token": scope[1]}
        )
        assert chosen.status_code == 200, chosen.text
        async with _db_factory() as session:
            sibling = await session.get(ImportedFile, files[0].id)
            recovered = await session.get(ImportedFile, files[1].id)
            assert sibling.match_method == files[0].match_method == "comicvine_id"
            assert sibling.diagnostics == files[0].diagnostics
            assert recovered.matched_issue_cv_id == recovered.comicvine_issue_id == 101
            assert isinstance(
                recovered.diagnostics["target_issue_summary"]["source_cutoff_at"], str
            )
            assert "rejection_reason" not in recovered.diagnostics
    assert set(source.iterdir()) == set(source_hashes)
    assert {
        path: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_hashes
    } == source_hashes
