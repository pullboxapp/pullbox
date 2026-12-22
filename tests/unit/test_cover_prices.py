"""Price labels are currency amounts; Metron's country identifies the market."""

import pytest

from pullbox.providers.metadata.edition_choices import gcd_choices, metron_choices
from pullbox.schemas.metadata_issue_prices import (
    IssuePriceEntry,
    parse_cover_prices,
    project_prices,
)
from pullbox.schemas.metadata_snapshot import MetadataValues
from pullbox.services.archive_metadata_reconciliation import reconcile_archive_metadata
from pullbox.services.metadata_assembly import assemble_metadata
from tests.unit.test_archive_metadata_reconciliation import files, mi
from tests.unit.test_metadata_assembly import METRON, NOW, Kind, identity


@pytest.mark.parametrize(
    "raw,label,country",
    [
        ("US 003.990 USD", "3.99 USD", "US"),
        ("usd 3.5", "3.50 USD", "US"),
        ("CA .5", "0.50 CAD", "CA"),
        ("0 gbp", "0.00 GBP", "GB"),
        ("NZ 2", "2.00 NZD", "NZ"),
        ("500.00 JPY", "500 JPY", "JP"),
        ("1.2 KWD", "1.200 KWD", "KW"),
        ("3.999 USD", "3.999 USD", "US"),
        ("5 EUR", "5.00 EUR", None),
        ("FR 3 EUR", "FR 3.00 EUR", "FR"),
        ("12.50 FRF", "12.50 FRF", None),
    ],
)
def test_round_trip_without_guessing_or_rounding(raw, label, country):
    (entry,) = parse_cover_prices(raw)
    assert entry.label() == label
    assert entry.country == country
    assert parse_cover_prices(label) == (entry,)
    if country:
        assert entry.xml_price() == IssuePriceEntry(country=country, amount=entry.amount)


@pytest.mark.parametrize("price", ["US 3.99 CAD", "3.99 ZZZ", "$3.99", "3.99 XXX", "1e5 USD"])
def test_invalid_or_ambiguous_input(price):
    with pytest.raises(ValueError):
        parse_cover_prices(price)


def test_legacy_storage_remains_readable_even_when_not_safe_to_project():
    for code in ("ZZZ", "CAD"):
        row = IssuePriceEntry(country="US", amount="4.99", currency=code)
        assert row.label() == f"US 4.99 {code}"
        with pytest.raises(ValueError):
            row.xml_price()


def test_provider_prices_are_normalized_as_a_complete_list():
    assert gcd_choices({"price": "USD 3.990; 5 cad"}).prices == "3.99 USD\n5.00 CAD"
    assert gcd_choices({"price": "1 USD; 2 ZZZ"}) is None
    assert gcd_choices({"price": "1 USD;"}) is None
    assert metron_choices({"price": "0", "price_currency": "usd"}).prices == "0.00 USD"


def test_euro_projection_requires_one_matching_market():
    price = parse_cover_prices("3 EUR")
    for existing in (None, parse_cover_prices("FR 2"), parse_cover_prices("FR 3\nDE 3")):
        with pytest.raises(ValueError):
            project_prices(price, existing)
    assert project_prices(price, parse_cover_prices("FR 3")) == (
        IssuePriceEntry(country="FR", amount="3.00"),
    )


@pytest.mark.parametrize("amount, conflict", [("2.95", False), ("2.99", True)])
def test_import_compares_legacy_saved_currency_to_xml_without_replacing_it(amount, conflict):
    current = MetadataValues(
        prices=(
            IssuePriceEntry(currency="USD", amount="2.0"),
            IssuePriceEntry(currency="CAD", amount="2.950"),
        )
    )
    prices = f'<Prices><Price country="CA">{amount}</Price><Price country="US">2</Price></Prices>'
    result = assemble_metadata(
        Kind.ISSUE,
        (identity(METRON, Kind.ISSUE),),
        (),
        (),
        now=NOW,
        current=current,
        archive=reconcile_archive_metadata(files(metron=mi(prices))),
    )
    assert result.values.prices == current.prices
    assert ("archive:issue:prices:current_disagreement" in result.diagnostics) is conflict
