"""The managed import writer checks the ZIP it is about to publish."""

from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.services.import_comicinfo_pair import ImportPairReviewError, render_open_import_pair
from pullbox.utilities.comicinfo import embed_comicinfo_in_cbz, materialize_cbz_with_comicinfo

CI = "<ComicInfo><PageCount>12</PageCount></ComicInfo>"
MI = "<MetronInfo><Series><Name>Test</Name></Series><PageCount>12</PageCount></MetronInfo>"


@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("already_duplicated", [False, True])
def test_import_merges_only_matching_legacy_aliases(tmp_path, paired, already_duplicated):
    source = tmp_path / "source.cbz"
    canonical = "<Number>1</Number><Writer>Ryan North</Writer>" if already_duplicated else ""
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"page")
        archive.writestr(
            "ComicInfo.xml",
            f"<ComicInfo>{canonical}<Issue>1</Issue><writer>Ryan North</writer>"
            "<Tags>Keep me</Tags></ComicInfo>",
        )
        if paired:
            archive.writestr("MetronInfo.xml", MI)
    values = {"Number": "1", "Writer": "Ryan North"}
    assert embed_comicinfo_in_cbz(source, values, pair_renderer=render_open_import_pair)
    with ZipFile(source) as archive:
        root = fromstring(archive.read("ComicInfo.xml"))
        assert [n.text for n in root.findall("Number")] == ["1"]
        assert [n.text for n in root.findall("Writer")] == ["Ryan North"]
        assert root.findall("Issue") == root.findall("writer") == []
        assert root.findtext("Tags") == "Keep me"
        assert archive.read("page.jpg") == b"page"
        if paired:
            assert fromstring(archive.read("MetronInfo.xml")).findtext("PageCount") == "1"
    assert not embed_comicinfo_in_cbz(source, values, pair_renderer=render_open_import_pair)


@pytest.mark.parametrize(
    "body",
    [
        "<Issue>2</Issue>",
        "<writer>Local Writer</writer>",
        "<Writer>Two</Writer><writer>Ryan North</writer>",
        "<Writer>Two</Writer><writer>Two</writer>",
        "<Issue>1</Issue><Issue>1</Issue>",
        "<Number>1</Number><Number>2</Number>",
        "<Issue>1</Issue><Writer>One</Writer><Writer>Two</Writer>",
        "<Writer>Ryan North</Writer><Writer>Ryan North</Writer>",
        '<writer credit="original">Ryan North</writer>',
        "<Number>1</Number><Issue>1<!--keep--></Issue>",
    ],
)
def test_import_keeps_competing_or_annotated_aliases_for_review(tmp_path, body):
    source = tmp_path / "source.cbz"
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"page")
        archive.writestr("ComicInfo.xml", f"<ComicInfo>{body}</ComicInfo>")
    before = source.read_bytes()
    with pytest.raises(ImportPairReviewError):
        embed_comicinfo_in_cbz(
            source, {"Number": "1", "Writer": "Ryan North"}, pair_renderer=render_open_import_pair
        )
    assert source.read_bytes() == before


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
        [("ComicInfo.xml", CI), ("tags/METRONINFO.XML", MI.replace("12", "bad"))],
        [("ComicInfo.xml", CI), ("MetronInfo.xml", "<broken/>")],
        [("ComicInfo.xml", "<broken/>"), ("MetronInfo.xml", MI)],
        [("ComicInfo.xml", CI), ("a/MetronInfo.xml", MI), ("other/MetronInfo.xml", MI)],
        [("nested/ComicInfo.xml", CI), ("other/ComicInfo.xml", CI)],
        [("COMICINFO.XML", CI), ("ComicInfo.xml", CI)],
        [("nested/ComicInfo.xml", CI), ("ComicInfo.xml", "<broken")],
        [("nested/MetronInfo.xml", MI), ("MetronInfo.xml", "<broken")],
        [
            ("ComicInfo.xml", "<ComicInfo><Number>3</Number></ComicInfo>"),
            ("MetronInfo.xml", "<MetronInfo><Number>7</Number></MetronInfo>"),
        ],
    ],
    ids=[
        "invalid-page-count",
        "unreadable-metron",
        "unreadable-comicinfo",
        "duplicate",
        "nested",
        "duplicate-comicinfo",
        "malformed-root-comicinfo",
        "malformed-root-metroninfo",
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
    assert error.value.diagnostics() == expected
    assert source.read_bytes() == before
    assert list(tmp_path.iterdir()) == [source]


@pytest.mark.parametrize("materialize", [False, True], ids=["enrich", "place"])
@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("root", [False, True])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_import_uses_root_or_one_fallback_without_removing_originals(
    tmp_path, materialize, paired, root, encoding
):
    source, destination = tmp_path / "original.cbz", tmp_path / "placed.cbz"
    nested = {"pages/ComicInfo.xml": "<ComicInfo><Notes>Scan</Notes></ComicInfo>".encode(encoding)}
    if paired:
        nested["pages/MetronInfo.xml"] = b"<broken"
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"untouched")
        for name, xml in nested.items():
            archive.writestr(name, xml)
        if root:
            archive.writestr(
                "COMICINFO.xml", "<ComicInfo><Notes>Primary</Notes></ComicInfo>".encode(encoding)
            )
        if paired:
            archive.writestr("MetronInfo.xml", MI)
    before = source.read_bytes()
    if materialize:
        materialize_cbz_with_comicinfo(
            source,
            destination,
            {"PageCount": 12},
            transfer_method="copy",
            pair_renderer=render_open_import_pair,
        )
        assert source.read_bytes() == before
    else:
        destination = source
        assert embed_comicinfo_in_cbz(
            source, {"PageCount": 12}, pair_renderer=render_open_import_pair
        )
    with ZipFile(destination) as archive:
        ci = fromstring(archive.read("ComicInfo.xml"))
        assert ci.findtext("Notes") == ("Primary" if root else "Scan")
        assert ci.findtext("PageCount") == "1"
        assert {name: archive.read(name) for name in nested} == nested
        assert archive.read("page.jpg") == b"untouched"
        if paired:
            assert fromstring(archive.read("MetronInfo.xml")).findtext("PageCount") == "1"


@pytest.mark.parametrize("materialize", [False, True])
@pytest.mark.parametrize("root", [False, True])
def test_only_stale_metron_count_requires_a_write(tmp_path, materialize, root):
    source = tmp_path / "source.cbz"
    mi = MI.replace("</MetronInfo>", "<!--keep--><Notes>Extra</Notes></MetronInfo>").encode()
    with ZipFile(source, "w") as archive:
        archive.writestr("pages/1.jpg", b"page")
        archive.writestr("ComicInfo.xml", CI.replace("12", "1"))
        archive.writestr("MetronInfo.xml" if root else "tags/METRONINFO.XML", mi)
    data = {"PageCount": 64}
    if materialize:
        dest = tmp_path / "dest.cbz"
        materialize_cbz_with_comicinfo(
            source, dest, data, transfer_method="copy", pair_renderer=render_open_import_pair
        )
    else:
        dest = source
        assert embed_comicinfo_in_cbz(source, data, pair_renderer=render_open_import_pair)
    with ZipFile(dest) as archive:
        for name in ("ComicInfo.xml", "MetronInfo.xml"):
            assert fromstring(archive.read(name)).findtext("PageCount") == "1"
        assert b"<!--keep-->" in archive.read("MetronInfo.xml")
        assert fromstring(archive.read("MetronInfo.xml")).findtext("Notes") == "Extra"
        if not root:
            assert archive.read("tags/METRONINFO.XML") == mi
    assert not embed_comicinfo_in_cbz(dest, data, pair_renderer=render_open_import_pair)
