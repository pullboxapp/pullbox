"""A provider placeholder is not permission to overwrite an embedded rating."""

from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import Issue, LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    SharedAgeRating,
    field_domain,
)
from pullbox.services.archive_metadata_binding import ArchiveMetadataBindingError
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state, library_read
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_sync import pair_review_reason
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared

pytest_plugins = ["conftest_security"]


@pytest.mark.parametrize(
    ("left", "right", "case", "expected"),
    [
        ("Teen", "Unknown", "provider", "Teen"),
        ("Teen", "Teen", "provider", "Teen"),
        ("Mature 17+", "Mature", "approved", "Mature 17+"),
        ("Teen 13+", None, "provider", "Teen 13+"),
        ("Teen 13+", "Teen", "provider", None),
        ("Teen", "Unknown", "no_pair", None),
        ("Teen", "Teen Plus", "provider", None),
        ("Teen", "Unknown", "override", None),
        ("Teen", "Unknown", "unattributed", None),
        ("Teen", "Unknown", "approved", None),
        ("Adults Only 18+", "Adult", "provider", None),
        ("Mature 17+", "Unknown", "provider", None),
    ],
)
async def test_provider_placeholder_needs_unambiguous_file_evidence(
    sec_db, tmp_path, refresh, left, right, case, expected
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        with ZipFile(staged.path) as original, ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", original.read("page.jpg"))
            for document, value in (("ComicInfo", left), ("MetronInfo", right)):
                name = document + ".xml"
                end = f"</{document}>".encode()
                xml = original.read(name)
                if case == "no_pair" and document == "MetronInfo":
                    assert b"<IDS>" in xml
                    xml = xml.split(b"<IDS>")[0] + xml.split(b"</IDS>")[1]
                if value:
                    xml = xml.replace(end, f"<AgeRating>{value}</AgeRating>".encode() + end)
                archive.writestr(name, xml)
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Issue, iid)).content_rating = "Unknown"
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            await session.flush()
            member = (await issue_editor_state(session, iid)).issues[0]
            kind = MetadataEntityKind.ISSUE
            origins = [
                FieldOrigin(
                    field="content_rating",
                    domain=field_domain(kind, "content_rating"),
                    source=None
                    if case in {"override", "unattributed"}
                    else MetadataSource.METRON_API,
                    user_override=case == "override",
                    observed_at=datetime.now(UTC),
                )
            ]
            values = member.values
            if case == "approved":
                values = values.model_copy(update={"age_rating": SharedAgeRating.MATURE})
                origins.append(
                    FieldOrigin(
                        field="age_rating",
                        domain=field_domain(kind, "age_rating"),
                        user_override=True,
                        observed_at=datetime.now(UTC),
                    )
                )
            baseline = MetadataSnapshot(
                entity_kind=kind,
                identities=member.identities,
                values=values,
                origins=tuple(origins),
            )
            await save_metadata_baselines(session, [MetadataBaselineWrite(iid, baseline)])
        before = path.read_bytes()
        async with sec_db() as session:
            if case == "no_pair":
                with pytest.raises(ArchiveMetadataBindingError, match="metadata_requires_review"):
                    await prepare_file_metadata(session, iid, automatic_pair=True)
                assert path.read_bytes() == before
                return
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            lib = library_read(await issue_editor_state(session, iid))
            editor = await prepare_file_metadata(
                session, iid, editor=ManagedIssueReview(library_revision=lib.revision)
            )
            if not expected:
                assert any(c.key == "xml.AgeRating" for c in pair.preview.conflicts)
                assert any(c.key == "xml.AgeRating" for c in editor.preview.conflicts)
                assert path.read_bytes() == before
                return
            assert pair_review_reason(pair) is None, pair.preview.conflicts
            assert editor.preview.ready, editor.preview.conflicts
            assert pair.issue.values.content_rating.label == expected
            assert editor.issue.values.content_rating.label == expected
            field = next(f for f in editor.preview.editor_fields if f.key == "issue.content_rating")
            assert field.current == "Unknown" and field.proposed == expected
            assert editor.preview.verified_repair in {"embedded_rating", "mature_rating"}
        assert path.read_bytes() == before
        report = await refresh(sid)
        if right == "Unknown":
            assert report["counts"] == {"written": 1}, report
        else:
            assert report["counts"] == {"current": 1}, report
            assert path.read_bytes() == before
        async with sec_db() as session:
            assert (await session.get(Issue, iid)).content_rating == expected
            if left == "Teen 13+":
                assert (await session.get(Issue, iid)).age_classification is None
            member = (await issue_editor_state(session, iid)).issues[0]
            origins = {o.field: o for o in member.baseline.origins}
            source = origins["content_rating"]
            assert not source.user_override and not source.source
            assert "ComicInfo.xml" in source.embedded_documents
            if case == "approved":
                assert origins["age_rating"].user_override
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("AgeRating") == left
            assert fromstring(archive.read("MetronInfo.xml")).findtext("AgeRating") == (
                "Teen" if right == "Unknown" else right
            )
            assert archive.read("page.jpg") == b"page bytes"
        assert (await refresh(sid))["counts"] == {"current": 1}
