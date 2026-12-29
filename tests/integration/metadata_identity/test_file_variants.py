"""Catalog knowledge is not proof of a library file's cover."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update

from pullbox.models import Issue, IssueCoverListing, LibraryFile, LibraryRoot
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.services import file_variants as covers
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


async def test_even_a_corroborated_filename_upc_cannot_assign_a_cover(digital):
    db, iid, file = digital
    result = await covers.review(db, iid, file.id)
    assert result and result.status == result.choice == "unidentified"
    assert result.variant_id is None
    with pytest.raises(covers.CoverChangedError):
        await covers.choose(db, iid, file.id, result.revision, "automatic")


async def test_reading_thumbnail_follows_only_a_current_primary_cover_choice(digital):
    from pullbox.models import IssueReaderState, User
    from pullbox.services.variant_artwork import variants
    from pullbox.ui.dashboard_routes import load_dashboard_continue_reading

    db, iid, file = digital
    user = User(username="cover-reader", password_hash="unused")
    db.add(user)
    await db.flush()
    issue = await db.get(Issue, iid)
    issue.cover_url = "https://example.test/cover.jpg"
    db.add(
        IssueReaderState(
            user_id=user.id,
            issue_id=iid,
            last_page_index=0,
            page_count=3,
            last_opened_at=datetime.now(UTC),
            content_revision="example",
        )
    )
    await db.flush()
    primary = f"/api/v1/issues/{iid}/cover?thumbnail=1"

    async def thumbnail():
        (card,) = await load_dashboard_continue_reading(db, user_id=user.id)
        return card.cover_url

    assert await thumbnail() == primary
    review = await covers.review(db, iid, file.id)
    chosen = next(o for o in review.options if "Momoko" in o.name)
    await covers.choose(db, iid, file.id, review.revision, str(chosen.id))
    selected = next(v for v in await variants(db, iid) if v.variant_id == chosen.id)
    assert await thumbnail() == selected.cover_url + "?thumbnail=1"
    file.source_signature = {"inode": 9999}
    await db.flush()
    assert await thumbnail() == primary


def _book(path):
    from zipfile import ZipFile

    from tests.unit.test_library_artwork import jpeg

    with ZipFile(path, "w") as comic:
        comic.writestr("1.jpg", jpeg())
        comic.writestr("ComicInfo.xml", b"<ComicInfo/>")
    return path.read_bytes()


async def test_export_preserves_independent_digital_cover_selections(digital, tmp_path):
    from pullbox.services import digital_copies as copies
    from pullbox.utilities.export_catalog import export_records

    db, iid, primary = digital
    path = tmp_path / "second.cbz"
    _book(path)
    copy = await copies.add(db, iid, primary.id, str(path))
    review = await covers.review(db, iid, copy.id)
    chosen = next(o for o in review.options if "Momoko" in o.name)
    await covers.choose(db, iid, copy.id, review.revision, str(chosen.id))
    fields = ["file_name", "digital_cover", "variants"]
    rows = {r["file_name"]: r for r in await export_records(db, fields, "files")}
    assert rows[primary.file_name]["digital_cover"] == {"status": "unidentified"}
    selected = rows[copy.file_name]["digital_cover"]
    assert selected["status"] == "manual" and selected["name"] == chosen.name
    variants = rows[primary.file_name]["variants"]
    assert variants == rows[copy.file_name]["variants"]
    assert variants[0]["category"] == "primary"
    assert any(v["name"] == chosen.name and v["providers"] for v in variants)
    assert (
        next(
            r
            for r in await export_records(db, fields, "owned")
            if r["file_name"] == primary.file_name
        )
        == rows[primary.file_name]
    )
    copy.source_signature = {"inode": 999}
    await db.flush()
    replaced = await export_records(db, ["file_name", "digital_cover"], "files")
    assert next(r["digital_cover"] for r in replaced if r["file_name"] == copy.file_name) == {
        "status": "unidentified"
    }


async def test_independent_copies_preserve_originals_and_primary(digital, tmp_path):
    from base64 import b64decode

    from pullbox.services import digital_copies as copies

    db, iid, primary = digital
    paths = [tmp_path / f"copy-{i}.cbz" for i in (1, 2)]
    books = [_book(path) for path in paths]
    first, second = [await copies.add(db, iid, primary.id, str(path)) for path in paths]
    assert first.issue_id is None and first.copy_issue_id == iid
    assert first.storage_mode == LibraryFileStorageMode.REFERENCED
    assert (
        first.page_count == 1
        and b64decode(first.original_metadata["ComicInfo.xml"]) == b"<ComicInfo/>"
    )
    for book in (primary, first, second):
        assert (await covers.review(db, iid, book.id)).status == "unidentified"
    view = await covers.review(db, iid, first.id)
    variant = next(o for o in view.options if "Momoko" in o.name)
    await covers.choose(db, iid, first.id, view.revision, str(variant.id))
    assert (await covers.review(db, iid, first.id)).variant_id == variant.id
    assert (await covers.review(db, iid, second.id)).status == "unidentified"
    assert (await covers.review(db, iid, primary.id)).status == "unidentified"
    assert await covers.review(db, iid + 1, first.id) is None
    for issue_id, file in [(iid, primary), (iid + 1, first)]:
        with pytest.raises(copies.CopyError):
            await copies.unlink(db, issue_id, file.id, covers.placement(file))
    with pytest.raises(copies.CopyError):
        await copies.unlink(db, iid, first.id, "0" * 64)
    await copies.unlink(db, iid, first.id, covers.placement(first))
    assert await db.get(LibraryFile, first.id) is None
    assert await db.get(LibraryFile, second.id) is second
    assert (
        await db.scalars(select(LibraryFile).where(LibraryFile.issue_id == iid))
    ).one() == primary
    assert books == [path.read_bytes() for path in paths]


async def test_copy_requires_distinct_safe_file_and_current_primary(digital, tmp_path):
    from pullbox.services import digital_copies as copies

    db, iid, primary = digital
    path = tmp_path / "other.cbz"
    _book(path)
    alias = tmp_path / "alias.cbz"
    alias.symlink_to(path)
    damaged = tmp_path / "bad.cbz"
    damaged.write_bytes(b"not a comic")
    for bad in (alias, damaged, tmp_path.parent / "outside.cbz", primary.file_path):
        with pytest.raises(copies.CopyError):
            await copies.add(db, iid, primary.id, str(bad))
    with pytest.raises(copies.CopyError):
        await copies.add(db, iid, primary.id + 1, str(path))
    book = await copies.add(db, iid, primary.id, str(path))
    with pytest.raises(copies.CopyError):
        await copies.add(db, iid, primary.id, str(path))
    view = await covers.review(db, iid, book.id)
    path.unlink()
    with pytest.raises(covers.CoverChangedError):
        await covers.choose(db, iid, book.id, view.revision, str(view.options[-1].id))
    await copies.unlink(db, iid, book.id, covers.placement(book))


async def test_printing_follows_the_selected_file_not_the_issue_label(digital):
    from pullbox.models import IssueEdition

    db, iid, file = digital
    edition = IssueEdition(
        issue_id=iid, edition_key="library", variant_name="Direct Edition", printing="First"
    )
    db.add(edition)
    await db.execute(
        update(IssueCoverListing)
        .where(IssueCoverListing.external_id == "6632506")
        .values(printing="2nd Printing", category="reprint")
    )
    await synchronize(db, [iid])
    view = await covers.review(db, iid, file.id)
    assert view.status == "unidentified" and view.printing is None and view.name is None
    option = next(o for o in view.options if "Alternate Artist" in o.name)
    assert option.is_reprint and option.printing == 2
    saved = await covers.choose(db, iid, file.id, view.revision, str(option.id))
    assert saved.name == option.name and saved.printing == 2 and saved.is_reprint
    assert await covers.review(db, iid, file.id) == saved
    primary = next(o for o in saved.options if o.name == "Cover A")
    selected = await covers.choose(db, iid, file.id, saved.revision, str(primary.id))
    assert selected.name == "Cover A" and selected.printing is None
    cleared = await covers.choose(db, iid, file.id, selected.revision, "unidentified")
    assert cleared.printing is None and cleared.name is None and cleared.is_reprint is None
    await db.refresh(edition)
    assert (edition.variant_name, edition.printing) == ("Direct Edition", "First")


async def test_changed_printing_rejects_stale_choice_even_when_label_is_the_same(digital):
    db, iid, file = digital
    before = await covers.review(db, iid, file.id)
    selected = next(o for o in before.options if "Alternate Artist" in o.name)
    for printing in (None, "2nd Printing", "3rd Printing"):
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.external_id == "6632506")
            .values(printing=printing, category="reprint")
        )
        await synchronize(db, [iid])
        with pytest.raises(covers.CoverChangedError):
            await covers.choose(db, iid, file.id, before.revision, str(selected.id))
        before = await covers.review(db, iid, file.id)
        current = next(o for o in before.options if o.id == selected.id)
        assert current.name == selected.name and current.is_reprint
        assert current.printing == (int(printing[0]) if printing else None)
        assert before.status == "unidentified"


async def test_manual_correction_and_clear_without_writing_file_or_issue(digital):
    db, iid, file = digital
    result = await covers.review(db, iid, file.id)
    assert result and result.status == "unidentified"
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
    assert cleared.variant_id is None
    assert file.naming_snapshot == {"source_path": f"/imports/Book [UPC {UPC}].cbz"}
    assert (await db.get(Issue, iid)).status == IssueStatus.OWNED
    assert await covers.review(db, iid + 1, file.id) is None


async def test_copy_cannot_be_imported_over_primary_or_read_after_replacement(digital, tmp_path):
    from pullbox.core.exceptions import ConfigurationError, ValidationError
    from pullbox.core.file_ops import register_library_file
    from pullbox.core.page_sources import PageSourceError
    from pullbox.models.library import MatchConfidence
    from pullbox.services import digital_copies as copies
    from pullbox.services.issue_file_service import delete_issue_library_file
    from pullbox.services.reader_content_service import (
        load_reader_source_record,
        resolve_reader_source,
    )

    db, iid, primary = digital
    path = tmp_path / "extra.cbz"
    _book(path)
    book = await copies.add(db, iid, primary.id, str(path))
    with pytest.raises(ValidationError, match="additional digital copies"):
        await delete_issue_library_file(db, iid)
    with pytest.raises(ConfigurationError, match="additional digital copy"):
        await register_library_file(
            db, path, await db.get(Issue, iid), MatchConfidence.MANUAL, transfer_method="move"
        )
    with pytest.raises(PageSourceError):
        await load_reader_source_record(db, iid, copy_id=primary.id)
    source = await load_reader_source_record(db, iid, copy_id=book.id)
    assert resolve_reader_source(source).path == path
    assert (await load_reader_source_record(db, iid)).library_file_id == primary.id
    path.write_bytes(b"unverified replacement")
    with pytest.raises(PageSourceError):
        resolve_reader_source(source)
    await copies.unlink(db, iid, book.id, covers.placement(book))
    with pytest.raises(PageSourceError):
        await load_reader_source_record(db, iid, copy_id=book.id)


async def test_copy_rejects_conflicting_embedded_provider_and_disabled_nested_root(
    digital, tmp_path
):
    from zipfile import ZipFile

    from pullbox.services import digital_copies as copies

    db, iid, primary = digital
    path = tmp_path / "conflict.cbz"
    _book(path)
    with ZipFile(path, "a") as comic:
        comic.writestr(
            "MetronInfo.xml",
            '<MetronInfo><IDS><ID source="Metron" primary="true">987654</ID></IDS></MetronInfo>',
        )
    with pytest.raises(copies.CopyError, match="Metron"):
        await copies.add(db, iid, primary.id, str(path))
    nested = tmp_path / "blocked"
    nested.mkdir()
    db.add(LibraryRoot(name="Blocked", path=str(nested), allow_referenced_registrations=False))
    await db.flush()
    _book(nested / "extra.cbz")
    with pytest.raises(copies.CopyError, match="library folder"):
        await copies.add(db, iid, primary.id, str(nested / "extra.cbz"))
    assert not await db.scalar(select(LibraryFile.id).where(LibraryFile.copy_issue_id == iid))


async def test_file_replacement_and_catalog_split_do_not_reassign_a_manual_choice(digital):
    db, iid, file = digital
    result = await covers.review(db, iid, file.id)
    assert result and result.status == "unidentified"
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
    assert changed.printing is None and changed.is_reprint is None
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


async def test_losing_a_corroborating_provider_does_not_discard_a_choice(digital):
    db, iid, file = digital
    view = await covers.review(db, iid, file.id)
    selected = next(o for o in view.options if "Momoko" in o.name)
    await covers.choose(db, iid, file.id, view.revision, str(selected.id))
    await db.execute(delete(IssueCoverListing).where(IssueCoverListing.source == "metron_api"))
    await synchronize(db, [iid])
    assert (await covers.review(db, iid, file.id)).variant_id == selected.id


async def test_unlinked_choice_requires_review(digital):
    db, iid, file = digital
    view = await covers.review(db, iid, file.id)
    selected = next(o for o in view.options if "Alternate Artist" in o.name)
    await covers.choose(db, iid, file.id, view.revision, str(selected.id))
    await db.execute(delete(IssueCoverListing).where(IssueCoverListing.external_id == "6632506"))
    await synchronize(db, [iid])
    view = await covers.review(db, iid, file.id)
    assert view.status == "review" and not view.name
    assert (
        await covers.choose(db, iid, file.id, view.revision, "unidentified")
    ).status == "unidentified"


async def test_reset_decision_after_last_listing_disappears(digital):
    db, iid, file = digital
    view = await covers.review(db, iid, file.id)
    await covers.choose(db, iid, file.id, view.revision, str(view.options[-1].id))
    await db.execute(delete(IssueCoverListing))
    await synchronize(db, [iid])
    stale = await covers.review(db, iid, file.id)
    assert stale.status == "review" and not stale.options and not stale.variant_id
    assert await covers.choose(db, iid, file.id, stale.revision, "unidentified") is None
    assert await covers.review(db, iid, file.id) is None
