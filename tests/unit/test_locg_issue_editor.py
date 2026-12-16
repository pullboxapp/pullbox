"""Only clean, edition-specific LOCG issue data becomes editor choices."""

import pytest

from pullbox.providers.metadata.locg import Publication
from pullbox.providers.metadata.locg_reader import _parse_detail

pytest.importorskip("selectolax.parser")


def detail(extra):
    markup = f"""
    <link rel="canonical" href="https://leagueofcomicgeeks.com/comic/1511525/absolute-batman-18">
    <div class="header-intro">
        <a href="/comics/series/178012/absolute-batman">Absolute Batman</a></div>
    <h1>Absolute Batman #18</h1><div class="release-date">Mar 11th, 2026</div>
    <div class="listing-description"><p>First <b>paragraph</b>.</p>
    <p>Second paragraph.<br>New line.</p></div>
    <div class="font-italic">Comic &middot; 28 pages &middot; $4.99 &middot; Card Stock Cover</div>
    {extra}
    """
    parsed = _parse_detail(
        markup.encode(),
        178012,
        Publication(id=1511525, title="Absolute Batman #18", slug="absolute-batman-18"),
    )
    assert parsed is not None
    return parsed


def test_exact_detail_candidates():
    from pullbox.services.locg_issue_editor import locg_choices

    fields = {
        "Cover Date": "May 2026",
        "UPC": "76194138584601811",
        "Distributor SKU": "0126DC0059",
        "Final Order Cutoff": "Feb 16th, 2026",
    }
    blocks = "".join(
        f'<div class="details-addtl-block"><div class="name">{key}</div>'
        f'<div class="value">{value}</div></div>'
        for key, value in fields.items()
    )
    choices = locg_choices(detail(blocks))
    assert choices == {
        "description": "First paragraph.\n\nSecond paragraph.\nNew line.",
        "store_date": "2026-03-11",
        "page_count": "28",
        "foc_date": "2026-02-16",
        "distributor_sku": "0126DC0059",
        "upc": "76194138584601811",
        "edition_format": "Comic",
        "cover_type": "Card Stock Cover",
    }


def test_invalid_ambiguous_or_variant_identifiers_stay_out():
    from pullbox.services.locg_issue_editor import locg_choices

    blocks = """
    <div class="details-addtl-block"><div class="name">ISBN</div><div class="value">no</div></div>
    <div class="details-addtl-block"><div class="name">UPC</div>
        <div class="value">76194138584601811</div></div>
    <div class="details-addtl-block"><div class="name">UPC</div><div class="value">other</div></div>
    <div class="variants">
      <div class="details-addtl-block"><div class="name">Distributor SKU</div>
      <div class="value">OTHER</div></div>
    </div>
    """
    choices = locg_choices(detail(blocks))
    assert not {"upc", "isbn", "distributor_sku", "prices", "title", "cover_date"} & choices.keys()
