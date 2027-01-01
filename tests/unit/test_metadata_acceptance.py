"""Acceptance is narrower than catalog refresh, even with the same evidence."""

import pytest

from pullbox.schemas.metadata_snapshot import ContentRating, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import MetadataFetch, SourceCapability, SourceStatus
from pullbox.services.metadata_acceptance import accepted_fields, project_missing
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_enrichment import _preview_record
from pullbox.services.metadata_series_refresh_state import RefreshEntityState
from tests.unit.test_metadata_assembly import NOW, Kind, Source, identity
from tests.unit.test_metadata_discovery import registration, row, runtime
from tests.unit.test_metadata_source_reads import ReadAdapter, issue_row

GCD = Source.GCD_LOCAL
METRON = Source.METRON_API


def ratings(label, previous=None):
    source = GCD if previous else METRON
    profile = issue_row(
        source=source, identity_namespace=source.identity_namespace, content_rating=label
    )
    return assemble_metadata(
        Kind.ISSUE,
        [identity(s, Kind.ISSUE, "123") for s in (GCD, METRON)],
        [profile],
        [runtime(GCD, priority=1).policy, runtime(METRON, priority=2).policy],
        now=NOW,
        previous=previous,
        replace_managed=True,
        parent_identities=[identity(s) for s in (GCD, METRON)],
        fields=frozenset({"content_rating"}),
    )


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Suggested for Mature Readers", "Mature"),
        ("Ages 17+; suggested for mature readers", "Mature"),
        ("T+/ Teen Plus", "Teen Plus"),
        ("Ages 15+", None),
        ("Parental Advisory", None),
    ],
)
def test_normalization_keeps_exact_label_without_guessing_age_bands(label, expected):
    choice = ContentRating(label=label)
    assert choice.label == label
    assert choice.normalized == expected


@pytest.mark.parametrize("label", ["Ages 15+", "Parental Advisory", "Ages 13+"])
def test_unmapped_offer_cannot_strip_accepted_classification_or_change_origin(label):
    old = ratings("Teen")
    new = ratings(label, old)
    assert new.values.content_rating == old.values.content_rating
    assert new.origins == old.origins
    assert "review:issue:content_rating" in new.diagnostics


def test_known_different_rating_still_follows_priority():
    changed = ratings("Rated T+", ratings("Teen"))
    assert changed.values.content_rating.normalized == "Teen Plus"


async def test_verified_series_keywords_without_locg():
    from pullbox.core.metadata_identity_state import IdentityVerificationState

    profile = row(GCD).model_copy(update={"keyword_choices": ("Crossovers",)})
    source = ReadAdapter(result=MetadataFetch(status=SourceStatus.OK, data=profile))
    source.source = GCD
    reader = MetadataSourceRegistry(
        [runtime(GCD)], factories={GCD: registration(source, capabilities=list(SourceCapability))}
    )
    parent = RefreshEntityState(
        1,
        MetadataValues(title="Example"),
        None,
        0,
        ((identity(GCD), IdentityVerificationState.VERIFIED, 1),),
        0,
        None,
    )
    result = await _preview_record(
        reader, parent, None, allowed=frozenset({"keywords"}), only_issue=False
    )
    assert [p.key for p in result.proposals] == ["keywords"]
    assert result.write.snapshot.values.keywords == ("Crossovers",)
    assert result.write.snapshot.values.title == "Example"


def test_projection_cannot_widen_into_catalog_artwork_links_or_protected_blanks():
    current = MetadataValues(title="Book", issue_count=1)
    record = RefreshEntityState(
        1, current, None, 0, (), 0, None, overrides=frozenset({"publisher"})
    )
    offer = MetadataSnapshot(
        entity_kind=Kind.SERIES,
        identities=(identity(GCD),),
        values=MetadataValues(
            title="Other",
            publisher="Avoid",
            description="New",
            issue_count=12,
            image_url="https://example.org/book.jpg",
            country="US",
        ),
    )
    assert accepted_fields(record, offer) == {"title", "description", "country"}
    assert accepted_fields(record, offer, missing_only=True) == {"description", "country"}
    assert accepted_fields(record, offer, selected=frozenset({"description"})) == {"description"}
    with pytest.raises(ValueError, match="no longer missing"):
        project_missing(record, offer, frozenset({"description", "issue_count"}))
    projected = project_missing(record, offer, frozenset({"description"}))
    assert not projected.identities
    assert projected.values == current.model_copy(update={"description": "New"})


def test_missing_only_preserves_zero_and_standalone_rating_decision():
    record = RefreshEntityState(1, MetadataValues(page_count=0), None, 0, (), 0, None)
    proposal = MetadataSnapshot(
        entity_kind=Kind.ISSUE,
        identities=(),
        values=MetadataValues(page_count=16, content_rating=ContentRating(label="Mature")),
    )
    assert accepted_fields(record, proposal, missing_only=True) == {"content_rating"}
    assert not accepted_fields(record, proposal, missing_only=True, classified=True)
    with pytest.raises(ValueError, match="no longer missing"):
        project_missing(record, proposal, frozenset({"content_rating"}), classified=True)


@pytest.mark.parametrize(
    "status,expected",
    [
        (SourceStatus.UNAVAILABLE, "unavailable"),
        (SourceStatus.TIMEOUT, "unavailable"),
        (SourceStatus.RATE_LIMITED, "unavailable"),
        (SourceStatus.INCOMPATIBLE_RESPONSE, "conflict"),
        (SourceStatus.NOT_FOUND, "needs_retrieval"),
        (SourceStatus.EMPTY, "needs_retrieval"),
    ],
)
def test_only_contradictions_are_conflicts(status, expected):
    from pullbox.services.metadata_acceptance import source_decision

    assert source_decision(status) == expected


def test_refresh_groups_are_complete_and_do_not_expand_prior_authorizations():
    from pullbox.services.library_refresh import ISSUE_LABELS, SERIES_FIELD_LABELS
    from pullbox.services.metadata_acceptance import (
        ISSUE_DESCRIPTIVE,
        ISSUE_SUPPLEMENTAL,
        SERIES_DESCRIPTIVE,
    )
    from pullbox.services.metadata_editions import EDITION_FIELDS
    from pullbox.services.metadata_enrichment import EnrichmentFields

    assert ISSUE_LABELS.keys() == ISSUE_DESCRIPTIVE | ISSUE_SUPPLEMENTAL | EDITION_FIELDS
    assert SERIES_FIELD_LABELS.keys() == SERIES_DESCRIPTIVE
    legacy = EnrichmentFields.parse("all")
    assert legacy.mode is None and not (legacy.allowed & EDITION_FIELDS)
    assert "country" not in EnrichmentFields.parse("publication").allowed
    for mode in ("managed", "missing"):
        fields = EnrichmentFields.parse("all", mode=mode)
        assert fields.allowed == ISSUE_LABELS.keys() | SERIES_FIELD_LABELS.keys()
        assert not fields.allowed & {"status", "issue_count", "image_url", "issue_number_text"}
        assert "country" in EnrichmentFields.parse("publication", mode=mode).allowed


async def test_managed_refresh_respects_unselected_provider_and_local_edits():
    from dataclasses import replace

    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.services.metadata_enrichment import EnrichmentFields
    from pullbox.services.metadata_series_refresh_state import SeriesRefreshState

    links = [identity(s) for s in (GCD, METRON)]
    policies = [runtime(METRON, priority=1).policy, runtime(GCD, priority=2).policy]
    before = assemble_metadata(
        Kind.SERIES, links, [row(METRON, title="Preferred")], policies, now=NOW
    )
    parent = RefreshEntityState(
        1,
        before.values,
        before,
        1,
        tuple((i, IdentityVerificationState.VERIFIED, 1) for i in links),
        0,
        None,
    )
    selected = EnrichmentFields.parse("titles", mode="managed")

    async def preview(record, gcd_priority):
        source = ReadAdapter(
            result=MetadataFetch(status=SourceStatus.OK, data=row(GCD, title="Second"))
        )
        source.source = GCD
        local = runtime(GCD, priority=gcd_priority)
        reader = MetadataSourceRegistry(
            [local], factories={GCD: registration(source, capabilities=list(SourceCapability))}
        )
        return await _preview_record(
            reader,
            record,
            None,
            allowed=selected.allowed,
            only_issue=False,
            fields=selected,
            state=SeriesRefreshState(record, (), (policies[0], local.policy)),
        )

    assert not (await preview(parent, 2)).proposals
    updated = await preview(parent, 0)
    assert [(p.previous, p.value) for p in updated.proposals] == [("Preferred", "Second")]
    assert not (await preview(replace(parent, overrides=frozenset({"title"})), 0)).proposals
    for value in ("Mine", None):
        edited = replace(parent, values=parent.values.model_copy(update={"title": value}))
        assert not (await preview(edited, 0)).proposals


async def test_refresh_edition_only_requires_printing_evidence_and_does_not_write_codes():
    from dataclasses import replace

    from pullbox.core.metadata_identity_state import IdentityVerificationState as Verification
    from pullbox.schemas.metadata_sources import EditionChoices
    from pullbox.services.metadata_enrichment import EnrichmentFields
    from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
    from tests.unit.test_metadata_edition_refresh import CODE

    parent = RefreshEntityState(
        1,
        MetadataValues(title="Parent"),
        None,
        0,
        ((identity(GCD), Verification.VERIFIED, 1),),
        0,
        None,
    )
    issue = RefreshEntityState(
        2,
        MetadataValues(issue_number_text="1"),
        None,
        0,
        ((identity(GCD, Kind.ISSUE, "123"), Verification.VERIFIED, 1),),
        0,
        None,
    )
    details = issue_row(
        source=GCD,
        identity_namespace=GCD.identity_namespace,
        issue_number_text="1",
        issue_number_key="1",
        edition_choices=EditionChoices(upc=CODE, label="Direct edition", prices="4.99 USD"),
    )
    adapter = ReadAdapter(result=MetadataFetch(status=SourceStatus.OK, data=details))
    adapter.source = GCD
    reader = MetadataSourceRegistry(
        [runtime(GCD)], factories={GCD: registration(adapter, capabilities=list(SourceCapability))}
    )
    fields = EnrichmentFields.parse("edition", mode="missing")

    async def preview(member):
        return await _preview_record(
            reader,
            member,
            parent,
            allowed=fields.allowed,
            only_issue=True,
            fields=fields,
            state=SeriesRefreshState(parent, (member,), (runtime(GCD).policy,)),
        )

    assert not (await preview(issue)).proposals
    review = await preview(replace(issue, values=issue.values.model_copy(update={"upc": CODE})))
    assert [(p.key, p.value) for p in review.proposals] == [("variant_name", "Direct edition")]
    assert review.write.snapshot.values.prices is None
    assert review.write.snapshot.values.upc == CODE
    assert {o.field for o in review.write.snapshot.origins} == {"variant_name"}
