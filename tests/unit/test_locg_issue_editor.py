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


@pytest.mark.parametrize(
    "entries,expected",
    [
        (["Text Story"], None),
        (["Text Story", "Prose"], None),
        (["Story", "Text Story", "Story"], None),
        (["Story", "Backup Story"], "Part 1"),
        (["Text Story", "Backup Story"], None),
        (["Text Story", "Comic Story", "Prose Story"], None),
        (["Text Story", "Story (Recolor / Remaster)"], "Part 2"),
        (["Story", "Story (Recolor / Remaster)"], None),
    ],
)
def test_only_one_clear_comic_title_can_disambiguate_a_mixed_index(entries, expected):
    from pullbox.services.locg_issue_editor import locg_choices
    from tests.unit.test_locg_contents import story

    panels = "".join(story(i, kind, "Hero") for i, kind in enumerate(entries, 1))
    parsed = detail(f'<section id="stories">{panels}</section>')
    assert locg_choices(parsed).get("title") == expected


@pytest.mark.parametrize(
    "title,origin,expected",
    [
        ("Untitled", False, None),
        ("[Untitled]", False, None),
        ("TPB", False, None),
        ("Volume 1", False, None),
        ("Book One: A New Day", False, "Book One: A New Day"),
        ("Capes #1", True, None),
        ("Capes #2", True, None),
        ("Capes #3", True, None),
        ("Episode Nineteen: File #0", False, "Episode Nineteen: File #0"),
        ("Untitled, Part Two", False, "Untitled, Part Two"),
        ("The Long Way Home", True, "The Long Way Home"),
    ],
)
def test_remaster_retains_original_title_but_not_placeholder_as_issue_title(
    title, origin, expected
):
    from pullbox.services.locg_issue_editor import locg_choices
    from tests.unit.test_locg_contents import story

    panel = story(1, "Story (Recolor / Remaster)", "Hero").replace("Part 1", title)
    if origin:
        panel = panel.replace(
            "</summary>", '<a href="/comic/2501052/source">Original</a></summary>'
        )
    parsed = detail(f'<section id="stories">{panel}</section>')
    assert parsed.contents[0].title == title
    assert parsed.contents[0].content_kind == "story"
    assert parsed.characters == ("Hero",)
    assert locg_choices(parsed).get("title") == expected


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
        "cover_type": "Cardstock",
    }


def test_issue_designation_uses_the_publication_label_not_a_story_title():
    from pullbox.services.locg_issue_editor import locg_choices

    parsed = detail("").model_copy(update={"edition_format": "Annual"})
    assert locg_choices(parsed)["issue_designation"] == "annual"
    assert "issue_designation" not in locg_choices(detail(""))


def test_case_bound_is_construction_not_a_second_cover_type_choice():
    from pullbox.services.locg_issue_editor import locg_choices

    parsed = detail("").model_copy(
        update={"edition_format": "Hardcover", "cover_type": "Case Bound"}
    )
    choices = locg_choices(parsed)
    assert choices["publication_binding"] == "hardcover"
    assert choices["construction"] == "case_bound"
    assert "cover_type" not in choices


async def test_cached_release_date_is_not_a_new_issue_detail_observation():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pullbox.services.locg_refresh import refresh_values
    from tests.unit.test_metadata_assembly import NOW

    editor = SimpleNamespace(
        verified_release=AsyncMock(return_value=(NOW, {"store_date": "2027-01-06"}))
    )
    parsed = detail("").model_copy(update={"price": None, "release_date": None})
    result = await refresh_values(editor, None, NOW, parsed)
    assert "store_date" not in result.values
    direct = parsed.model_copy(update={"release_date": "2027-02-03"})
    result = await refresh_values(editor, None, NOW, direct)
    assert str(result.values["store_date"]) == "2027-02-03"


async def test_unknown_cover_is_still_evidence_against_overwriting_a_different_printing():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pullbox.schemas.metadata_snapshot import MetadataValues
    from pullbox.services.locg_refresh import refresh_values
    from tests.unit.test_metadata_assembly import NOW

    parsed = detail("").model_copy(
        update={
            "upc": "75960621641300111",
            "cover_type": "Silk finish with spot varnish",
            "price": None,
        }
    )
    editor = SimpleNamespace(verified_release=AsyncMock(return_value=None))
    result = await refresh_values(editor, None, NOW, parsed)
    offer = result.edition
    assert "cover_type" not in offer.fields
    assert offer.codes and not offer.confirmed_for(MetadataValues(cover_type="Foil"), offer.codes)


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


def card(person, name, role):
    return f"""<div class="col-auto"><div class="role">{role}</div>
        <div class="name"><a href="/people/{person}/creator">{name}</a></div></div>"""


def contributors(story, cover=""):
    return f"""<div class="contributors">
        <div class="inner-grid"><section id="creators-1">{story}</section></div>
        <div class="inner-grid"><section id="top-level-credits">
          <div id="cover-artists">{cover}</div></section></div></div>"""


def test_verified_issue_credits_keep_distinct_roles_and_exclude_variant_billing():
    from pullbox.services.locg_issue_editor import locg_choices

    writer = card(11, "Jo", "Writer")
    artist = card(12, "Kai", "Artist")
    other = contributors(card(13, "Variant only", "Artist"), card(14, "Other", "Cover Artist"))
    markup = (
        contributors(writer + artist + card(11, "Jo", "Editor"), card(12, "Kai", "Cover Artist"))
        + f'<div class="variants">{other}</div>'
        + f'<section id="creators-3">{card(25, "Related", "Inker")}</section>'
    )
    parsed = detail(markup)
    assert locg_choices(parsed)["credits"] == "Jo | editor, writer\nKai | artist, cover"
    assert "people" not in parsed.model_dump_json()


def test_multiple_story_lists_are_not_one_issue_credit_list():
    first = contributors(card(1, "First", "Writer"))
    second = f"""<div id="stories"><details class="story-item"><div class="inner-grid">
       <section id="creators-2">{card(2, "Second", "Writer")}</section>
       </div></details></div>"""
    assert detail(second).credits[0].name == "Second"
    assert detail(first + second).credits is None
    assert detail(contributors("", card(3, "Cover", "Cover Artist"))).credits is None


def overview_card(kind, identifier, name, role):
    href = f"/{kind}/{identifier}/example"
    return f"""<div class="col-auto mb-3"><div class="row no-gutters flex-column">
      <div class="col-auto avatar"><a href="{href}"><img alt=""></a></div>
      <div class="d-flex"><div class="role">{role}</div>
        <div class="name"><a href="{href}">{name}</a></div></div>
    </div></div>"""


def overview():
    return f"""<details class="story-item story-item-overview is-expandable">
      <div class="inner-grid">
        <section id="creators-"><div class="row">
          {overview_card("people", 11, "Jason Aaron", "Writer")}
          {overview_card("people", 12, "Rafa Sandoval", "Artist")}
        </div></section>
        <section id="top-level-credits"><div id="cover-artists">
          {overview_card("people", 12, "Rafa Sandoval", "Cover Artist")}
          {overview_card("people", 13, "Jo", "Cover Colorist")}
        </div></section>
        <section id="characters-"><div class="col-auto">Characters</div>
          {overview_card("character", 21, "Superman", "Main")}
        </section>
      </div></details>"""


def test_issue_overview_with_story_rosters_and_nested_avatars():
    from pullbox.services.locg_issue_editor import locg_choices

    stories = "".join(
        f"""<details class="story-item"><div class="inner-grid">
          <section id="creators-{key}">{card(key, "Story only", "Editor")}</section>
          <section id="characters-{key}">{overview_card("character", 22, "Other", "Main")}</section>
        </div></details>"""
        for key in (1649423, 1939368)
    )
    markup = f'<section id="stories">{stories}{overview()}</section>'
    values = locg_choices(detail(markup))
    assert values["credits"] == (
        "Jason Aaron | writer\nJo | cover colorist\nRafa Sandoval | artist, cover"
    )
    assert values["characters"] == "Superman"
    assert "universes" not in values
    assert detail(markup.replace("Cover Colorist", "Writer")).credits is None
    assert detail(markup.replace("Jason Aaron", "")).credits is None
    duplicate = detail(f'<section id="stories">{overview()}{overview()}</section>')
    assert not duplicate.credits and not duplicate.characters


@pytest.mark.parametrize(
    "extra",
    [
        card(12, "Jo", "Artist"),  # Same billing, different person.
        card(11, "Someone else", "Letterer"),
        card(12, "Not billed", ""),
        card(12, "Unconfirmed", "?"),
        card(12, "-", "Inker"),
        card(12, "Unknown", "Writer").replace("/people/", "/character/"),
        card(12, "Unknown", "Writer").replace("/people/", "https://example.org/people/"),
        card(12, "B" * 256, "Writer"),
        card(12, "Second", "Colorist") * 512,
    ],
)
def test_incomplete_credits_do_not_drop_other_fields_or_offer_a_partial_list(extra):
    from pullbox.services.locg_issue_editor import locg_choices

    parsed = detail(contributors(card(11, "Jo", "Writer") + extra))
    assert parsed.credits is None
    assert "credits" not in locg_choices(parsed)
    assert parsed.page_count == 28


@pytest.mark.parametrize("count", [129, 512])
def test_complete_large_creator_grid_is_selectable(count):
    parsed = detail(
        contributors("".join(card(n, f"Name {n}", "Writer") for n in range(1, count + 1)))
    )
    assert parsed.credits and len(parsed.credits) == count
