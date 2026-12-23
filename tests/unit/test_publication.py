"""Collector-facing facts must not turn a catalog convention into an owned printing."""

import pytest

from pullbox.core.import_file_edition import saved_publication
from pullbox.core.import_publication import publication_hint
from pullbox.core.publication import comicvine_label, normalize, publication_choices
from pullbox.models.issue import IssueType
from pullbox.services.import_placement_edition import disagreement, resolve_publication


@pytest.mark.parametrize(
    ("title", "label", "expected"),
    [
        ("Hero #3", "Comic", "regular"),
        ("Hero 2025 Annual #1", "Comic", "annual"),
        ("Absolute Batman: Ark M Special #1", "Comic", "special"),
        (None, "Annual Issue", "annual"),
        (None, "Special Issue", "special"),
        (None, "Regular Issue", "regular"),
        ("Hero Special Edition #1", "Hardcover", None),
        ("Hero #1", "One-Shot", None),
        ("Hero #1", None, None),
        ("Hero #1: A Special Day", None, None),
    ],
)
def test_designation_is_a_whole_issue_label_not_a_series_edit(title, label, expected):
    choices = publication_choices(issue=True, title=title, label=label)
    assert choices.get("issue_designation") == expected
    assert "issue_designation" not in publication_choices(title=title, label=label)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Regular Issue", "regular"),
        ("Annual Issue", "annual"),
        ("Special Issue", "special"),
        ("The Last Annual", None),
        ("A Special Issue", None),
    ],
)
def test_comicvine_designation_requires_a_complete_label(name, expected):
    values = publication_choices(issue=True, title=comicvine_label(name))
    assert values.get("issue_designation") == expected


@pytest.mark.parametrize(
    ("dimensions", "expected"),
    [
        ("standard Modern Age US", "single_issue"),
        ("Standard Silver Age U. S.", "single_issue"),
        ("magazine size", "magazine"),
        ("standard Golden Age US (#1-23); magazine size (#24 onward)", None),
        (None, None),
    ],
)
def test_gcd_magazine_needs_corroboration(dimensions, expected):
    facts = normalize(
        publication="magazine",
        publishing="was ongoing",
        dimensions=dimensions,
        binding="saddle-stitched",
    )
    assert facts.publication_type == expected
    assert facts.publishing_format == "ongoing_series"
    assert facts.construction == "saddle_stitched"


def test_type_format_and_distribution_are_independent():
    facts = normalize(
        publication="book",
        publishing="one-shot; collected edition; giveaway",
        label="Promotional",
        binding="squarebound; trade paperback",
    )
    assert facts.publication_type == "collected_edition"
    assert facts.publishing_format == "one_shot"
    assert set(facts.distribution) == {"giveaway", "promotional"}
    assert facts.binding == "trade_paperback"
    assert facts.construction == "squarebound"
    assert normalize(publication="digital only").distribution == ("digital_only",)
    assert normalize(label="Print").distribution == ("print",)
    assert normalize(publication="book", binding="hardcover").publication_type is None
    assert normalize(publication="album").publication_type == "album"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("SC", "softcover"),
        ("Hardback", "hardcover"),
        ("harde kaft", "hardcover"),
        ("capa dura", "hardcover"),
        ("softcover; trade paperback", "trade_paperback"),
        ("TPB", "trade_paperback"),
        ("Mass Market Paperback", "mass_market_paperback"),
        ("HC/SC", None),
        ("HC/TPB", None),
        ("TPB / mass market paperback", None),
        ("TPB / SC", None),
    ],
)
def test_binding_specificity(label, expected):
    assert normalize(binding=label).binding == expected


def test_comicvine_requires_exact_labels_not_a_story_or_combined_listing():
    assert normalize(title=comicvine_label("SC")).binding == "softcover"
    assert (
        normalize(title=comicvine_label("Collected Edition")).publication_type
        == "collected_edition"
    )
    assert comicvine_label("HC/SC") is None
    assert comicvine_label("My Collected Edition") is None
    assert normalize(title="Absolute Superman").edition_types == ()
    assert normalize(label="Standard").edition_types == ()


@pytest.mark.parametrize(
    ("label", "kind", "form"),
    [
        ("single issue", "single_issue", None),
        ("magazine", "magazine", None),
        ("anthology", "anthology", None),
        ("mini-comic", "mini_comic", None),
        ("ashcan", "ashcan", None),
        ("one-shot; graphic novel", "graphic_novel", "one_shot"),
        ("collected editions", "collected_edition", None),
        ("encadernado", "collected_edition", None),
        ("4-issue mini-series", None, "limited_series"),
        ("was doorlopend", None, "ongoing_series"),
        ("eenmalig", None, "one_shot"),
        ("was intended to be ongoing", None, None),
    ],
)
def test_format_aliases(label, kind, form):
    facts = normalize(publishing=label)
    assert (facts.publication_type, facts.publishing_format) == (kind, form)


def test_editions_designations_and_construction():
    facts = normalize(
        title="Death Metal Omnibus Deluxe Edition HC",
        publishing="One-Shot",
        construction="sewn",
    )
    assert facts.publication_type == "collected_edition"
    assert facts.publishing_format == "one_shot"
    assert facts.edition_types == ("deluxe", "omnibus")
    assert facts.construction == "sewn"
    assert normalize(title="Absolute Batman 2025 Annual").issue_designation == "annual"
    for name in ("Anniversary", "Standard", "Treasury", "Facsimile"):
        assert normalize(label=f"{name} Edition").edition_types == (name.lower(),)
    for label, expected in [
        ("gelijmd", "glued"),
        ("geheftet", "saddle_stitched"),
        ("folded", "folded"),
    ]:
        assert normalize(binding=label).construction == expected


def test_review_keeps_alternative_printings_and_rejects_mass_market_mismatch():
    mixed = publication_hint("HC/SC", label=True).facts
    assert mixed.binding is None
    assert set(mixed.model_dump()["binding_options"]) == {"softcover", "hardcover"}
    mass_market = [{"binding": "mass_market_paperback"}]
    for other in ["trade_paperback", "hardcover"]:
        assert disagreement(mass_market, [{"binding": other}]) == "edition_binding_conflict"


def test_old_and_new_file_evidence_keep_graphic_novels_without_renaming():
    raw = {
        "issue_id": 25,
        "issue_type": "gn",
        "reviewed": True,
        "publication_type": "book",
        "publishing_format": "graphic_novel",
    }
    saved = saved_publication({"publication": raw}, 25)
    assert saved.publication_type == "graphic_novel"
    assert saved.publishing_format is None
    assert raw["publication_type"] == "book"
    assert saved_publication({"publication": raw}, 26) is None
    placed = resolve_publication(
        25,
        IssueType.ISSUE,
        [{"publication_type": "graphic_novel", "distribution": ["print"]}],
        [{"publishing_format": "one_shot", "distribution": ["giveaway"]}],
        reviewed=False,
    )
    assert placed.issue_type == saved.issue_type
    assert placed.publishing_format == "one_shot"
    assert placed.distribution == ("print", "giveaway")
