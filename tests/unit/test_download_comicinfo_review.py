from zipfile import ZipFile

import pytest

from pullbox.services.download_comicinfo_review import DownloadComicInfoReview
from pullbox.utilities.comicinfo import materialize_cbz_with_comicinfo


@pytest.mark.parametrize("change", ["destination", "source", "contents"])
@pytest.mark.parametrize("pages", [1, 12], ids=["compatible", "preserved"])
def test_pack_member_refuses_changed_paths(tmp_path, change, pages):
    source, target = tmp_path / "member.cbz", tmp_path / "library.cbz"
    with ZipFile(source, "w") as book:
        book.writestr("ComicInfo.xml", f"<ComicInfo><PageCount>{pages}</PageCount></ComicInfo>")
        book.writestr(
            "MetronInfo.xml",
            f"<MetronInfo><Series><Name>Example</Name></Series><Number>1</Number><PageCount>{pages}</PageCount></MetronInfo>",
        )
        book.writestr("page.jpg", b"original page")
    original = source.read_bytes()
    replacement = b"not owned by this operation"
    injected = False

    def concurrent_change(stage, done, total, unit):
        nonlocal injected
        if stage == "transferring" and done == total and not injected:
            injected = True
            if change == "destination":
                target.write_bytes(replacement)
            elif change == "source":
                source.rename(tmp_path / "original.cbz")
                source.write_bytes(replacement)
            else:
                source.write_bytes(replacement)

    with pytest.raises(OSError):
        materialize_cbz_with_comicinfo(
            source,
            target,
            {"PageCount": 1, "Series": "Example", "Number": "1"},
            transfer_method="copy",
            pair_renderer=DownloadComicInfoReview().render,
            progress_callback=concurrent_change,
            exclusive_copy=True,
        )
    assert injected
    if change == "destination":
        assert source.read_bytes() == original and target.read_bytes() == replacement
    else:
        assert not target.exists() and source.read_bytes() == replacement
    assert not list(tmp_path.glob("tmp*.cbz"))
