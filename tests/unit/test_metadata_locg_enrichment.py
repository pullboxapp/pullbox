"""Passive field evidence is explicit, bounded and cannot masquerade as a provider."""

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    PassiveReleaseOrigin,
)
from pullbox.schemas.metadata_sources import MetadataDomain
from pullbox.services.metadata_locg_enrichment import (
    IssueReleaseFacts,
    SeriesReleaseFacts,
    enrich_issue_snapshot,
    enrich_series_snapshot,
)

NOW = datetime(2026, 10, 3, 12, tzinfo=UTC)
IDENTITY = ExternalIdentityRef(IdentityNamespace.LOCG, Kind.SERIES, "77")


def evidence(**fields):
    return PassiveReleaseOrigin(
        **{"locg_series_id": "77", "release_ids": ("1001", "1002"), "fetched_at": NOW, **fields}
    )


def snapshot(**fields):
    return MetadataSnapshot(
        **{
            "entity_kind": Kind.SERIES,
            "identities": (IDENTITY,),
            "values": MetadataValues(),
            **fields,
        }
    )


def test_enrichment_preserves_old_schema_and_serializes_exact_passive_evidence():
    old = snapshot()
    facts = SeriesReleaseFacts(MetadataValues(publisher="Calendar publisher"), evidence(), (), ())
    result = enrich_series_snapshot(old, facts, now=NOW)
    assert result.values.publisher == "Calendar publisher"
    assert old.values.publisher is None
    assert result.schema_version == 1
    assert result.identities == old.identities and result.observed_identities == ()
    assert MetadataSnapshot.model_validate_json(result.model_dump_json()) == result
    assert not hasattr(Source, "LOCG"), "cached release context is not an executable source"


@pytest.mark.parametrize(
    "attributes",
    [
        {"source": Source.METRON_API},
        {"source_updated_at": NOW},
        {"user_override": True},
        {"embedded_documents": ("ComicInfo.xml",)},
        {"derivation": "catalog"},
        {"field": "image_url", "domain": MetadataDomain.ARTWORK},
        {"field": "description"},
    ],
)
def test_passive_origin_cannot_claim_provider_override_artwork_or_embedded_provenance(attributes):
    with pytest.raises(ValidationError):
        snapshot(
            origins=(
                FieldOrigin(
                    **{
                        "field": "publisher",
                        "domain": MetadataDomain.CORE,
                        "observed_at": NOW,
                        "passive_release": evidence(),
                        **attributes,
                    }
                ),
            )
        )


@pytest.mark.parametrize(
    "fields",
    [
        {"identities": ()},
        {"identities": (ExternalIdentityRef(IdentityNamespace.LOCG, Kind.SERIES, "78"),)},
        {
            "entity_kind": Kind.ISSUE,
            "identities": (ExternalIdentityRef(IdentityNamespace.LOCG, Kind.ISSUE, "77"),),
        },
    ],
)
def test_passive_origin_requires_the_same_confirmed_series_identity(fields):
    with pytest.raises(ValidationError):
        snapshot(
            **fields,
            origins=(
                FieldOrigin(
                    field="publisher",
                    domain=MetadataDomain.CORE,
                    observed_at=NOW,
                    passive_release=evidence(),
                ),
            ),
        )


@pytest.mark.parametrize(
    "fields",
    [
        {"locg_series_id": "0"},
        {"locg_series_id": "077"},
        {"release_ids": ()},
        {"release_ids": ("1001", "1001")},
        {"release_ids": ("-1",)},
        {"fetched_at": datetime(2026, 10, 3)},
    ],
)
def test_invalid_release_provenance_is_rejected(fields):
    with pytest.raises((ValidationError, ValueError)):
        evidence(**fields)


@pytest.mark.parametrize("protected", ["user", "archive", "disagreement"])
def test_enrichment_never_fills_a_protected_blank(protected):
    origin = FieldOrigin(
        field="publisher",
        domain=MetadataDomain.CORE,
        observed_at=NOW,
        user_override=protected == "user",
        embedded_documents=("ComicInfo.xml",) if protected == "archive" else (),
    )
    before = snapshot(
        origins=(origin,),
        diagnostics=(
            ("archive:series:publisher:disagreement",) if protected == "disagreement" else ()
        ),
    )
    facts = SeriesReleaseFacts(MetadataValues(publisher="Calendar publisher"), evidence(), (), ())
    result = enrich_series_snapshot(before, facts, now=NOW)
    assert result == before


ISSUE_IDENTITY = ExternalIdentityRef(IdentityNamespace.METRON, Kind.ISSUE, "100")
DAY = date(2026, 9, 30)


def issue_evidence(**fields):
    return evidence(
        **{
            "issue_identity": ISSUE_IDENTITY,
            "issue_number_text": "50-X",
            "matched_store_date": DAY,
            "match_kind": "exact_issue",
            **fields,
        }
    )


def issue_snapshot(**fields):
    return snapshot(
        **{
            "entity_kind": Kind.ISSUE,
            "identities": (ISSUE_IDENTITY,),
            "values": MetadataValues(issue_number_text="50-X"),
            **fields,
        }
    )


@pytest.mark.parametrize(
    "case",
    [
        "higher",
        "lower",
        "protected",
        "locked_clear",
        "embedded",
        "unmanaged",
        "newer_detail",
        "disabled",
        "older_locg",
    ],
)
def test_primary_release_respects_managed_priority_and_protection(case, monkeypatch):
    from datetime import timedelta

    from pullbox.core import metadata_proxy
    from pullbox.schemas.metadata_sources import LocgPriority
    from tests.unit.test_metadata_discovery import runtime

    monkeypatch.setattr(metadata_proxy, "_locg_enabled", case != "disabled")
    linked = ExternalIdentityRef(IdentityNamespace.LOCG, Kind.ISSUE, "1001")
    policy = runtime(Source.METRON_API).policy.model_copy(
        update={
            "enabled": True,
            "priority": 5,
            "domain_priorities": {},
            "locg_priority": LocgPriority(
                priority=8 if case == "lower" else 1, domain_priorities={}
            ),
        }
    )
    old = DAY + timedelta(days=28) if case != "locked_clear" else None
    kwargs = {"source": Source.METRON_API}
    if case in {"protected", "locked_clear"}:
        kwargs = {"user_override": True}
    if case == "embedded":
        kwargs = {"embedded_documents": ("MetronInfo.xml",)}
    if case in {"newer_detail", "older_locg"}:
        kwargs = {"copied_from": "locg", "provider_managed": True}
    origin = FieldOrigin(
        field="store_date",
        domain=MetadataDomain.CORE,
        observed_at=NOW + timedelta(days=1 if case == "newer_detail" else -1),
        **kwargs,
    )
    before = issue_snapshot(
        identities=(ISSUE_IDENTITY, linked),
        values=MetadataValues(issue_number_text="50-X", store_date=old),
        origins=() if case == "unmanaged" else (origin,),
    )
    proof = issue_evidence(issue_identity=linked, match_kind="locg_primary", release_ids=("1001",))
    result = enrich_issue_snapshot(before, IssueReleaseFacts(1, proof), now=NOW, policies=[policy])
    if case in {"higher", "older_locg"}:
        assert result.values.store_date == DAY and result.origins[0].passive_release == proof
        from pullbox.services.metadata_assembly import eligible, supplement

        assert not eligible(result, "store_date", [policy], source=Source.METRON_API)
        stale = NOW - timedelta(minutes=1)
        assert supplement(result, {"store_date": old}, stale, [policy]) == result
        fresh = NOW + timedelta(minutes=1)
        assert supplement(result, {"store_date": old}, fresh, [policy]).values.store_date == old
    else:
        assert result == before


@pytest.mark.parametrize("match_kind", ["exact_issue", "number_date"])
def test_issue_enrichment_retains_native_identity_and_round_trips_provenance(match_kind):
    before = issue_snapshot(values=MetadataValues(issue_number_text="50-X", cover_date=DAY))
    facts = IssueReleaseFacts(1, issue_evidence(match_kind=match_kind))
    result = enrich_issue_snapshot(before, facts, now=NOW)
    assert result.values.store_date == DAY
    assert result.values.cover_date == before.values.cover_date
    assert result.identities == before.identities
    assert result.observed_identities == ()
    assert MetadataSnapshot.model_validate_json(result.model_dump_json()) == result
    assert result.origins[0].passive_release == facts.origin


@pytest.mark.parametrize(
    "fields",
    [
        {"issue_identity": None},
        {"issue_number_text": None},
        {"matched_store_date": None},
        {"match_kind": None},
        {"issue_identity": IDENTITY},
        {"issue_identity": ExternalIdentityRef(IdentityNamespace.LOCG, Kind.ISSUE, "1001")},
        {"issue_number_text": "050-X"},
    ],
)
def test_passive_issue_proof_cannot_be_partial_or_use_a_variant_as_native_identity(fields):
    with pytest.raises((ValidationError, ValueError)):
        issue_evidence(**fields)


@pytest.mark.parametrize(
    "fields",
    [
        {"identities": ()},
        {"values": MetadataValues(issue_number_text="50-O", store_date=DAY)},
        {"values": MetadataValues(issue_number_text="50-X", store_date=date(2026, 10, 1))},
    ],
)
def test_issue_origin_must_match_the_exact_snapshot_identity_number_and_date(fields):
    with pytest.raises(ValidationError):
        issue_snapshot(
            **{
                "values": MetadataValues(issue_number_text="50-X", store_date=DAY),
                "origins": (
                    FieldOrigin(
                        field="store_date",
                        domain=MetadataDomain.CORE,
                        observed_at=NOW,
                        passive_release=issue_evidence(),
                    ),
                ),
                **fields,
            }
        )


@pytest.mark.parametrize("field", ["title", "cover_date", "price_amount", "issue_number_text"])
def test_issue_release_provenance_is_restricted_to_store_dates(field):
    with pytest.raises(ValidationError):
        issue_snapshot(
            values=MetadataValues(issue_number_text="50-X", store_date=DAY),
            origins=(
                FieldOrigin(
                    field=field,
                    domain=MetadataDomain.CORE,
                    observed_at=NOW,
                    passive_release=issue_evidence(),
                ),
            ),
        )
