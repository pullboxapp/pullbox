"""Series country is not a language, a currency or a price market."""

import json

import pytest

from pullbox.core.series_sidecar import render_series_sidecar
from pullbox.providers.metadata import gcd_api_normalization
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.services.metadata_assembly import supplement
from pullbox.services.series_editor_sources import _values
from pullbox.services.series_metadata_editor import _validated
from tests.unit.test_metadata_assembly import METRON, NOW, Kind, assemble, origin
from tests.unit.test_metadata_discovery import row


@pytest.mark.parametrize(
    "raw, code",
    [
        (" us ", "US"),
        ("USA", "US"),
        ("United States of America", "US"),
        ("United  States", "US"),
        ("U.K.", "GB"),
        ("GBR", "GB"),
        ("United Kingdom", "GB"),
        ("CAN", "CA"),
        ("Côte d'Ivoire", "CI"),
        ("Türkiye", "TR"),
    ],
)
def test_country_codes_in_editor_provider_and_supplement(raw, code):
    assert _validated("country", raw) == code
    profile = gcd_api_normalization.series({"id": 21, "name": "Example", "country": raw})
    assert profile.publication_choices["country"] == _values(profile)["country"] == code
    assert supplement(assemble([]), {"country": raw}, NOW).values.country == code


@pytest.mark.parametrize(
    "raw", ["YU", "SUHH", "XX", "zz", "en-US", "USD", "US/CA", "Korea", "Congo"]
)
def test_do_not_guess_or_adopt_ambiguous_or_historic_countries(raw):
    with pytest.raises(ValueError, match="country"):
        _validated("country", raw)
    profile = gcd_api_normalization.series({"id": 21, "name": "Example", "country": raw})
    assert "country" not in profile.publication_choices
    assert supplement(assemble([]), {"country": raw}, NOW).values.country is None


def test_all_country_options_round_trip():
    from pullbox.core.countries import COUNTRY_OPTIONS

    assert len(COUNTRY_OPTIONS) == len(dict(COUNTRY_OPTIONS)) == 249
    for code, label in COUNTRY_OPTIONS:
        assert len(code) == 2 and code.isupper() and label.startswith(f"{code} - ")
        assert _validated("country", label[5:]) == _validated("country", code) == code
    assert _validated("country", None) is None


def test_country_refresh_respects_protection_unknowns_and_equivalent_values():
    def refresh(country, **kwargs):
        candidate = row(METRON).model_copy(update={"publication_choices": {"country": country}})
        return assemble([candidate], fields=frozenset({"country"}), replace_managed=True, **kwargs)

    assert refresh("XX").values.country is None
    locked = refresh("US", overrides=frozenset({"country"}))
    assert refresh("US", previous=locked).values.country is None
    before = refresh("UK")
    assert before.values.country == "GB"
    same = before.values.model_copy(update={"country": "United Kingdom"})
    result = refresh("GBR", current=same, previous=before)
    assert result.values.country == "GB" and not origin(result, "country").user_override
    historical = before.model_copy(update={"values": MetadataValues(country="YU")})
    assert refresh("RS", previous=historical).values.country == "YU"
    assert supplement(historical, {"country": "RS"}, NOW).values.country == "YU"


def test_country_sidecar_normalizes_equivalents_and_protects_conflicts():
    def render(existing, refresh=True):
        snapshot = MetadataSnapshot(
            entity_kind=Kind.SERIES,
            identities=(),
            values=MetadataValues(title="Night", country="USA"),
        )
        return json.loads(
            render_series_sidecar(
                snapshot,
                (),
                json.dumps(existing).encode(),
                updated_at=NOW,
                refresh_baseline=MetadataValues(title="Night", country="US") if refresh else None,
            )
        )

    data = render({"Country": "United States", "metadata": {"country": "us", "keep": 1}})
    assert data["Country"] == data["metadata"]["country"] == "US"
    assert data["metadata"]["keep"] == 1
    values = data["pullbox"]["snapshot"]["values"]
    assert values["country"] == "US"
    values["country"] = "USA"
    assert render(data)["Country"] == "US"
    for other in ("CA", "YU", "unknown"):
        data["metadata"]["country"] = other
        with pytest.raises(ValueError):
            render(data)
        assert render(data, refresh=False)["metadata"]["country"] == other
