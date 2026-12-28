"""The database checker can inspect metadata, but cannot choose values or change files."""

from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile, SystemConfig
from pullbox.models.character import CharacterOccurrence, LibraryCharacter
from pullbox.models.creator import CreatorCredit, CreatorProfile
from pullbox.models.issue_variant import IssueVariant, IssueVariantSource
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.publication import PublicationClassification
from pullbox.models.story_arc import IssueStoryArc, StoryArc
from pullbox.services.metadata_sync_exemption import KEY, size_receipt
from tests.integration.metadata_identity.test_database_check import _apply, _change, _preview
from tests.integration.metadata_identity.test_rescan_identity import _comic, _owned
from tests.integration.metadata_identity.test_rescan_ownership import _folder


async def test_relationships_report_crossed_owners_without_repair(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, series, _, _ = await _folder(db, tmp_path)
        link = await db.scalar(select(IssueExternalIdentity))
        other = Issue(series_id=series.id, issue_number=4, issue_number_text="4")
        db.add(other)
        await db.flush()
        cover = await db.scalar(select(IssueVariant).where(IssueVariant.issue_id == other.id))
        db.add_all(
            [
                IssueVariantSource(variant_id=cover.id, identity_id=link.id),
                PublicationClassification(
                    issue_identity_id=link.id,
                    identity_revision=link.revision,
                    external_id="102",
                    source="metron_api",
                    edition_types=[],
                    raw_labels={},
                ),
            ]
        )
        await db.commit()
    result = await _preview(factory, root, "relationships")
    assert {a["context"]["reason"] for a in result["actions"]} == {
        "variant_owner",
        "classification",
    }
    assert all(a["operation"] == "skip" for a in result["actions"])
    result["actions"][0]["operation"] = "repair"
    assert await _apply(factory, result) == 1
    assert (await _preview(factory, root, "relationships"))["actions"][0]["operation"] == "skip"


async def test_reviews_exclude_archived_history_and_optional_story_references(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, _, issue, _ = await _folder(db, tmp_path)
        link = await db.scalar(select(IssueExternalIdentity))
        parent = await db.scalar(select(SeriesExternalIdentity))
        person = CreatorProfile(namespace="metron", external_id="7", name="Example")
        character = LibraryCharacter(
            source="metron_api", external_id="8", name="Example", universe_id=""
        )
        arc = StoryArc(name="Archive", source_kind="pullbox", lifecycle="archived")
        db.add_all([person, character, arc])
        await db.flush()
        db.add_all(
            [
                CreatorCredit(
                    identity_id=link.id,
                    parent_id=parent.id,
                    profile_id=person.id,
                    scope="story",
                    source="metron_api",
                    credit_key="credit",
                    position=0,
                    content_external_id="77",
                    role="writer",
                    raw_role="Writer",
                    credited_as=person.name,
                ),
                CharacterOccurrence(
                    identity_id=link.id,
                    parent_id=parent.id,
                    character_id=character.id,
                    occurrence_key="appearance",
                ),
                IssueStoryArc(
                    story_arc_id=arc.id,
                    sequence_number=1,
                    source_ordinal=1,
                    resolution_state="resolved",
                    source_kind="pullbox",
                ),
            ]
        )
        await db.commit()
        assert not (await _preview(factory, root, "relationships"))["actions"]
        person.namespace = "comicvine"
        character.source = "locg"
        arc.lifecycle = "active"
        await db.commit()
    result = await _preview(factory, root, "relationships")
    assert {(a["context"]["reason"], a["record_id"]) for a in result["actions"]} == {
        ("credit", issue.id),
        ("character", issue.id),
        ("detached", arc.id),
    }


async def test_verified_provider_issue_without_parent_needs_review(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, _, issue, _ = await _folder(db, tmp_path)
        await db.delete(await db.scalar(select(SeriesExternalIdentity)))
        await db.commit()
    (finding,) = (await _preview(factory, root, "relationships"))["actions"]
    assert finding["record_id"] == issue.id and finding["context"]["reason"] == "provider_parent"
    assert finding["operation"] == "skip"


async def test_refresh_selected_details_only(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        root, series, issue, folder = await _folder(db, tmp_path)
        other = Issue(series_id=series.id, issue_number=4, issue_number_text="4")
        db.add(other)
        await db.flush()
        files = [
            _owned(root, i, _comic(folder, f"Lights {i.id}.cbz", ci="<Publisher>DC</Publisher>"))
            for i in [issue, other]
        ]
        db.add_all(files)
        await db.commit()
    result = await _preview(factory, root, "reindex")
    assert [a["record_id"] for a in result["actions"]] == [f.id for f in files]
    assert all(
        a["record_type"] == "library_file" and "Publisher" in a["description"]
        for a in result["actions"]
    )
    result["actions"] = result["actions"][:1]
    assert not await _apply(factory, result)
    async with factory() as db:
        assert (await db.get(LibraryFile, files[0].id)).parsed_publisher == "DC"
        assert (await db.get(LibraryFile, files[1].id)).parsed_publisher is None
        assert (await db.get(Issue, issue.id)).page_count is None
    current, pending = (await _preview(factory, root, "reindex"))["actions"]
    assert current["operation"] == "skip" and current["context"]["status"] == "current"
    assert pending["operation"] == "reindex"


@pytest.mark.parametrize(
    "case", ["missing", "mismatch", "shared", "sync_only", "revoked", "unsafe", "changed"]
)
async def test_refresh_exceptions_do_not_bypass_file_protection(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    limit = 1048576
    async with factory() as db:
        root, series, issue, folder = await _folder(db, tmp_path)
        path = _comic(folder, "Lights 003.cbz")
        with ZipFile(path, "a") as archive:
            archive.writestr("3.jpg", b"x" * (limit + 1))
            if case == "unsafe":
                archive.writestr("danger.exe", b"x")
        file = _owned(root, issue, path)
        db.add_all([file, SystemConfig(key="archive_size_limit_mb", value="1", value_type="int")])
        await db.flush()
        file.naming_snapshot = {
            KEY: size_receipt(
                file.id,
                root.id,
                root.path,
                str(path),
                series.id,
                issue.id,
                file.file_hash,
                limit,
                shared=case != "sync_only",
            )
        }
        if case == "missing":
            file.file_hash = None
            file.source_signature = None
        elif case == "mismatch":
            _change(path)
        await db.commit()
    before = path.read_bytes()
    result = await _preview(factory, root, "reindex")
    (action,) = result["actions"]
    assert action["record_type"] == "library_file"
    if case in ("shared", "revoked", "changed"):
        assert action["operation"] == "reindex"
        if case != "shared":
            async with factory.begin() as db:
                row = await db.get(LibraryFile, file.id)
                if case == "revoked":
                    row.naming_snapshot = {}
                else:
                    row.parsed_publisher = "Edited"
    else:
        assert action["operation"] == "skip"
        assert (
            action["context"]["status"]
            == {
                "missing": "missing_checksum",
                "mismatch": "checksum_mismatch",
                "sync_only": "oversized",
                "unsafe": "unsafe",
            }[case]
        )
        action["operation"] = "reindex"
    assert await _apply(factory, result) == int(case != "shared")
    async with factory() as db:
        row = await db.get(LibraryFile, file.id)
        assert row.page_count == (3 if case == "shared" else None)
        assert row.file_hash == file.file_hash
    assert path.read_bytes() == before
