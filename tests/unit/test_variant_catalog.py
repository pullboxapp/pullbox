"""Consolidate evidence, not editions, and never by the issue number alone."""

import pytest

from pullbox.services.variant_catalog import Listing, consolidate

UPC = "75960620427400141"


def row(n, source, name, **facts):
    return Listing(n, source, str(n), "101", "202", 1, 1, name, **facts)


def groups(*rows):
    return sorted(sorted(r.id for r in g.rows) for g in consolidate(rows))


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
