"""Catalog knowledge is not proof of a library file's cover."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update

from pullbox.models import Issue, IssueCoverListing, LibraryFile, LibraryRoot
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.services import file_variants as covers
from pullbox.services.variant_facts import record_primary
from pullbox.services.variant_registry import synchronize
from tests.integration.metadata_identity import test_variant_artwork
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)

linked = test_variant_artwork.linked
UPC = "75960620427400141"


@pytest.fixture
async def digital(linked, tmp_path):
    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        root = LibraryRoot(name="Copies", path=str(tmp_path), allow_managed_writes=False)
        db.add(root)
        await db.flush()
        file = LibraryFile(
            file_path=str(tmp_path / "book.cbz"),
            file_name="book.cbz",
            file_size=123,
            file_format=FileFormat.CBZ,
            file_modified_at=datetime.now(UTC),
            issue_id=iid,
            library_root_id=root.id,
            storage_mode=LibraryFileStorageMode.REFERENCED,
            naming_snapshot={"source_path": f"/imports/Book [UPC {UPC}].cbz"},
            source_signature={"inode": 42},
        )
        db.add(file)
        issue = await db.get(Issue, iid)
        issue.status = IssueStatus.OWNED
        await synchronize(db, [iid])
        yield db, iid, file


async def test_auto_needs_unique_full_independently_corroborated_file_upc(digital):
    db, iid, file = digital
    result = await covers.review(db, iid, file.id)
    assert result and result.status == "automatic"
    assert "Momoko" in result.name
    assert result.variant_id == next(o.id for o in result.options if "Momoko" in o.name)
    for source in (
        f"/{UPC}/Book.cbz",
        "Series [UPC 759606204274].cbz",
        f"Book {UPC} 75960620427400121.cbz",
        "Book.cbz",
    ):
        file.naming_snapshot = {"source_path": source, "issue": {"upc": UPC}}
        assert (await covers.review(db, iid, file.id)).status == "unidentified"
    file.naming_snapshot = {"source_path": f"Book {UPC}.cbz"}
    await record_primary(db, iid, "locg", "4149670", UPC, None, None)
    assert (await covers.review(db, iid, file.id)).status == "unidentified"
    await record_primary(db, iid, "gcd_local", "9000", "75960620427400121", None, None)
    assert (await covers.review(db, iid, file.id)).status == "unidentified"


async def test_manual_correction_clear_and_restore_without_writing_file_or_issue(digital):
    db, iid, file = digital
    result = await covers.review(db, iid, file.id)
    assert result and result.status == "automatic"
    primary = next(item for item in result.options if item.name == "Cover A")
    edit = await covers.choose(db, iid, file.id, result.revision, str(primary.id))
    assert (edit.status, edit.name) == ("manual", "Cover A")
    with pytest.raises(covers.CoverChangedError):
        await covers.choose(db, iid, file.id, result.revision, "unidentified")
    with pytest.raises(covers.CoverChangedError):
        await covers.choose(db, iid, file.id, edit.revision, "999999")
    cleared = await covers.choose(db, iid, file.id, edit.revision, "unidentified")
    assert cleared.name is None
    assert (await covers.review(db, iid, file.id)).choice == "unidentified"
    restored = await covers.choose(db, iid, file.id, cleared.revision, "automatic")
    assert restored.status == "automatic"
    assert file.naming_snapshot == {"source_path": f"/imports/Book [UPC {UPC}].cbz"}
    assert (await db.get(Issue, iid)).status == IssueStatus.OWNED
    assert await covers.review(db, iid + 1, file.id) is None


async def test_file_replacement_and_catalog_split_do_not_reassign_a_manual_choice(digital):
    db, iid, file = digital
    result = await covers.review(db, iid, file.id)
    assert result and result.status == "automatic"
    selected = next(item for item in result.options if "Momoko" in item.name)
    saved = await covers.choose(db, iid, file.id, result.revision, str(selected.id))
    await db.execute(
        update(IssueCoverListing)
        .where(IssueCoverListing.source == "metron_api")
        .values(barcode="75960620427400121")
    )
    await synchronize(db, [iid])
    changed = await covers.review(db, iid, file.id)
    assert changed.status == "review" and changed.name is None
    with pytest.raises(covers.CoverChangedError):
        await covers.choose(db, iid, file.id, saved.revision, str(selected.id))
    await covers.choose(db, iid, file.id, changed.revision, str(selected.id))
    file.source_signature = {"inode": 99}
    file.naming_snapshot = {"source_path": "replacement.cbz"}
    assert (await covers.review(db, iid, file.id)).status == "unidentified"
    from pullbox.models import LibraryFileVariant

    await db.execute(delete(LibraryFile).where(LibraryFile.id == file.id))
    assert not await db.scalar(select(LibraryFileVariant.id))


async def test_multiple_files_require_an_explicit_file_workflow(digital):
    db, iid, file = digital
    first = await covers.review(db, iid, file.id)
    db.add(
        LibraryFile(
            file_path=file.file_path + ".other.cbz",
            file_name="other.cbz",
            file_format=file.file_format,
            file_size=123,
            file_modified_at=datetime.now(UTC),
            library_root_id=file.library_root_id,
            issue_id=iid,
        )
    )
    await db.flush()
    assert await covers.review(db, iid, file.id) is None
    with pytest.raises(covers.CoverChangedError):
        await covers.choose(db, iid, file.id, first.revision, "unidentified")


async def test_one_provider_in_two_feeds_cannot_identify_a_file(digital):
    db, iid, file = digital
    await db.execute(delete(IssueCoverListing).where(IssueCoverListing.source == "metron_api"))
    await synchronize(db, [iid])
    assert (await covers.review(db, iid, file.id)).status == "unidentified"


async def test_unlinked_choice_is_not_silently_replaced_by_auto(digital):
    db, iid, file = digital
    view = await covers.review(db, iid, file.id)
    selected = next(o for o in view.options if "Alternate Artist" in o.name)
    await covers.choose(db, iid, file.id, view.revision, str(selected.id))
    await db.execute(delete(IssueCoverListing).where(IssueCoverListing.external_id == "6632506"))
    await synchronize(db, [iid])
    view = await covers.review(db, iid, file.id)
    assert view.status == "review" and not view.name
    assert (await covers.choose(db, iid, file.id, view.revision, "automatic")).status == "automatic"


async def test_reset_decision_after_last_listing_disappears(digital):
    db, iid, file = digital
    view = await covers.review(db, iid, file.id)
    await covers.choose(db, iid, file.id, view.revision, str(view.variant_id))
    await db.execute(delete(IssueCoverListing))
    await synchronize(db, [iid])
    stale = await covers.review(db, iid, file.id)
    assert stale.status == "review" and not stale.options and not stale.variant_id
    assert await covers.choose(db, iid, file.id, stale.revision, "automatic") is None
    assert await covers.review(db, iid, file.id) is None
