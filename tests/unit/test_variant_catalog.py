"""Consolidate evidence, not editions, and never by the issue number alone."""

import pytest

from pullbox.services.variant_catalog import Listing, consolidate
from pullbox.services.variant_registry import _details

UPC = "75960620427400141"


def row(n, source, name, **facts):
    return Listing(n, source, facts.pop("external_id", str(n)), "101", "202", 1, 1, name, **facts)


def groups(*rows):
    return sorted(sorted(r.id for r in g.rows) for g in consolidate(rows))


@pytest.mark.parametrize(
    "caption,expected",
    [
        ("Black & White Cover E - Ryan Ottley", "E"),
        ("Igor Vitorino - 2025 Diamond Retailer March Bronze Collectible Cover E", "E"),
        ("AlexRossArt.com Exclusive - Alex Ross Cover A", "A"),
        ("Cover by Alex Ross", None),
        ("Ryan Ottley Cover Art", None),
        ("Cover E and Cover F", None),
    ],
)
def test_cover_letter_is_not_limited_to_a_prefix(caption, expected):
    (group,) = consolidate([row(1, "gcd_local", caption)])
    assert _details(group)["designation"] == expected
    assert group.anchor.name == caption


def test_short_print_ordinal_is_not_an_original_or_a_misprint():
    local = row(1, "gcd_local", "Second Print", barcode="75960620137200612")
    api = row(2, "gcd_api_v2", "Second Print", external_id="1", barcode=local.barcode)
    locg = row(3, "locg", "Moon Knight #6 2nd Printing Alessandro Cappuccio")
    original = row(4, "locg", "Moon Knight #6 Alessandro Cappuccio")
    assert groups(local, api, locg, original) == [[1, 2, 3], [4]]
    assert groups(local, locg, row(5, "locg", "Moon Knight #6 2nd Print Another Artist")) == [
        [1],
        [3],
        [5],
    ]
    alternate = row(6, "gcd_local", "2nd Print", barcode=UPC)
    assert groups(alternate, locg) == [[3], [6]]
    for caption in ("Misprint Variant", "Print Edition", "2 Print Set"):
        (group,) = consolidate([row(7, "gcd_local", caption)])
        assert not _details(group)["is_reprint"]


@pytest.mark.parametrize(
    "caption,other,artist",
    [
        ("Black & White Cover E - Ryan Ottley", "1:50 Ryan Ottley Black & White", "Ryan Ottley"),
        ("Igor Vitorino - Cover E", "Igor Vitorino", "Igor Vitorino"),
        (
            "I Hate Fairyland Team-Up Cover E - Mark Englert",
            "Mark Englert I Hate Fairyland Team Up",
            "Mark Englert",
        ),
    ],
)
def test_reordered_designations_require_exact_cover_billing_and_unique_evidence(
    caption, other, artist
):
    local = row(1, "gcd_local", caption, barcode=UPC)
    api = row(2, "gcd_api_v2", caption, external_id="1", barcode=UPC)
    locg = row(3, "locg", f"Book #1 Cover E {other} Variant")
    metron = row(4, "metron_api", f"Cover E {other} Variant")
    for rows in ((local, api, locg, metron), (metron, locg, api, local)):
        assert groups(*rows) == [[1, 2], [3, 4]]
        (group,) = consolidate(rows, artists={1: {artist}})
        assert [r.id for r in group.rows] == [1, 2, 3, 4]
        assert _details(group)["designation"] == "E"
    for proof in ({2: {artist}}, {1: {"Someone Else"}}, {1: {artist.split()[-1]}}):
        assert len(consolidate([local, api, locg], artists=proof)) == 2
    for extra in (
        row(5, "locg", locg.name),
        row(5, "gcd_local", "Another Artist - Cover E"),
        row(5, "gcd_api_v2", "Another Artist - Cover E", external_id="1"),
        row(5, "gcd_local", "Another Artist - Cover F", barcode=UPC),
    ):
        result = consolidate([local, locg, extra], artists={1: {artist}})
        assert all(not {1, 3} <= {r.id for r in g.rows} for g in result)


@pytest.mark.parametrize(
    "label,props",
    [
        ("Cover F Mark Englert Invincible Team-Up", {}),
        ("Cover E Mark Englert Invincible Month", {}),
        ("Cover F Mark Englert Invincible Month Foil", {}),
        ("Cover F Mark Englert Invincible Month", {"barcode": "75960620427400151"}),
        ("Cover F Mark Englert Invincible Month", {"sku": "OTHER"}),
        ("Cover F Mark Englert Invincible Month", {"ratio": "1:50"}),
        ("Cover F Mark Englert Invincible Month", {"printing": "Second Print"}),
    ],
)
def test_cover_letter_never_overrules_conflicting_details(label, props):
    rows = [
        row(
            1,
            "gcd_local",
            "Invincible Month Cover F - Mark Englert",
            barcode=UPC,
            sku="SKU",
            ratio="1:25",
        ),
        row(2, "locg", "Capes #5 " + label + " Variant", **props),
    ]
    assert len(consolidate(rows, artists={1: {"Mark Englert"}})) == 2


def test_reordered_caption_cannot_hide_a_competing_sku_or_a_conflicting_gcd_letter():
    local = row(1, "gcd_local", "Ryan Ottley - Cover E")
    locg = row(2, "locg", "Book #1 Cover E Ryan Ottley Variant", sku="SHARED")
    for extra in (
        row(3, "locg", "Book #1 Cover F Joe Artist Variant", sku="SHARED"),
        row(3, "gcd_api_v2", "Ryan Ottley - Cover F", external_id="1"),
    ):
        result = consolidate([local, locg, extra], artists={1: {"Ryan Ottley"}})
        assert all(not {1, 2} <= {r.id for r in g.rows} for g in result)


def test_explicit_reprint_does_not_veto_corroborated_original():
    name = "John Tyler Christopher Negative Space"
    rows = [
        row(1, "metron_api", f"{name} Virgin Variant", barcode=UPC),
        row(2, "gcd_api_v2", f"{name} Cover", barcode=UPC),
        row(3, "locg", f"Punisher #1 {name} Virgin Variant"),
        row(4, "locg", f"Punisher #1 2nd Printing {name} Virgin Variant"),
        row(5, "gcd_local", f"Second Printing {name} Virgin", barcode=UPC),
    ]
    for order in (rows, list(reversed(rows))):
        assert groups(*order) == [[1, 2, 3], [4, 5]]
    assert groups(rows[0], rows[4]) == [[1], [5]]


def test_reprint_without_an_ordinal_cannot_stand_in_for_an_original():
    a = row(1, "gcd_local", "Alex Ross Cover", barcode=UPC)
    b = row(2, "locg", "Issue #7 Alex Ross Variant", category="reprint")
    c = row(3, "locg", "Issue #7 Alex Ross Variant")
    assert groups(a, b) == [[1], [2]]
    assert groups(a, b, c) == [[1, 3], [2]]


@pytest.mark.parametrize("label", ["Michael Dialynas", "Michael Dialynas Unlimited"])
def test_marketing_omission_requires_independent_evidence(label):
    a = row(1, "metron_api", f"Cover G {label} Virgin Variant", barcode=UPC)
    b = row(2, "gcd_local", "Michael Dialynas Unlimited Cover", barcode=UPC)
    c = row(3, "locg", "Wynd #6 Cover G Michael Dialynas Virgin Variant")
    assert groups(a, b) == [[1], [2]]
    assert groups(a, b, c) == groups(c, b, a) == [[1, 2, 3]]
    for other in ("Michael Dialynas Unlockable", "Steve Skroce Unlimited", "Michael Dialynas Foil"):
        assert all(
            2 not in g or g == [2] for g in groups(a, row(2, "gcd_local", other, barcode=UPC), c)
        )
    assert len(groups(a, b, row(4, "locg", "Wynd #6 Cover H Michael Dialynas Virgin"))) == 3
    assert len(groups(a, b, c, row(4, "locg", c.name))) == 4


def test_same_upc_does_not_overrule_unrelated_cover_descriptions():
    a = row(1, "metron_api", "Cover G 1:30 Stephanie Hans Variant", barcode=UPC)
    b = row(2, "gcd_local", "A. L. Kaplan Cover", barcode=UPC)
    c = row(3, "locg", "Wynd #5 Cover G 1:30 A. L. Kaplan Variant")
    assert groups(a, b, c) == [[1], [2, 3]]
    assert groups(a, row(4, "gcd_local", "Stéphanie Hans Cover", barcode=UPC)) == [[1, 4]]


def test_same_upc_alone_does_not_join_swapped_artist_codes_or_empty_captions():
    a = row(1, "metron_api", "Simmonds Variant", barcode=UPC)
    b = row(2, "gcd_local", "Dan Panosian Carnage Forever Variant", barcode=UPC)
    c = row(3, "locg", "Moon Knight #9 Dan Panosian Carnage Forever Variant")
    assert groups(a, b, c) == [[1], [2, 3]]
    assert groups(a, row(4, "gcd_local", "Variant", barcode=UPC)) == [[1], [4]]
    assert groups(a, row(4, "gcd_local", "Martin Simmonds Cover", barcode=UPC)) == [[1, 4]]
    assert groups(a, row(4, "gcd_local", "Martin Simmonds Cover")) == [[1], [4]]


def test_ambiguous_code_cannot_be_rescued_by_a_weaker_marketing_caption():
    a = row(1, "metron_api", "Cover G Michael Dialynas Virgin Variant", barcode=UPC)
    b = row(2, "gcd_local", "Michael Dialynas Unlimited Cover", barcode=UPC)
    c = row(3, "locg", "Wynd #6 Cover G Michael Dialynas Virgin Variant")
    d = row(4, "gcd_local", "Michael Dialynas Other Cover", barcode=UPC)
    assert groups(a, b, c, d) == [[1, 3], [2], [4]]


def test_same_provider_blind_bags_and_other_printings_remain_distinct():
    a = row(1, "metron_api", "True Believers Blind Bag Variant", barcode=UPC)
    b = row(2, "metron_api", "NetEase Games Blind Bag Variant", barcode=UPC)
    assert groups(a, b) == [[1], [2]]
    assert groups(a, row(3, "gcd_local", "Second Printing", barcode=UPC)) == [[1], [3]]


def test_unique_numbered_blank_and_corroborated_treatment_preserve_all_red_roots_sources():
    blank = "70985304599100151"
    incentive = "70985304599100181"
    covers = [
        row(1, "locg", "Red Roots #1 Cover E Blank Variant", designation="E"),
        row(2, "metron_api", "Cover E Blank Variant", barcode=blank),
        row(3, "gcd_local", "Cover E - Blank", barcode=blank),
        row(4, "gcd_api_v2", "Cover E - Blank", barcode=blank, external_id="3"),
        row(5, "locg", "Red Roots #1 Cover H 1:25 Lorenzo De Felici Black & White Virgin Variant"),
        row(
            6,
            "metron_api",
            "Cover H 1:25 Lorenzo De Felici Black & White Virgin Variant",
            barcode=incentive,
        ),
        row(7, "gcd_local", "Cover H - Lorenzo De Felici Black & White", barcode=incentive),
        row(
            8,
            "gcd_api_v2",
            "Cover H - Lorenzo De Felici Black & White",
            barcode=incentive,
            external_id="7",
        ),
    ]
    for ordered in (covers, list(reversed(covers))):
        assert groups(*ordered) == [[1, 2, 3, 4], [5, 6, 7, 8]]


def test_missing_treatment_needs_exact_upc_caption_and_independent_evidence():
    a = row(1, "gcd_api_v2", "Javier Rodriguez Cover", barcode=UPC)
    b = row(2, "metron_api", "Cover F 1:25 Javier Rodriguez Virgin Variant", barcode=UPC)
    c = row(3, "locg", "Book #4 Cover F 1:25 Javier Rodriguez Virgin Variant")
    assert groups(a, b) == [[1], [2]]
    assert groups(a, b, c) == [[1, 2, 3]]
    local = row(4, "gcd_local", "Javier Rodriguez Cover", barcode=UPC, external_id="1")
    assert groups(a, local, b) == [[1, 4], [2]]
    assert groups(a, local, b, c) == [[1, 2, 3, 4]]


@pytest.mark.parametrize(
    "name,barcode",
    [
        ("Cover I - Mike Mignola", "70985304599100191"),
        ("Cover I - Mike Mignola", "709853045991"),
        ("Cover I - Mike Mignola", None),
        ("Cover I - Lorenzo De Felici", UPC),
        ("Cover I - Mike Mignola Foil", UPC),
        ("Cover I - Mike Mignola Trade", UPC),
        ("Cover I - Mike Mignola 2nd Printing", UPC),
        ("Cover I 1:25 Mike Mignola", UPC),
        ("Cover J - Mike Mignola", UPC),
    ],
)
def test_treatment_reconciliation_rejects_conflicts_and_weak_codes(name, barcode):
    a = row(1, "metron_api", "Cover I 1:50 Mike Mignola Virgin Variant", barcode=UPC)
    b = row(2, "gcd_api_v2", name, barcode=barcode)
    assert groups(a, b) == [[1], [2]]


def test_shared_letter_and_caption_support_missing_virgin_but_not_duplicate_code():
    a = row(1, "metron_api", "Cover I 1:50 Mike Mignola Virgin Variant", barcode=UPC)
    b = row(2, "gcd_api_v2", "Cover I - Mike Mignola", barcode=UPC)
    assert groups(a, b) == [[1, 2]]
    assert groups(a, b, row(3, "gcd_local", "Cover I - Mike Mignola", barcode=UPC)) == [
        [1],
        [2],
        [3],
    ]
    assert groups(
        a,
        row(2, "gcd_api_v2", "Cover I - Mike Mignola", barcode=UPC, sku="B"),
        row(3, "locg", "Book #1 Cover I 1:50 Mike Mignola Virgin Variant", sku="A"),
    ) == [[1, 3], [2]]


def test_blank_needs_a_unique_letter_and_corroboration():
    a = row(1, "locg", "Book #1 Cover E Blank Variant")
    b = row(2, "gcd_local", "Cover E - Blank", barcode=UPC)
    assert groups(a, b) == [[1, 2]]
    assert groups(a, b, row(3, "locg", "Book #1 Cover E Blank Variant")) == [[1], [2], [3]]
    assert groups(a, row(2, "gcd_local", "Cover E")) == [[1], [2]]
    assert groups(a, row(2, "gcd_local", "Cover E - Blank")) == [[1], [2]]
    assert groups(a, row(2, "gcd_local", "Cover E - Blank Foil", barcode=UPC)) == [[1], [2]]
    assert groups(a, row(2, "gcd_local", "Cover F - Blank", barcode=UPC)) == [[1], [2]]


def test_omega_retailer_frame_and_surname_without_upc_are_not_verified():
    a = row(1, "gcd_local", "Logan Lubera", barcode="75960620427400151")
    b = row(2, "locg", "Omega #1 Logan Lubera Variant")
    c = row(3, "metron_api", "Lubera Variant", sku="MAR220908")
    d = row(4, "gcd_local", "Ultimate Comics - Bill Sienkiewicz", barcode="75960620427400171")
    e = row(5, "locg", "Omega #1 Ultimate Comics Bill Sienkiewicz Frame Variant")
    assert groups(a, b, c, d, e) == [[1, 2], [3], [4], [5]]


def test_three_providers_can_corroborate_an_omission_without_a_letter_or_ratio():
    a = row(1, "metron_api", "Alex Ross Timeless Virgin Variant", barcode=UPC)
    b = row(2, "gcd_api_v2", "Alex Ross Timeless Cover", barcode=UPC)
    c = row(3, "locg", "Book #7 Alex Ross Timeless Virgin Variant")
    assert groups(a, b) == [[1], [2]]
    assert groups(a, b, c) == [[1, 2, 3]]
    assert groups(a, b, row(4, "locg", "Book #7 Alex Ross Timeless Variant")) == [[1], [2, 4]]
    assert groups(a, b, c, row(5, "locg", "Book #7 Alex Ross Timeless Virgin Variant")) == [
        [1],
        [2],
        [3],
        [5],
    ]


def test_blank_sketch_requires_both_blank_designation_and_full_upc():
    a = row(1, "metron_api", "Cover H Blank Variant", barcode=UPC)
    b = row(2, "gcd_local", "Cover H - Blank Sketch", barcode=UPC)
    c = row(3, "locg", "Book #1 Cover H Blank Variant")
    assert groups(a, b, c) == [[1, 2, 3]]
    assert groups(a, row(4, "gcd_local", "Cover H - Sketch", barcode=UPC)) == [[1], [4]]
    assert groups(a, row(4, "gcd_local", "Cover H - Blank Sketch")) == [[1], [4]]
    assert groups(a, row(4, "gcd_local", "Blank Sketch", barcode=UPC)) == [[1], [4]]
    assert groups(a, row(4, "gcd_local", "Cover H - Artist Blank Sketch", barcode=UPC)) == [
        [1],
        [4],
    ]


def test_omega_matches_supplement_then_unique_full_artist_and_keeps_provenance():
    a = row(1, "gcd_api_v2", "Peach Momoko Cover", barcode=UPC)
    b = row(2, "metron_api", "Momoko Variant", barcode="759606204274 00141")
    c = row(3, "locg", "Devil's Reign: Omega #1 Peach Momoko Variant")
    assert groups(a, b, c) == [[1, 2, 3]]
    assert groups(c, b, a) == [[1, 2, 3]]
    assert groups(a, row(4, "metron_api", "Momoko Variant")) == [[1], [4]]
    assert groups(a, b, c, row(4, "locg", "Omega #1 Peach Momoko Variant")) == [[1, 2], [3], [4]]


def test_superman_excludes_virgin_and_other_printings_from_the_regular_cover():
    a = row(1, "gcd_api_v2", "Mahmud Asrar Cardstock Variant Cover")
    b = row(2, "gcd_api_v2", "Mahmud Asrar Virgin Cardstock Variant Cover")
    c = row(3, "locg", "Absolute Superman #2 Cover B Mahmud Asrar Variant")
    d = row(
        4, "locg", "Absolute Superman #2 Cover E 1:50 Mahmud Asrar Virgin Variant", ratio="1:50"
    )
    assert groups(a, b, c, d) == [[1, 3], [2, 4]]
    second = row(
        5,
        "gcd_api_v2",
        "Second Printing Rafa Sandoval Recolored Variant Cover",
        barcode="76194138585300212",
    )
    locg = row(6, "locg", "Absolute Superman #2 2nd Printing", printing="2nd Printing")
    assert groups(second, locg) == [[5, 6]]
    assert groups(second, locg, row(7, "metron_api", "3rd Printing")) == [[5, 6], [7]]
    assert groups(second, locg, row(7, "gcd_api_v2", "Second Printing B")) == [[5], [6], [7]]


@pytest.mark.parametrize(
    "left,right",
    [
        ({"barcode": UPC}, {"barcode": "75960620427400151"}),
        ({"ratio": "1:25"}, {"ratio": "1:50"}),
        ({"sku": "SKU-A"}, {"sku": "SKU-B"}),
        ({"designation": "B"}, {"designation": "C"}),
        ({"printing": "2nd Printing"}, {"printing": "3rd Printing"}),
    ],
)
def test_conflicting_evidence_beats_caption(left, right):
    assert groups(
        row(1, "gcd_api_v2", "Full Artist", **left), row(2, "locg", "Full Artist", **right)
    ) == [[1], [2]]


def test_generic_or_ambiguous_matches_stay_separate():
    assert groups(
        row(1, "gcd_local", "Artist Person Virgin", barcode=UPC),
        row(2, "locg", "Artist Person", barcode=UPC),
    ) == [[1], [2]]
    assert groups(
        row(1, "gcd_local", "Artist Person", barcode=UPC),
        row(2, "metron_api", "Artist Someone", barcode=UPC),
        row(3, "locg", "Artist Someone"),
        row(4, "locg", "Artist Person"),
    ) == [[1, 2], [3], [4]]
    assert groups(row(1, "locg", "Comic #2 Cover A"), row(2, "metron_api", "Cover A")) == [[1], [2]]
    assert groups(
        row(1, "locg", "Comic #2 Cover A", barcode=UPC),
        row(2, "gcd_local", "Cover A", barcode=UPC),
        row(3, "gcd_local", "Cover B", barcode=UPC),
    ) == [[1], [2], [3]]
