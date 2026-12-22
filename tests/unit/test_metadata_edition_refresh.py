"""Confirmed printing evidence is narrower than an issue identity."""

import pytest

from pullbox.schemas.metadata_issue_prices import parse_cover_prices
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import EditionChoices
from pullbox.services.metadata_edition_refresh import apply_verified_editions, provider_offers
from tests.unit.test_metadata_assembly import METRON, NOW, Kind, Source, identity, origin
from tests.unit.test_metadata_discovery import runtime
from tests.unit.test_metadata_source_reads import issue_row

LOCAL = Source.GCD_LOCAL
API = Source.GCD_API_V2
CODE = "75960621641300111"


def apply(sources, *, reviewed=False, current=None, metron_price="4.990 USD"):
    rows = [
        issue_row(
            source=s,
            identity_namespace=s.identity_namespace,
            edition_choices=EditionChoices(
                upc=CODE,
                prices=metron_price if s == METRON else "4.99 USD",
                label="Main listing" if s == METRON else "Direct edition",
            ),
        )
        for s in sources
    ]
    snapshot = MetadataSnapshot(
        entity_kind=Kind.ISSUE,
        identities=tuple(dict.fromkeys(identity(s, Kind.ISSUE, "123") for s in sources)),
        values=current or MetadataValues(),
    )
    policies = [runtime(s, priority=i).policy for i, s in enumerate(sources)]
    return apply_verified_editions(
        snapshot, provider_offers(rows[::-1], NOW, reviewed_gcd=reviewed), policies
    )


def test_gcd_transports_cannot_confirm_each_other_or_override_a_reviewed_printing():
    assert not apply([API, LOCAL]).values.upc
    assert not apply([METRON, LOCAL], reviewed=True).values.upc
    selected = MetadataValues(upc=CODE)
    assert apply([LOCAL], current=selected, reviewed=True).values == selected


def test_only_equivalent_cover_labels_agree_for_edition_updates():
    from pullbox.services.metadata_edition_refresh import EditionOffer

    offer = EditionOffer("locg", {"upc": CODE, "cover_type": "Cardstock"}, NOW, ())
    assert offer.confirmed_for(MetadataValues(cover_type="Card Stock Cover"), offer.codes)
    assert not offer.confirmed_for(MetadataValues(cover_type="Glossy Cardstock"), offer.codes)
    assert not offer.confirmed_for(MetadataValues(cover_type="Special stock"), offer.codes)


def test_known_physical_differences_block_edition_specific_updates():
    from pullbox.services.metadata_edition_refresh import EditionOffer

    offer = EditionOffer(
        "locg", {"upc": CODE, "edition_format": "Hardcover", "cover_type": "Case Bound"}, NOW, ()
    )
    assert offer.confirmed_for(MetadataValues(publication_binding="hardcover"), offer.codes)
    assert not offer.confirmed_for(
        MetadataValues(publication_binding="trade_paperback"), offer.codes
    )
    assert not offer.confirmed_for(MetadataValues(construction="saddle_stitched"), offer.codes)


@pytest.mark.parametrize("sources", [[METRON, LOCAL], [API, METRON]])
def test_edition_facts_follow_authority_not_read_order(sources):
    saved = apply(sources)
    assert saved.values.prices == parse_cover_prices("4.99 USD")
    assert origin(saved, "prices").managed_source == sources[0]
    assert saved.values.variant_name == "Direct edition"
    assert origin(saved, "variant_name").managed_source.identity_namespace == API.identity_namespace


def test_verified_price_mismatch_needs_review_without_blocking_the_other_fields():
    saved = apply([METRON, LOCAL], metron_price="3.99 USD")
    assert not saved.values.prices
    assert saved.values.upc == CODE
    assert "review:issue:prices" in saved.diagnostics


@pytest.mark.parametrize("locked", [None, parse_cover_prices("3.50 USD")])
def test_verified_edition_never_changes_a_protected_price_or_clear(locked):
    from pullbox.services.metadata_assembly import assemble_metadata

    snapshot = assemble_metadata(
        Kind.ISSUE,
        (identity(METRON, Kind.ISSUE),),
        (),
        (),
        current=MetadataValues(upc=CODE, prices=locked),
        now=NOW,
        overrides=frozenset({"prices"}),
    )
    row = issue_row(
        source=METRON,
        identity_namespace=METRON.identity_namespace,
        edition_choices=EditionChoices(upc=CODE, prices="4.99 USD"),
    )
    checked = apply_verified_editions(
        snapshot, provider_offers([row], NOW, reviewed_gcd=False), [runtime(METRON).policy]
    )
    assert checked.values.prices == locked
    assert origin(checked, "prices").user_override
    assert "review:issue:prices" not in checked.diagnostics


def test_refresh_keeps_all_saved_markets_and_rejects_price_drift():
    snapshot = apply([METRON, LOCAL], metron_price="4.99 USD\n6.99 CAD")
    assert snapshot.values.prices == parse_cover_prices("4.99 USD\n6.99 CAD")
    for price in ("4.99 USD", "5.99 USD"):
        row = issue_row(
            source=METRON,
            identity_namespace=METRON.identity_namespace,
            edition_choices=EditionChoices(upc=CODE, prices=price),
        )
        checked = apply_verified_editions(
            snapshot, provider_offers([row], NOW, reviewed_gcd=False), [runtime(METRON).policy]
        )
        assert checked.values.prices == snapshot.values.prices
        assert ("review:issue:prices" in checked.diagnostics) == (price == "5.99 USD")


def test_conflicting_library_gtin_or_selected_printing_blocks_inferred_edition():
    for values in (MetadataValues(gtin="759606059638"), MetadataValues(printing="Third")):
        assert apply([LOCAL, METRON], current=values).values == values
