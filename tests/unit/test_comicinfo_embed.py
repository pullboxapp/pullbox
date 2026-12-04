"""Tests for ComicInfo.xml merge behavior."""

from __future__ import annotations

import os
import stat
import xml.etree.ElementTree as ET
import zipfile
from typing import TYPE_CHECKING

import pytest

from pullbox.utilities.comicinfo import embed_comicinfo_in_cbz, materialize_cbz_with_comicinfo

if TYPE_CHECKING:
    from pathlib import Path


def _write_cbz(path: Path, comicinfo_xml: str) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("page001.jpg", b"image")
        archive.writestr("ComicInfo.xml", comicinfo_xml)


def _read_comicinfo(path: Path) -> dict[str, str]:
    with zipfile.ZipFile(path, "r") as archive:
        xml_content = archive.read("ComicInfo.xml").decode("utf-8")
    root = ET.fromstring(xml_content)
    return {child.tag: child.text or "" for child in root}


@pytest.mark.parametrize("operation", ["embed", "copy", "exclusive-copy", "move"])
@pytest.mark.parametrize("mode", [0o640, 0o600, 0o2644])
@pytest.mark.parametrize("named_stage", [False, True])
def test_rewrite_keeps_ordinary_permissions(tmp_path, operation, mode, named_stage):
    source = tmp_path / "issue.cbz"
    _write_cbz(source, "<ComicInfo/>")
    source.chmod(mode)
    original = source.read_bytes()
    stage = tmp_path / "working.cbz" if named_stage else None
    if operation == "embed":
        target = source
        embed_comicinfo_in_cbz(source, {"Series": "New"}, temp_path=stage)
    else:
        target = tmp_path / "library" / "new.cbz"
        materialize_cbz_with_comicinfo(
            source,
            target,
            {"Series": "New"},
            temp_path=stage,
            transfer_method="move" if operation == "move" else "copy",
            exclusive_copy=operation == "exclusive-copy",
        )
        if operation != "move":
            assert source.read_bytes() == original
            assert stat.S_IMODE(source.stat().st_mode) == mode
    assert stat.S_IMODE(target.stat().st_mode) == mode & 0o777
    assert _read_comicinfo(target)["Series"] == "New"


def test_rewrite_on_mount_rejecting_chmod_publishes_without_widening_access(
    tmp_path,
    monkeypatch,
):
    source = tmp_path / "issue.cbz"
    _write_cbz(source, "<ComicInfo/>")
    source.chmod(0o640)

    def deny(_fd, _mode):
        raise PermissionError("chmod unsupported")

    monkeypatch.setattr(os, "fchmod", deny)
    assert embed_comicinfo_in_cbz(source, {"Series": "New"})
    assert stat.S_IMODE(source.stat().st_mode) == 0o600


def test_chmod_failure_keeps_original_if_replacement_would_grant_access(tmp_path, monkeypatch):
    source = tmp_path / "read-only.cbz"
    _write_cbz(source, "<ComicInfo/>")
    original = source.read_bytes()
    source.chmod(0o400)

    def deny(_fd, _mode):
        raise PermissionError("chmod unsupported")

    monkeypatch.setattr(os, "fchmod", deny)
    with pytest.raises(PermissionError):
        embed_comicinfo_in_cbz(source, {"Series": "New"})
    assert source.read_bytes() == original
    assert list(tmp_path.iterdir()) == [source]


def test_embed_comicinfo_overwrites_expanded_authoritative_fields(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "issue.cbz"
    _write_cbz(
        archive_path,
        """
        <ComicInfo>
          <Series>Old Series</Series>
          <Summary>Old summary</Summary>
          <Writer>Old Writer</Writer>
          <Penciller>Old Penciller</Penciller>
          <Inker>Old Inker</Inker>
          <Colorist>Old Colorist</Colorist>
          <Letterer>Old Letterer</Letterer>
          <CoverArtist>Old Cover Artist</CoverArtist>
          <Editor>Old Editor</Editor>
          <PageCount>12</PageCount>
          <Count>6</Count>
          <Genre>Existing Genre</Genre>
          <Tags>Existing Tags</Tags>
          <CustomField>Keep Me</CustomField>
        </ComicInfo>
        """,
    )

    embed_comicinfo_in_cbz(
        archive_path,
        {
            "Series": "New Series",
            "Summary": "New summary",
            "Writer": "New Writer",
            "Penciller": "New Penciller",
            "Inker": "New Inker",
            "Colorist": "New Colorist",
            "Letterer": "New Letterer",
            "CoverArtist": "New Cover Artist",
            "Editor": "New Editor",
            "PageCount": 24,
            "Count": 10,
            "Genre": "New Genre",
            "Tags": "New Tags",
        },
    )

    fields = _read_comicinfo(archive_path)

    assert fields["Series"] == "New Series"
    assert fields["Summary"] == "New summary"
    assert fields["Writer"] == "New Writer"
    assert fields["Penciller"] == "New Penciller"
    assert fields["Inker"] == "New Inker"
    assert fields["Colorist"] == "New Colorist"
    assert fields["Letterer"] == "New Letterer"
    assert fields["CoverArtist"] == "New Cover Artist"
    assert fields["Editor"] == "New Editor"
    assert fields["PageCount"] == "24"
    assert fields["Count"] == "10"
    assert fields["Genre"] == "Existing Genre"
    assert fields["Tags"] == "Existing Tags"
    assert fields["CustomField"] == "Keep Me"


def test_embed_comicinfo_preserves_authoritative_fields_when_pullbox_has_no_value(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "issue.cbz"
    _write_cbz(
        archive_path,
        """
        <ComicInfo>
          <Summary>Existing summary</Summary>
          <Writer>Existing Writer</Writer>
          <PageCount>22</PageCount>
          <Count>4</Count>
        </ComicInfo>
        """,
    )

    embed_comicinfo_in_cbz(
        archive_path,
        {
            "Summary": None,
            "Writer": None,
            "PageCount": None,
            "Count": None,
        },
    )

    fields = _read_comicinfo(archive_path)

    assert fields["Summary"] == "Existing summary"
    assert fields["Writer"] == "Existing Writer"
    assert fields["PageCount"] == "22"
    assert fields["Count"] == "4"


def test_embed_comicinfo_drops_stale_retailer_web_and_notes_without_replacements(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "issue.cbz"
    _write_cbz(
        archive_path,
        """
        <ComicInfo>
          <Series>Old Series</Series>
          <Web>https://www.amazon.com/dp/B09DEADLINK</Web>
          <Notes>Imported from Comixology [cvid:12345]</Notes>
          <Genre>Existing Genre</Genre>
        </ComicInfo>
        """,
    )

    embed_comicinfo_in_cbz(
        archive_path,
        {
            "Series": "New Series",
            "Web": None,
            "Notes": None,
        },
    )

    fields = _read_comicinfo(archive_path)

    assert fields["Series"] == "New Series"
    assert "Web" not in fields
    assert "Notes" not in fields
    assert fields["Genre"] == "Existing Genre"


def test_embed_comicinfo_replaces_stale_retailer_fields_with_pullbox_values(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "issue.cbz"
    _write_cbz(
        archive_path,
        """
        <ComicInfo>
          <Web>https://www.comixology.com/Old-Dead-Link/digital-comic/1</Web>
          <Notes>Amazon metadata</Notes>
        </ComicInfo>
        """,
    )

    embed_comicinfo_in_cbz(
        archive_path,
        {
            "Web": "https://comicvine.gamespot.com/batman-1/4000-123456/",
            "Notes": "[cv_vol_id:97508] [cv_issue_id:123456]",
        },
    )

    fields = _read_comicinfo(archive_path)

    assert fields["Web"] == "https://comicvine.gamespot.com/batman-1/4000-123456/"
    assert fields["Notes"] == "[cv_vol_id:97508] [cv_issue_id:123456]"


def test_materialize_cbz_with_comicinfo_writes_target_in_one_pass(tmp_path: Path) -> None:
    source = tmp_path / "source.cbz"
    target = tmp_path / "library" / "target.cbz"
    _write_cbz(
        source,
        """
        <ComicInfo>
          <Series>Old Series</Series>
          <Number>9</Number>
          <Pages>
            <Page Image="0" />
          </Pages>
        </ComicInfo>
        """,
    )

    changed = materialize_cbz_with_comicinfo(
        source,
        target,
        {
            "Series": "New Series",
            "Number": "1",
            "Notes": "[cv_vol_id:100] [cv_issue_id:200]",
        },
        transfer_method="copy",
    )

    assert changed is True
    assert source.exists()
    assert target.exists()
    with zipfile.ZipFile(target, "r") as archive:
        names = archive.namelist()
        xml_content = archive.read("ComicInfo.xml").decode("utf-8")
    root = ET.fromstring(xml_content)
    assert names.count("ComicInfo.xml") == 1
    assert "page001.jpg" in names
    assert root.findtext("Series") == "New Series"
    assert root.findtext("Number") == "1"
    assert root.find("Pages") is not None


def test_materialize_cbz_with_comicinfo_reports_transfer_bytes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.cbz"
    target = tmp_path / "library" / "target.cbz"
    progress_events: list[tuple[str, int, int, str]] = []
    monkeypatch.setattr("pullbox.utilities.comicinfo._COMICINFO_MATERIALIZE_CHUNK_SIZE", 4)
    with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("page001.jpg", b"first-page")
        archive.writestr("page002.jpg", b"second-page")
        archive.writestr("<ComicInfo.xml>", b"not the real metadata member")
        archive.writestr("ComicInfo.xml", "<ComicInfo><Series>Old</Series></ComicInfo>")

    changed = materialize_cbz_with_comicinfo(
        source,
        target,
        {"Series": "New Series", "Number": "1"},
        transfer_method="copy",
        progress_callback=lambda stage, current, total, unit: progress_events.append(
            (stage, current, total, unit)
        ),
    )

    assert changed is True
    assert source.exists()
    assert target.exists()
    transfer_events = [event for event in progress_events if event[0] == "transferring"]
    assert transfer_events[0] == ("transferring", 0, 49, "bytes")
    assert transfer_events[-1] == ("transferring", 49, 49, "bytes")
    assert any(0 < current < total for _stage, current, total, _unit in transfer_events)
    assert progress_events[-1] == ("rewriting", 1, 1, "entries")
    with zipfile.ZipFile(target, "r") as archive:
        names = archive.namelist()
        xml_content = archive.read("ComicInfo.xml").decode("utf-8")
    root = ET.fromstring(xml_content)
    assert names.count("ComicInfo.xml") == 1
    assert "page001.jpg" in names
    assert "page002.jpg" in names
    assert "<ComicInfo.xml>" in names
    assert root.findtext("Series") == "New Series"


def test_materialize_cbz_with_comicinfo_move_deletes_source_after_success(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.cbz"
    target = tmp_path / "target.cbz"
    _write_cbz(source, "<ComicInfo><Series>Old Series</Series></ComicInfo>")

    materialize_cbz_with_comicinfo(
        source,
        target,
        {"Series": "Moved Series"},
        transfer_method="move",
    )

    assert not source.exists()
    assert target.exists()
    assert _read_comicinfo(target)["Series"] == "Moved Series"
