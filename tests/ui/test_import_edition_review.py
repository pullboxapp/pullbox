"""An edition decision belongs to the reviewed file, not its whole series."""

import re
from datetime import UTC, datetime
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportJob
from pullbox.models.issue import IssueType
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.library import FileFormat, LibraryFile
from pullbox.models.series import SeriesType
from pullbox.providers.base import IssueSummary
from pullbox.schemas.import_job import ImportJobCreate
from pullbox.services.import_editions import edition_conflict
from tests.integration.test_metron_folder_import import _service, _setup
from tests.ui.test_import_collection_shell_ui_routes import _seed_import_review_job
from tests.ui.test_import_review_file_routes import csrf, token

pytest_plugins = ["conftest_security"]


async def second_knight(session, root, namespace="gcd", *, admit=True):
    destination, series, issue = await _setup(
        session,
        root,
        number="1",
        namespace=IdentityNamespace(namespace),
        series_external_id="810220",
        issue_external_id="810221",
        default_destination=False,
    )
    series.title = "The Bat-Man: Second Knight"
    series.series_type = SeriesType.HARDCOVER
    issue.title = "HC"
    issue.issue_type = IssueType.HC
    await session.commit()
    path = root / "source" / "The Bat-Man Second Knight (2024) HC 01 - HC.cbz"
    path.parent.mkdir()
    with ZipFile(path, "w") as archive:
        archive.writestr("01.jpg", b"one")
        archive.writestr("02.jpg", b"two")
        archive.writestr(
            "ComicInfo.xml",
            "<ComicInfo><Series>The Bat-Man: Second Knight</Series>"
            "<Number>1</Number><Format>Trade Paperback</Format></ComicInfo>",
        )
        archive.writestr(
            "MetronInfo.xml",
            f'<MetronInfo><IDS><ID source="{namespace}" primary="true">810221</ID></IDS>'
            '<Series id="810220"><Name>The Bat-Man: Second Knight</Name>'
            "<Format>Trade Paperback</Format></Series><Number>1</Number></MetronInfo>",
        )
    service = _service()
    request = ImportJobCreate(
        source_path=str(path.parent),
        source_type="filesystem",
        target_library_root_id=destination.id,
    )
    if admit:
        job = await service.create_job(session, request)
    else:
        job = ImportJob(
            source_path=request.source_path,
            source_type=request.source_type,
            target_library_root_id=destination.id,
        )
        session.add(job)
        await session.commit()
    await service.start_scan(session, job.id)
    file = (
        await session.scalars(select(ImportedFile).where(ImportedFile.import_job_id == job.id))
    ).one()
    assert file.status == ImportedFileStatus.NO_MATCH
    assert file.diagnostics["conflict_type"] == "edition_binding_conflict"
    return job.id, file.id, issue.id, path, destination.id


@pytest.mark.parametrize("namespace", ["gcd", "metron"])
async def test_review_second_knight_without_replacing_owned_copy(
    authenticated_client, sec_db, tmp_path, namespace
):
    async with sec_db() as session:
        job, file, issue, path, root = await second_knight(session, tmp_path, namespace)
        original = path.read_bytes()
        owned = tmp_path / "library" / "owned.cbz"
        owned.write_bytes(b"keep")
        session.add(
            LibraryFile(
                library_root_id=root,
                issue_id=issue,
                file_path=str(owned),
                file_name=owned.name,
                file_size=4,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(UTC),
            )
        )
        await session.commit()
    review = await authenticated_client.get(f"/import/{job}/review-partial?status=needs_issue")
    assert review.status_code == 200
    assert "Review edition" in review.text
    assert "Hardcover and paperback" in review.text
    for label in ("Filename", "ComicInfo.xml", "MetronInfo.xml", "Trade paperback", "Hardcover"):
        assert label in review.text
    url = f"/import/{job}/files/{file}/assign-native"
    choices = await authenticated_client.get(url)
    assert "Confirm edition" in choices.text
    assert "Already owned" in choices.text
    assert "Hardcover" in choices.text
    data = {"issue_id": issue, "token": token(choices.text)}
    async with sec_db() as session:
        session.add(
            IssueEdition(issue_id=issue, edition_key="library", edition_format="Omnibus HC")
        )
        await session.commit()
    stale = await authenticated_client.post(url, data=data, headers=csrf(authenticated_client))
    assert stale.status_code == 422
    choices = await authenticated_client.get(url)
    assert "Omnibus" in choices.text
    data["token"] = token(choices.text)
    done = await authenticated_client.post(url, data=data, headers=csrf(authenticated_client))
    assert done.status_code == 200, done.text
    async with sec_db() as session:
        staged = await session.get(ImportedFile, file)
        assert staged.status == ImportedFileStatus.ALREADY_OWNED
        assert staged.matched_issue_id == issue and not staged.include_in_import
        assert "conflict_type" not in staged.diagnostics
        assert (
            staged.diagnostics["source_metadata"]["publication_evidence"]["ComicInfo.xml"][
                "binding"
            ]
            == "trade_paperback"
        )
        assert (
            staged.diagnostics["manual_file_assignment"]["edition_review"]
            == "edition_binding_conflict"
        )
    assert path.read_bytes() == original and owned.read_bytes() == b"keep"


async def test_candidates_keep_library_and_current_provider_evidence_separate(sec_db, tmp_path):
    from pullbox.core.metadata_identity import IdentityEvidenceKind
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.models.issue import Issue
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.providers.metadata.locg import Publication
    from pullbox.services.import_edition_review import library_editions
    from pullbox.services.publication_classification import record_locg_issue

    async with sec_db() as session:
        _, _, iid, _, _ = await second_knight(session, tmp_path)
        issue = await session.get(Issue, iid)
        link = IssueExternalIdentity(
            issue_id=iid,
            identity_namespace=IdentityNamespace.LOCG,
            external_id="7712",
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        session.add(link)
        session.add(IssueEdition(issue_id=iid, edition_key="library", edition_format="TPB"))
        await session.flush()
        await record_locg_issue(
            session, link, Publication(id=7712, title="Second Knight Omnibus HC")
        )
        rows = (await library_editions(session, [issue]))[iid].lines
        assert any(r.source == "LOCG" and r.description == "Omnibus · Hardcover" for r in rows)
        assert any(r.source == "Library" and r.binding == "Trade paperback" for r in rows)
        assert any(r.source == "Issue title" and r.binding == "Hardcover" for r in rows)
        link.revision += 1
        await session.flush()
        rows = (await library_editions(session, [issue]))[iid].lines
        assert all(r.source != "LOCG" for r in rows)
        assert all(not r.volume for r in rows)


async def test_comicvine_review_disambiguates_same_number_and_validates_selection(
    authenticated_client, sec_db, monkeypatch
):
    from pullbox.ui import import_review_file_routes as routes

    metadata = AsyncMock()
    metadata.get_series_metadata.return_value = SimpleNamespace(
        provider_id="20",
        title="Harbor",
        year_start=2020,
        publisher="Test",
        issue_count=2,
        comicvine_url=None,
    )
    metadata.get_issue_summaries_for_series.return_value = [
        IssueSummary("201", 1, "Book Two", None, None, "hc"),
        IssueSummary("202", 1, "Book Two", None, None, "tpb"),
    ]
    monkeypatch.setattr(routes, "build_metadata_service", AsyncMock(return_value=metadata))
    job = await _seed_import_review_job(sec_db)
    async with sec_db() as session:
        row = await session.get(ImportedFile, 1)
        row.status = ImportedFileStatus.NO_MATCH
        row.diagnostics = edition_conflict("edition_ambiguous")
        await session.commit()
    url = f"/import/{job}/files/1/assign"
    for query in ("?cv_id=20", "?cv_id=20&inline=true"):
        choices = await authenticated_client.get(url + query)
        assert choices.status_code == 200
        for label in ("Hardcover", "Trade paperback", "Book 2", "Confirm edition"):
            assert label in choices.text
    proof = unescape(re.search(r'name="edition_token" value="([^"]+)"', choices.text).group(1))
    data = {"token": token(choices.text), "cv_id": 20, "issue_cv_id": 202, "edition_token": proof}
    assert (
        await authenticated_client.post(url, data=data, headers=csrf(authenticated_client))
    ).status_code == 422
    data["issue_cv_id"] = 201
    response = await authenticated_client.post(url, data=data, headers=csrf(authenticated_client))
    assert response.status_code == 200, response.text
    async with sec_db() as session:
        row = await session.get(ImportedFile, 1)
        assert row.matched_issue_cv_id == 201
        assert "conflict_type" not in row.diagnostics
