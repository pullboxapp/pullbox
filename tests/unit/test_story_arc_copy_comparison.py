from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest

from pullbox.services.story_arc_copy_comparison import compare_arc_contents


def write(path, entries, method=ZIP_STORED):
    with ZipFile(path, "w", method) as archive:
        for name, data in entries:
            archive.writestr(name, data)


@pytest.mark.parametrize(
    ("old", "new", "kind", "message"),
    [
        ([("1.jpg", "a")], [("1.jpg", "a"), ("2.jpg", "b")], "pages", "2 pages"),
        ([("1.jpg", "a")], [("1.jpg", "b")], "pages", "different content"),
        (
            [("1.jpg", "a"), ("2.jpg", "b")],
            [("1.jpg", "b"), ("2.jpg", "a")],
            "pages",
            "different order",
        ),
        (
            [("1.jpg", "a")],
            [("1.jpg", "a"), ("MetronInfo.xml", "m")],
            "metadata",
            "MetronInfo.xml added",
        ),
        (
            [("1.jpg", "a"), ("ComicInfo.xml", "a")],
            [("1.jpg", "a"), ("ComicInfo.xml", "b")],
            "metadata",
            "ComicInfo.xml updated",
        ),
        (
            [("1.jpg", "a"), ("ComicInfo.xml", "a")],
            [("1.jpg", "a")],
            "metadata",
            "ComicInfo.xml removed",
        ),
        (
            [("2.jpg", "a"), ("10.jpg", "b")],
            [("10.jpg", "b"), ("2.jpg", "a")],
            "packaging",
            "Only the archive packaging differs",
        ),
        (
            [("1.jpg", "a"), ("notes.txt", "a")],
            [("1.jpg", "a"), ("notes.txt", "b")],
            "other",
            "Other archive files",
        ),
        ([("1.jpg", "a")], [("2.jpg", "a")], "other", "Page filenames"),
    ],
)
def test_explains_verified_difference(tmp_path: Path, old, new, kind, message):
    a, b = tmp_path / "old", tmp_path / "new"
    write(a, old)
    write(b, new, ZIP_DEFLATED)
    with a.open("rb") as x, b.open("rb") as y:
        reason = compare_arc_contents(x, y)
    assert reason.kind == kind
    assert message in " ".join((reason.pages, *reason.details))


def test_unreadable_or_unsafe_contents_never_report_equivalence(tmp_path: Path):
    a, b = tmp_path / "old", tmp_path / "new"
    write(a, [("1.jpg", "a")])
    for entries in (None, [("../cover.jpg", "a")], [("notes.txt", "a")]):
        if entries is None:
            b.write_bytes(b"not a zip")
        else:
            write(b, entries)
        with a.open("rb") as x, b.open("rb") as y:
            reason = compare_arc_contents(x, y)
        assert reason.kind == "unverified"
        assert "identical" not in reason.pages


def test_equal_size_pages_are_compared_by_content_and_updates_can_be_mixed(tmp_path: Path):
    a, b = tmp_path / "old", tmp_path / "new"
    write(a, [("1.jpg", "abc"), ("ComicInfo.xml", "old")])
    write(b, [("1.jpg", "def"), ("ComicInfo.xml", "new")])
    assert a.stat().st_size == b.stat().st_size
    with a.open("rb") as x, b.open("rb") as y:
        reason = compare_arc_contents(x, y)
    assert reason.kind == "pages"
    assert "ComicInfo.xml updated." in reason.details


def test_archive_comment_is_not_silently_classified_as_packaging(tmp_path: Path):
    a, b = tmp_path / "old", tmp_path / "new"
    for path in (a, b):
        write(path, [("1.jpg", "abc")])
    with ZipFile(b, "a") as archive:
        archive.comment = b"comic metadata"
    with a.open("rb") as x, b.open("rb") as y:
        assert compare_arc_contents(x, y).kind == "other"


def test_comparison_honors_operator_reader_limit(tmp_path: Path, monkeypatch):
    from pullbox.config import get_settings
    from pullbox.services import story_arc_copy_comparison as comparison

    monkeypatch.setattr(comparison, "get_settings", lambda: settings)
    settings = get_settings().model_copy(update={"reader_max_entries": 1})
    a, b = tmp_path / "old", tmp_path / "new"
    write(a, [("1.jpg", "x")])
    write(b, [("1.jpg", "x"), ("2.jpg", "y")])
    with a.open("rb") as x, b.open("rb") as y:
        reason = compare_arc_contents(x, y)
    assert reason.kind == "unverified"
    assert "too many entries" in reason.details[0]


@pytest.mark.parametrize(
    ("change", "automatic"),
    [
        ("update", True),
        ("add", True),
        ("remove", False),
        ("nested", False),
        ("rename", False),
        ("comment", False),
        ("malformed", False),
        ("other_root", False),
        ("extras", False),
        ("packaging", False),
    ],
)
def test_only_verified_root_metadata_can_follow_the_original(tmp_path, change, automatic):
    a, b = tmp_path / "old", tmp_path / "new"
    old = {
        "1.jpg": "page",
        "ComicInfo.xml": "<ComicInfo/>",
        "archive/ComicInfo.xml": "retained nested XML",
    }
    new = {**old, "ComicInfo.xml": "<ComicInfo><Title>New</Title></ComicInfo>"}
    if change == "add":
        new = {**old, "MetronInfo.xml": "<MetronInfo/>"}
    elif change == "remove":
        del new["ComicInfo.xml"]
    elif change == "nested":
        new["archive/ComicInfo.xml"] = "not a root change"
    elif change == "rename":
        new["comicinfo.xml"] = new.pop("ComicInfo.xml")
    elif change == "malformed":
        new["ComicInfo.xml"] = "<ComicInfo>"
    elif change == "other_root":
        new["ComicInfo.xml"] = "<Other/>"
    elif change == "extras":
        new["note.txt"] = "changed"
    elif change == "packaging":
        new = old
    write(a, old.items())
    write(b, new.items(), ZIP_DEFLATED)
    if change == "comment":
        with ZipFile(b, "a") as archive:
            archive.comment = b"new comment"
    with a.open("rb") as x, b.open("rb") as y:
        assert compare_arc_contents(x, y).automatic_metadata_update is automatic
