"""Recommendations and old file locks must not authorize a rating replacement."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import Issue, LibraryFile
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    SharedAgeRating,
    field_domain,
)
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state, library_read
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_sync import pair_review_reason
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress


@asynccontextmanager
async def rating_pair(
    db, tmp_path, left, right, *, label="Teen Plus", evidence="provider", legacy=None
):
    async with prepared(db, tmp_path) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        source = {
            "provider": MetadataSource.METRON_API,
            "gcd": MetadataSource.GCD_API_V2,
            "gcd_not_embedded": MetadataSource.GCD_LOCAL,
        }.get(evidence)
        with ZipFile(staged.path) as original, ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", original.read("page.jpg"))
            for document, value in (("ComicInfo", left), ("MetronInfo", right)):
                name = document + ".xml"
                end = f"</{document}>".encode()
                xml = original.read(name)
                if document == "MetronInfo" and evidence == "gcd":
                    xml = xml.replace(
                        b"</IDS>", b'<ID source="Grand Comics Database">37</ID></IDS>'
                    )
                if value:
                    xml = xml.replace(end, f"<AgeRating>{value}</AgeRating>".encode() + end)
                archive.writestr(name, xml)
        async with db.begin() as session:
            if evidence in {"gcd", "gcd_not_embedded"}:
                sid = plan.target.binding.metadata.series.local_id
                claim = dict(
                    identity_namespace="gcd",
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
                session.add(SeriesExternalIdentity(series_id=sid, external_id="15", **claim))
                session.add(IssueExternalIdentity(issue_id=iid, external_id="37", **claim))
            (await session.get(Issue, iid)).content_rating = label
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            await session.flush()
            member = (await issue_editor_state(session, iid)).issues[0]
            kind = MetadataEntityKind.ISSUE
            origins = []
            if label:
                origins.append(
                    FieldOrigin(
                        field="content_rating",
                        domain=field_domain(kind, "content_rating"),
                        source=source,
                        user_override=evidence == "manual",
                        observed_at=datetime.now(UTC),
                    )
                )
            if legacy is not None:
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
                values=member.values.model_copy(update={"age_rating": legacy}),
                origins=tuple(origins),
            )
            await save_metadata_baselines(session, [MetadataBaselineWrite(iid, baseline)])
        yield iid, path


@pytest.mark.parametrize(
    ("label", "right", "evidence", "recommended"),
    [
        ("Rated T+ / Teen Plus", "Unknown", "gcd", True),
        ("Rated T+ / Teen Plus", "Unknown", "gcd_not_embedded", False),
        ("Rated Teen+", "Teen Plus", "provider", True),
        ("Teen Plus", "Teen", "provider", True),
        (None, "Teen Plus", "provider", False),
        ("Teen Plus", "Teen", "manual", False),
        ("Teen Plus", "Teen", "unattributed", False),
        ("Teen Plus", "Mature", "provider", False),
    ],
)
async def test_teen_plus_recommendation_requires_verified_evidence(
    identity_probe_db, tmp_path, label, right, evidence, recommended
):
    _, sec_db, _ = identity_probe_db
    async with rating_pair(sec_db, tmp_path, "Teen", right, label=label, evidence=evidence) as (
        iid,
        path,
    ):
        before = path.read_bytes()
        async with sec_db() as session:
            library = library_read(await issue_editor_state(session, iid))
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert pair_review_reason(pair) is not None
            editor = await prepare_file_metadata(
                session, iid, editor=ManagedIssueReview(library_revision=library.revision)
            )
            for preview in (editor.preview, pair.preview):
                row = next(c for c in preview.conflicts if c.key == "xml.AgeRating")
                assert not row.selected and not row.fill_source
                assert ("Recommended" in row.note) == recommended
                if recommended:
                    assert "Teen Plus" in row.note
                    assert ("GCD API" if evidence == "gcd" else "Metron") in row.note
                    assert "ComicInfo.xml" in row.note and "confirmation" in row.note
                if not label:
                    assert "Teen and Teen Plus" in row.note
            if recommended:
                choice = ManagedIssueReview(
                    library_revision=library.revision,
                    file_revision=editor.preview.editor_file_revision,
                    edits={"content_rating": {"source": "library", "protect": False}},
                )
                plan = await prepare_file_metadata(session, iid, editor=choice)
                assert plan.preview.rating_confirmation == "Remove ComicInfo rating"
                assert plan.issue.values.content_rating.label == label
        assert path.read_bytes() == before


async def test_legacy_metron_only_rating_names_the_available_choice(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with (
        rating_pair(
            factory, tmp_path, None, "Teen Plus", label="Teen", legacy=SharedAgeRating.TEEN_PLUS
        ) as (iid, _),
        factory() as session,
    ):
        library = library_read(await issue_editor_state(session, iid))
        editor = await prepare_file_metadata(
            session, iid, editor=ManagedIssueReview(library_revision=library.revision)
        )
        (conflict,) = editor.preview.conflicts
        assert {o.source for o in conflict.options} == {"library", "MetronInfo.xml"}
        assert "Protected file rating: Teen Plus" in conflict.note
        assert "Choose MetronInfo.xml" in conflict.note


@pytest.mark.parametrize("source", ["ComicInfo.xml", "MetronInfo.xml", "library"])
async def test_legacy_rating_lock_is_reviewed_and_retained_when_kept(
    identity_probe_db, tmp_path, source
):
    _, sec_db, _ = identity_probe_db
    async with rating_pair(
        sec_db, tmp_path, "Adults Only 18+", "Adult", legacy=SharedAgeRating.ADULTS_ONLY
    ) as (iid, path):
        before = path.read_bytes()
        async with sec_db() as session:
            library = library_read(await issue_editor_state(session, iid))
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert pair_review_reason(pair) is not None
            preview = (
                await prepare_file_metadata(
                    session, iid, editor=ManagedIssueReview(library_revision=library.revision)
                )
            ).preview
            (conflict,) = preview.conflicts
            assert "Protected file rating: Adults Only" in conflict.note
            assert (
                "Protected file rating: Adults Only" in library.publication_notes["content_rating"]
            )
            assert "Recommended" not in conflict.note
            edit = {"source": "library", "protect": False}
            if source != "library":
                field = next(f for f in preview.editor_fields if f.key == "issue.content_rating")
                option = next(o for o in field.options if o.source == source)
                edit.update(
                    source="custom",
                    value=option.value,
                    selection={"source": source, "proof": option.proof},
                )
            draft = ManagedIssueReview(
                library_revision=library.revision,
                file_revision=preview.editor_file_revision,
                edits={"content_rating": edit},
            )
            plan = await prepare_file_metadata(session, iid, editor=draft)
            assert plan.preview.ready
            assert plan.preview.rating_confirmation == (
                "Remove ComicInfo rating" if source == "library" else "Adults Only"
            )
            result = plan.preview.rating_result
            assert result.protected == (source != "library")
            assert (result.comicinfo, result.metroninfo) == (
                (None, "Teen Plus") if source == "library" else ("Adults Only 18+", "Adult")
            )

        async def write():
            await write_file_metadata(
                sec_db,
                iid,
                plan.preview.review_key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
                editor=draft,
            )

        with pytest.raises(ArchivePublicationError):
            await write()
        assert path.read_bytes() == before
        draft.confirmed_rating = plan.preview.rating_confirmation
        await write()
        async with sec_db() as session:
            state = await issue_editor_state(session, iid)
            reopened = library_read(state)
            assert "content_rating" not in reopened.publication_notes
            assert ("content_rating" in reopened.protected_fields) == (source != "library")
            assert reopened.xml_rating_choice == (
                "Teen Plus" if source == "library" else "Adults Only"
            )
            if source != "library":
                assert reopened.source_labels["content_rating"] == source
            checked = await prepare_file_metadata(
                session, iid, editor=ManagedIssueReview(library_revision=reopened.revision)
            )
            assert checked.preview.ready and not checked.preview.conflicts


async def test_replacing_legacy_rating_requires_review_even_without_removal(
    identity_probe_db, tmp_path
):
    _, sec_db, _ = identity_probe_db
    async with rating_pair(
        sec_db, tmp_path, "Mature 17+", "Mature", label="Teen", legacy=SharedAgeRating.MATURE
    ) as (iid, path):
        before = path.read_bytes()
        async with sec_db() as session:
            library = library_read(await issue_editor_state(session, iid))
            preview = (
                await prepare_file_metadata(
                    session, iid, editor=ManagedIssueReview(library_revision=library.revision)
                )
            ).preview
            draft = ManagedIssueReview(
                library_revision=library.revision,
                file_revision=preview.editor_file_revision,
                edits={"content_rating": {"source": "library", "protect": False}},
            )
            plan = await prepare_file_metadata(session, iid, editor=draft)
            assert plan.preview.ready and not plan.preview.editor_direct_save
            assert plan.issue.values.age_rating == SharedAgeRating.TEEN
        assert before == path.read_bytes()
