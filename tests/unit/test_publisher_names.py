"""Publisher aliases are identity evidence, not generic suffix or prefix rules."""

import pytest

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.core.publisher_names import BUILTINS, STANDARD_ALIASES, PublisherNames, key
from pullbox.core.publisher_relationships import CatalogPublisher, review_reason, reviewed_pair
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.services.metadata_assembly import assemble_metadata
from tests.unit.test_metadata_assembly import CV, METRON, NOW, assemble, identity, origin
from tests.unit.test_metadata_discovery import row, runtime


def test_top_shelf_is_not_globally_an_imprint_of_idw():
    names = PublisherNames()
    assert not names.same("Top Shelf", "IDW Publishing")
    cv = CatalogPublisher("Tim Ginger", 2015, 767, "Top Shelf")
    gcd = CatalogPublisher(
        "Tim Ginger", 2015, 1977, "IDW Publishing", (5470, "Top Shelf Productions")
    )
    pair = reviewed_pair(cv, gcd, names)
    assert pair and not review_reason(pair, cv, gcd, cv.title, cv.year)
    independent = CatalogPublisher("The Underwater Welder", 2012, 767, "Top Shelf")
    assert reviewed_pair(independent, independent, names) is None
    unrelated = CatalogPublisher(cv.title, cv.year, 777, cv.name)
    assert reviewed_pair(unrelated, gcd, names) is None


def test_storm_king_publisher_brand_is_not_a_verified_imprint():
    cv = CatalogPublisher("Redhead", 2020, 5420, "Storm King Comics")
    gcd = CatalogPublisher(cv.title, cv.year, 9116, "Storm King Productions")
    pair = reviewed_pair(cv, gcd, PublisherNames())
    assert pair and pair.imprint is None
    assert not PublisherNames().same(cv.name, gcd.name)
    assert "brand group" in review_reason(pair, cv, gcd, cv.title, cv.year)
    group_only = CatalogPublisher(cv.title, cv.year, 9116, gcd.name, (6328, gcd.name))
    assert "cover brand" in review_reason(pair, cv, group_only, cv.title, cv.year)


def test_agreement_with_verified_publisher_stops_the_priority_cascade():
    sources = (CV, METRON, MetadataSource.GCD_LOCAL)
    kind = MetadataEntityKind.SERIES
    previous = MetadataSnapshot(
        entity_kind=kind,
        identities=tuple(identity(source) for source in sources),
        values=MetadataValues(publisher="Storm King Productions"),
        origins=(
            FieldOrigin(
                field="publisher",
                domain=field_domain(kind, "publisher"),
                observed_at=NOW,
                source=MetadataSource.GCD_LOCAL,
                publisher_brands=("Storm King Comics",),
            ),
        ),
    )
    primary, secondary = row(CV), row(METRON)
    primary.publisher = previous.values.publisher
    secondary.publisher = "Another publisher"
    result = assemble_metadata(
        kind,
        previous.identities,
        [primary, secondary],
        [runtime(source, priority=n).policy for n, source in enumerate(sources)],
        previous=previous,
        now=NOW,
        replace_managed=True,
        fields=frozenset({"publisher"}),
    )
    assert result.values.publisher == previous.values.publisher
    assert origin(result, "publisher").publisher_brands == ("Storm King Comics",)


@pytest.mark.parametrize(
    ("label", "publisher", "imprint"),
    [
        ("Marvel", "Marvel Comics", None),
        ("Image", "Image Comics", None),
        ("  ARCHIE  ", "Archie Comics", None),
        ("Titan", "Titan Comics", None),
        ("Action Lab", "Action Lab Comics", None),
        ("TKO", "TKO Studios", None),
        ("Zenescope", "Zenescope Entertainment", None),
        ("DMG/Valiant Entertainment", "Valiant Entertainment", None),
        ("Gle\u0301nat", "Éditions Glénat", None),
        ("講談社 [Kōdansha]", "Kodansha", None),
        ("ahoy comics", "AHOY Comics", None),
        ("DC Comics - Vertigo", "DC Comics", "Vertigo"),
        ("Marvel Comics - MAX", "Marvel Comics", "MAX"),
        ("BOOM! - Archaia", "BOOM! Studios", "Archaia"),
        ("Archaia", "Archaia", None),
        ("North - South Press", "North - South Press", None),
        ("Image Comics International", "Image Comics International", None),
    ],
)
def test_provider_labels_are_resolved_without_rewriting_evidence(label, publisher, imprint):
    source = row(CV).model_copy(update={"publisher": label})
    saved = assemble([source])
    assert (saved.values.publisher, saved.values.imprint) == (publisher, imprint)
    assert source.publisher == label
    if imprint:
        assert origin(saved, "imprint").source == CV


@pytest.mark.parametrize(
    ("publisher", "name", "expected"),
    [
        ("DC", "DC Vertigo", "Vertigo"),
        ("DC Comics", "Vertigo Comics", "Vertigo"),
        ("DC", "Black Label", "DC Black Label"),
        ("Dark Horse", "curious   objects", "Curious Objects"),
        ("Marvel", "max comics", "MAX"),
        ("BOOM! Studios", "BOOM! - Archaia", "Archaia"),
        ("Archaia", "BOOM! - Archaia", "BOOM! - Archaia"),
        ("Another Press", "Vertigo Comics", "Vertigo Comics"),
        ("Another Press", "Black Label", "Black Label"),
        ("DC", "Vertigo Comics International", "Vertigo Comics International"),
    ],
)
def test_imprint_aliases_are_exact_and_publisher_scoped(publisher, name, expected):
    names = PublisherNames()
    assert names.imprint(publisher, name) == expected
    assert names.imprint(publisher, expected) == expected


def test_each_standard_name_has_exactly_one_destination():
    names = PublisherNames()
    canonical = set(BUILTINS.values())
    assert len(BUILTINS) == len(STANDARD_ALIASES) + len(canonical)
    for full in canonical:
        assert names.split(full) == (full, None)
    for alias, full in STANDARD_ALIASES.items():
        assert names.split(alias) == (full, None)
        assert names.same(alias, full)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Marvel UK", "Marvel UK/Panini UK"),
        ("Panini UK", "Panini Comics"),
        ("Archaia", "Archaia Studios Press"),
        ("Dynamite", "Dynamite Entertainment"),
        ("Kodansha", "Kodansha USA"),
        ("Valiant Comics", "Valiant Entertainment"),
        ("IDW; Yoe Books", "IDW Publishing"),
        ("Marvel; DC", "Marvel Comics"),
        ("Glenat", "Glénat"),
    ],
)
def test_similar_or_joint_labels_do_not_imply_a_shared_publisher(first, second):
    assert not PublisherNames().same(first, second)


def test_previously_saved_alias_wins_over_a_new_standard_spelling():
    names = PublisherNames({key("Titan"): "Independent Press"})
    assert names.split("Titan") == ("Independent Press", None)
    assert not names.same("Titan", "Titan Comics")


@pytest.mark.parametrize(("incoming", "expected"), [("DC Comics", "Vertigo"), ("Other", "")])
def test_locked_parent_accepts_only_a_scoped_imprint(incoming, expected):
    source = row(METRON).model_copy(
        update={"publisher": incoming, "publication_choices": {"imprint": "Vertigo Comics"}}
    )
    saved = assemble(
        [source],
        current=MetadataValues(publisher="DC"),
        overrides=frozenset({"publisher"}),
        fields=frozenset({"publisher", "imprint"}),
    )
    assert saved.values.publisher == "DC"
    assert (saved.values.imprint or "") == expected
    if expected:
        assert origin(saved, "imprint").source == METRON
    held = assemble(
        [source],
        current=MetadataValues(publisher="DC"),
        overrides=frozenset({"publisher", "imprint"}),
        fields=frozenset({"publisher", "imprint"}),
    )
    assert held.values.imprint is None
