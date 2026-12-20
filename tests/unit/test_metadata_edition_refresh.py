"""Confirmed printing evidence is narrower than an issue identity."""

import pytest

from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import EditionChoices
from pullbox.services.metadata_edition_refresh import apply_verified_editions, provider_offers
from tests.unit.test_metadata_assembly import METRON, NOW, Kind, Source, identity, origin
from tests.unit.test_metadata_discovery import runtime
from tests.unit.test_metadata_source_reads import issue_row

LOCAL = Source.GCD_LOCAL
API = Source.GCD_API_V2
CODE = "75960621641300111"


def apply(sources, *, reviewed=False, current=None):
    rows = [
        issue_row(
            source=s,
            identity_namespace=s.identity_namespace,
            edition_choices=EditionChoices(
                upc=CODE,
                prices="3.99 USD" if s == METRON else "4.99 USD",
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


@pytest.mark.parametrize("sources", [[METRON, LOCAL], [API, METRON]])
def test_edition_facts_follow_authority_not_read_order(sources):
    saved = apply(sources)
    expected = "3.99" if sources[0] == METRON else "4.99"
    assert saved.values.prices[0].amount == expected
    assert origin(saved, "prices").managed_source == sources[0]
    assert saved.values.variant_name == "Direct edition"
    assert origin(saved, "variant_name").managed_source.identity_namespace == API.identity_namespace


def test_conflicting_library_gtin_or_selected_printing_blocks_inferred_edition():
    for values in (MetadataValues(gtin="759606059638"), MetadataValues(printing="Third")):
        assert apply([LOCAL, METRON], current=values).values == values
