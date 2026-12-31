"""Issue indexes are not previews, featured lists or additional acquisitions."""

from unittest.mock import Mock

import pytest

from pullbox.providers.metadata.locg import IssueDetails, Publication
from pullbox.providers.metadata.locg_reader import _parse_detail

pytest.importorskip("selectolax.parser")


def detail(body):
    raw = f"""<h1>Sample #2</h1><link rel="canonical" href="/comic/10/sample-2">
    <div class="header-intro"><a href="/comics/series/12/sample">Sample</a></div>
    {body}"""
    result = _parse_detail(raw.encode(), 12, Publication(id=10, title="Sample #2", slug="sample-2"))
    assert result
    return result


def story(key, kind, name, world=745):
    return f"""<details class="story-item">
    <summary><h4 class="story-title">Part {key}</h4>
    <div class="copy-really-small">{kind} &middot; 2 pages</div></summary>
    <div class="inner-grid">
    <section id="creators-{key}"><div class="col-auto"><div class="role">Writer</div>
    <div class="name"><a href="/people/{key}/name">Writer {key}</a></div></div></section>
    <section id="characters-{key}"><div class="section-header">
    <a href="/universe/{world}/earth">Earth {world}</a></div>
    <div class="col-auto"><div class="character-type">Cameo</div>
    <div class="avatar"><a href="/character/{key}/hero">
    <img src="https://s3.amazonaws.com/comicgeeks/characters/avatars/medium-{key}.jpg?t=123">
    </a></div><div class="name"><a href="/character/{key}/hero">{name}</a></div>
    <div class="real-name">Secret</div></div></section></div></details>"""


def test_content_and_full_cast_survive_cache_without_flattening_preview():
    body = (
        '<section id="stories"><details class="story-item story-item-overview"></details>'
        + story(1, "Story", "Brainiac 419,732")
        + '<details class="story-item"><summary><h4 class="story-title">[Credits]</h4>'
        '<div class="copy-really-small">Back Matter &middot; 1 page</div></summary></details>'
        + story(2, "Story Excerpt", "Batman", 1)
        + story(3, "Backup Story", "Lois")
        + "</section>"
    )
    data = detail(body)
    assert data.characters == ("Brainiac 419,732",)
    assert data.story_titles == ("Part 1",)
    assert {c.name for c in data.credits} == {"Writer 1"}
    first, back, excerpt, backup = data.contents
    assert first.external_id == "1" and first.page_count_thousandths == 2000
    assert back.content_type == "Back Matter" and back.sequence_number == 2
    assert excerpt.content_kind == "preview" and backup.content_kind == "supplement"
    assert backup.content_type == "Backup Story"
    assert backup.credits[0].literal_text == "Writer 3"
    assert "Lois" in {a.name for a in backup.appearances}
    assert excerpt.credits[0].linked_person_id == "2"
    hero = next(a for a in first.appearances if a.kind == "characters")
    assert (hero.role, hero.alternate_name, hero.universe_external_id) == ("Cameo", "Secret", "745")
    assert hero.resource_url.endswith("/character/1/hero")
    assert hero.image_url.endswith("/medium-1.jpg")
    assert IssueDetails.model_validate(data.model_dump(mode="json", exclude_none=True)) == data


@pytest.mark.parametrize("include_story", [False, True])
def test_saved_text_story_is_still_indexed_but_not_flattened(include_story):
    panels = story(1, "Text Story", "Guest", 1)
    if include_story:
        panels += story(2, "Story", "Hero")
        panels += (
            '<section id="cover-artists"><div class="col-auto">'
            '<div class="role">Cover Artist</div>'
            '<div class="name"><a href="/people/3/name">Cover Artist</a></div></div></section>'
        )
    expected = detail(f'<section id="stories">{panels}</section>')
    old = detail(f'<section id="stories">{panels.replace("Text Story", "Story")}</section>')
    raw = old.model_dump(mode="json", exclude_none=True)
    raw["contents"][0]["content_type"] = "Text Story"
    restored = IssueDetails.model_validate(raw)
    assert restored == expected
    assert restored.contents[0].content_kind == "supplement"
    assert restored.contents[0].credits[0].literal_text == "Writer 1"
    assert restored.characters == (("Hero",) if include_story else None)
    assert IssueDetails.model_validate_json(restored.model_dump_json()) == restored


@pytest.mark.parametrize("flattened", [None, ["Part 1", "Part 2"]])
def test_current_index_beats_stale_flattened_story_choices(flattened):
    from pullbox.services.locg_issue_editor import locg_choices
    from pullbox.services.locg_refresh import detail_values

    panels = story(1, "Text Story", "Guest") + story(2, "Story", "Hero")
    data = detail(f'<section id="stories">{panels}</section>')
    raw = data.model_dump(mode="json", exclude_none=True)
    raw["story_titles"] = flattened
    cached = IssueDetails.model_validate(raw)
    assert locg_choices(cached)["story_titles"] == "Part 2"
    assert detail_values(cached)["story_titles"] == ("Part 2",)


def test_same_name_preserves_distinct_character_ids_in_fresh_and_cached_stories():
    first = story(18987, "Story", "Comet Twin").replace("Secret", "Ed Malone")
    second = story(18989, "Story", "Comet Twin").replace("Secret", "Marshall Winslow")
    data = detail(
        '<section id="stories">'
        + first
        + second
        + first
        + story(3, "Story", "Hero")
        + story(4, "Story Excerpt", "Hero", 1)
        + "</section>"
    )
    assert data.characters == ("Comet Twin (Ed Malone)", "Comet Twin (Marshall Winslow)", "Hero")
    assert data.universes and [u.name for u in data.universes] == ["Earth 745"]
    assert [
        (a.resource_external_id, a.name)
        for entry in data.contents[:3]
        for a in entry.appearances
        if a.kind == "characters"
    ] == [("18987", "Comet Twin"), ("18989", "Comet Twin"), ("18987", "Comet Twin")]
    old = data.model_dump(mode="json", exclude_none=True, exclude={"characters", "universes"})
    assert IssueDetails.model_validate(old) == data


@pytest.mark.parametrize("alternate", ["", "Secret"])
def test_ambiguous_character_labels_use_stable_ids_not_encounter_order(alternate):
    data = detail(
        (
            '<div id="stories">' + story(2, "Story", "Twin") + story(1, "Story", "TWIN") + "</div>"
        ).replace("Secret", alternate)
    )
    assert data.characters == ("Twin (LOCG #2)", "TWIN (LOCG #1)")


def test_qualified_name_does_not_displace_another_characters_ordinary_name():
    data = detail(
        '<div id="stories">'
        + story(1, "Story", "Twin")
        + story(2, "Story", "Twin").replace("Secret", "Other")
        + story(3, "Story", "Twin (Secret)")
        + "</div>"
    )
    assert data.characters == ("Twin (LOCG #1)", "Twin (Other)", "Twin (Secret)")


def test_unrelated_cached_details_do_not_acquire_new_choices():
    data = detail('<div id="stories">' + story(1, "Story", "Hero") + "</div>")
    old = data.model_dump(mode="json", exclude_none=True, exclude={"characters", "universes"})
    assert IssueDetails.model_validate(old).characters is None


@pytest.mark.parametrize("broken", [False, True])
def test_duplicate_name_recovery_never_exposes_an_inconsistent_or_partial_cast(broken):
    last = story(1, "Story", "Different name")
    if broken:
        last = last.replace("/character/1/", "/people/1/")
    data = detail(
        '<div id="stories">'
        + story(1, "Story", "Twin")
        + story(2, "Story", "Twin")
        + last
        + "</div>"
    )
    assert data.characters is None
    assert IssueDetails.model_validate_json(data.model_dump_json()).characters is None


def test_incomplete_second_story_never_offers_partial_issue_cast_or_billing():
    bad = (
        story(2, "Story", "Someone")
        .replace("/people/2/", "/character/2/")
        .replace("/character/2/hero", "/people/2/hero")
    )
    data = detail('<section id="stories">' + story(1, "Story", "First") + bad + "</section>")
    assert len(data.contents) == 2 and data.contents[0].appearances
    assert not data.characters and not data.credits


def test_only_supplemental_material_cannot_define_issue_cast_or_titles():
    data = detail('<div id="stories">' + story(2, "Promo", "Hero") + "</div>")
    assert not data.characters and not data.credits and not data.story_titles
    assert data.contents[0].appearances


@pytest.mark.parametrize("title", ["", "Untitled", "A Devil in the Henhouse", "[Cover Gallery]"])
def test_unclassified_entries_keep_their_own_evidence_on_parse_and_cache_reload(title):
    from pullbox.services.creator_registry import locg_stories
    from pullbox.services.locg_issue_editor import locg_choices

    panel = (
        story(1, "", "Spider-Woman")
        .replace("Part 1", title)
        .replace('<div class="copy-really-small"> &middot; 2 pages</div>', "")
    )
    parsed = detail(f'<section id="stories">{panel}</section>')
    old = parsed.model_dump(mode="json", exclude_none=True)
    old["contents"][0]["content_kind"] = "supplement"
    for entry in (parsed, IssueDetails.model_validate(old)):
        (only,) = entry.contents
        assert only.content_type == "Unknown" and only.content_kind == "unclassified"
        assert only.title == (title or None)
        assert only.credits[0].literal_text == "Writer 1"
        assert any(a.name == "Spider-Woman" for a in only.appearances)
        assert locg_stories(entry.contents)[0].scope == "supplement"
        assert not entry.characters and not entry.credits and not entry.story_titles
        assert "title" not in locg_choices(entry)


def test_remastered_story_is_searchable_without_including_previews_or_other_supplements():
    data = detail(
        '<section id="stories">'
        + story(11, "Story (Recolor / Remaster)", "Hero")
        + story(12, "Story Excerpt", "Visitor")
        + story(13, "Cover Gallery", "Cover only")
        + story(14, "Unknown", "Unconfirmed")
        + "</section>"
    )
    assert [e.content_kind for e in data.contents] == [
        "story",
        "preview",
        "supplement",
        "unclassified",
    ]
    assert data.characters == ("Hero",)
    assert data.story_titles == ("Part 11",)
    assert [credit.name for credit in data.credits] == ["Writer 11"]


def test_saved_remaster_details_restore_story_choices_before_reuse():
    data = detail(
        '<div id="stories">'
        + story(11, "Story (Recolor / Remaster)", "Hero")
        + story(12, "Story Excerpt", "Visitor")
        + "</div>"
    )
    old = data.model_dump(
        mode="json",
        exclude_none=True,
        exclude={"credits", "characters", "story_titles", "universes"},
    )
    old["contents"][0]["content_kind"] = "supplement"
    cached = IssueDetails.model_validate(old)
    assert cached.contents[0].content_kind == "story"
    assert cached.characters == ("Hero",)
    assert cached.story_titles == ("Part 11",)
    assert cached.universes and cached.universes[0].name == "Earth 745"
    assert IssueDetails.model_validate_json(cached.model_dump_json()) == cached


@pytest.mark.parametrize("overflow", [False, True])
def test_incomplete_or_oversized_index_cannot_fall_back_to_combined_roster(overflow):
    from pullbox.schemas.metadata_sources import MAX_INDEXED_CONTENTS

    overview = story(2, "Story Excerpt", "Batman").replace(
        'class="story-item"', 'class="story-item story-item-overview"'
    )
    extra = (
        '<details class="story-item"><summary>Extra</summary></details>' * MAX_INDEXED_CONTENTS
        if overflow
        else '<details class="story-item"></details>'
    )
    data = detail('<div id="stories">' + overview + story(1, "Story", "Lois") + extra + "</div>")
    assert not data.characters and not data.story_titles and not data.credits


@pytest.mark.parametrize(
    "field,limit",
    [
        ("contents", 256),
        ("creator_credits", 4096),
        ("alternate_covers", 1000),
        ("description", 16000),
    ],
)
def test_oversized_optional_group_is_diagnosed_without_losing_other_fields(
    monkeypatch, field, limit
):
    from pullbox.providers.metadata import locg_reader

    log = Mock()
    monkeypatch.setattr(locg_reader, "logger", log)
    items = story(1, "Story", "Hero")
    extra = ""
    if field == "contents":
        items += '<details class="story-item"><summary>Private</summary></details>' * limit
    if field == "creator_credits":
        credit = (
            '<div class="col-auto"><div class="role">Cover Artist</div>'
            '<div class="name"><a href="/people/2/name">Private</a></div></div>'
        )
        extra = '<section id="cover-artists">' + credit * (limit + 1) + "</section>"
    if field == "alternate_covers":
        extra = (
            '<div class="variant-cover-list"><details><summary>Private</summary>'
            + "".join(
                f'<a href="/comic/10/sample-2?variant={i}"><img alt="Private"></a>'
                for i in range(20, 21 + limit)
            )
            + "</details></div>"
        )
    if field == "description":
        extra = '<div class="listing-description">' + "x" * (limit + 1) + "</div>"
    data = detail(
        '<div class="font-italic">Comic &middot; 32 pages</div><div id="stories">'
        + items
        + "</div>"
        + extra
    )
    assert data.page_count == 32 and not getattr(data, field)
    if field != "contents":
        assert data.characters == ("Hero",)
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("locg_issue_field_limit",)
    details = log.warning.call_args.kwargs
    assert details["field"] == field and details["limit"] == limit
    assert details["observed"] == limit + 1 and details["locg_issue_id"] == 10
    assert details["locg_series_id"] == 12
    assert "Private" not in str(log.mock_calls)


def test_alternates_require_parent_and_matching_artwork_and_preserve_original_label():
    def cover(key, label, parent=10, art=None):
        image = f"https://s3.amazonaws.com/comicgeeks/comics/covers/medium-{art or key}.jpg?15"
        return f"""<a href="/comic/{parent}/sample-2?variant={key}">
        <img alt="{label}" data-src="{image}"></a>"""

    data = detail(
        '<div class="variants"><div class="variant-cover-list"><details>'
        "<summary>Incentive Covers</summary>"
        + cover(21, "Cover E 1:25 Variant") * 2
        + cover(22, "Wrong parent", parent=11)
        + cover(10, "Self")
        + "</details><details><summary>Reprints</summary>"
        + cover(23, "2nd Printing", art=999)
        + "</details></div></div>"
    )
    incentive, printing = data.alternate_covers
    assert (incentive.category, incentive.designation, incentive.ratio) == (
        "incentive",
        "E",
        "1:25",
    )
    assert incentive.external_id == "21" and incentive.image_url.endswith("medium-21.jpg")
    assert printing.name == "2nd Printing" and printing.printing == "2nd Printing"
    assert not printing.image_url and printing.category == "reprint"
    assert IssueDetails.model_validate_json(data.model_dump_json()) == data


def test_literal_comma_character_round_trips_as_one_name():
    from xml.etree import ElementTree as ET

    from pullbox.services.archive_metadata_preservation import (
        apply_issue_labels,
        coordinate_preserved_fields,
        embedded_labels,
    )
    from pullbox.services.issue_metadata_editor import custom_issue_value

    values = custom_issue_value("characters", "Lois Lane\nBrainiac 419,732")
    assert values == ("Lois Lane", "Brainiac 419,732")
    ci, mi = ET.Element("ComicInfo"), ET.Element("MetronInfo")
    apply_issue_labels(ci, mi, "Characters", "Characters/Character", values)
    coordinate_preserved_fields(ci, mi)
    assert ci.findtext("Characters") == 'Lois Lane, "Brainiac 419,732"'
    assert (
        embedded_labels(ci, "Characters") == embedded_labels(mi, "Characters/Character") == values
    )
    ci.find("Characters").text = "Hero, 732"
    assert embedded_labels(ci, "Characters") == ("Hero", "732")


def test_large_book_preserves_cast_and_groups_repeated_billing_before_limits():
    from xml.etree import ElementTree as ET

    from pullbox.schemas.metadata_snapshot import MetadataValues
    from pullbox.services.archive_metadata_preservation import (
        apply_issue_labels,
        coordinate_preserved_fields,
        embedded_labels,
    )
    from pullbox.services.issue_metadata_editor import custom_issue_value

    stories = "".join(
        story(i, "Story", f"Hero {i}")
        .replace(f"/people/{i}/", "/people/1/")
        .replace(f"Writer {i}</", "Writer 1</")
        for i in range(1, 151)
    )
    cover = """<section id="cover-artists"><div class="col-auto">
        <div class="name"><a href="/people/3/person">Cover Artist</a></div>
        <span class="role">Cover Penciller</span></div></section>"""
    data = detail(
        '<div id="stories">' + stories + story(151, "Preview", "Visitor", 2) + "</div>" + cover
    )
    assert data.credits and {(r.name, r.role) for r in data.credits} == {
        ("Writer 1", "writer"),
        ("Cover Artist", "cover penciller"),
    }
    assert data.characters == tuple(f"Hero {i}" for i in range(1, 151))
    assert [r.name for r in data.universes] == ["Earth 745"]
    cached = data.model_dump(
        mode="json", exclude_none=True, exclude={"credits", "characters", "universes"}
    )
    assert IssueDetails.model_validate(cached) == data
    values = custom_issue_value("characters", "\n".join(data.characters))
    assert MetadataValues(characters=values).characters == data.characters
    ci, mi = ET.Element("ComicInfo"), ET.Element("MetronInfo")
    apply_issue_labels(ci, mi, "Characters", "Characters/Character", values)
    coordinate_preserved_fields(ci, mi)
    assert (
        embedded_labels(ci, "Characters") == embedded_labels(mi, "Characters/Character") == values
    )
    with pytest.raises(ValueError):
        custom_issue_value("characters", "\n".join(f"Hero {i}" for i in range(513)))


def test_omnibus_recovers_complete_credits_from_cached_stories_and_production():
    stories = "".join(story(i, "Story", f"Hero {i}") for i in range(1, 134))
    cover = """<section id="cover-artists"><div class="col-auto">
        <div class="name"><a href="/people/301/person">Cover Artist</a></div>
        <span class="role">Cover Artist</span></div></section>"""
    data = detail('<div id="stories">' + stories + "</div>" + cover)
    assert data.credits and len(data.credits) == 134
    cached = data.model_dump(mode="json", exclude_none=True, exclude={"credits"})
    assert IssueDetails.model_validate(cached).credits == data.credits


def test_large_cached_book_does_not_expose_partial_or_ambiguous_data():
    stories = "".join(story(i, "Story", f"Hero {i}") for i in range(1, 131))
    broken = (
        story(131, "Story", "Broken")
        .replace("/people/131/", "/other/131/")
        .replace("/character/131/", "/people/131/")
    )
    data = detail('<div id="stories">' + stories + broken + "</div>")
    assert not data.characters and not data.credits
    cached = IssueDetails.model_validate_json(data.model_dump_json())
    assert not cached.characters and not cached.credits
