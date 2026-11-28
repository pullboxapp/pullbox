"""The managed import writer checks the ZIP it is about to publish."""

from zipfile import ZipFile

import pytest

from pullbox.services.import_comicinfo_pair import ImportPairReviewError, render_open_import_pair
from pullbox.utilities.comicinfo import embed_comicinfo_in_cbz, materialize_cbz_with_comicinfo

CI = "<ComicInfo><PageCount>12</PageCount></ComicInfo>"
MI = "<MetronInfo><PageCount>12</PageCount></MetronInfo>"


def test_plain_comicinfo_update_does_not_create_metroninfo(tmp_path):
    source = tmp_path / "plain.cbz"
    with ZipFile(source, "w") as archive:
        archive.writestr("ComicInfo.xml", CI)
        archive.writestr("page.jpg", b"page")
    assert embed_comicinfo_in_cbz(source, {"PageCount": 1}, pair_renderer=render_open_import_pair)
    with ZipFile(source) as archive:
        assert set(archive.namelist()) == {"ComicInfo.xml", "page.jpg"}
        assert b"<PageCount>1</PageCount>" in archive.read("ComicInfo.xml")
        assert archive.read("page.jpg") == b"page"


@pytest.mark.parametrize("materialize", [False, True], ids=["enrich", "place"])
@pytest.mark.parametrize(
    "documents",
    [
        [("ComicInfo.xml", CI), ("tags/METRONINFO.XML", MI)],
        [("ComicInfo.xml", CI), ("MetronInfo.xml", "<broken/>")],
        [("ComicInfo.xml", "<broken/>"), ("MetronInfo.xml", MI)],
        [("ComicInfo.xml", CI), ("MetronInfo.xml", MI), ("other/MetronInfo.xml", MI)],
        [("nested/ComicInfo.xml", CI), ("MetronInfo.xml", MI)],
        [
            ("ComicInfo.xml", "<ComicInfo><Number>3</Number></ComicInfo>"),
            ("MetronInfo.xml", "<MetronInfo><Number>7</Number></MetronInfo>"),
        ],
    ],
    ids=[
        "page-count",
        "unreadable-metron",
        "unreadable-comicinfo",
        "duplicate",
        "nested",
        "issue-number",
    ],
)
def test_conflict_at_write_time_preserves_archive(tmp_path, documents, materialize):
    source, destination = tmp_path / "original.cbz", tmp_path / "placed.cbz"
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"untouched")
        for name, xml in documents:
            archive.writestr(name, xml)
    before = source.read_bytes()
    with pytest.raises(ImportPairReviewError, match="paired_xml_review_required") as error:
        if materialize:
            materialize_cbz_with_comicinfo(
                source,
                destination,
                {"PageCount": 1},
                transfer_method="copy",
                pair_renderer=render_open_import_pair,
            )
        else:
            embed_comicinfo_in_cbz(source, {"PageCount": 1}, pair_renderer=render_open_import_pair)
    expected = {"requires_paired_writer": True}
    if documents == [("ComicInfo.xml", CI), ("tags/METRONINFO.XML", MI)]:
        expected["page_counts"] = {"proposed_comicinfo": 1, "existing_metroninfo": 12}
    assert error.value.diagnostics() == expected
    assert source.read_bytes() == before
    assert list(tmp_path.iterdir()) == [source]
