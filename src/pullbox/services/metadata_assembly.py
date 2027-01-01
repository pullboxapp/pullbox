"""Assemble one identity-bound snapshot before any database or archive mutation."""

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal

from pydantic import ValidationError

from pullbox.core.featured_names import APPEARANCE_FIELDS, APPEARANCE_GROUP
from pullbox.core.issue_numbers import parse_issue_number_text
from pullbox.core.languages import language_code
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.core.publication import PUBLICATION_FIELDS
from pullbox.core.publication_frequency import normalize_frequency
from pullbox.core.publisher_names import PublisherNames
from pullbox.core.publisher_relationships import is_brand_label, is_imprint_label
from pullbox.core.series_codes import SERIES_CODES
from pullbox.schemas.metadata_issue_prices import equivalent_prices
from pullbox.schemas.metadata_labels import selectable_labels
from pullbox.schemas.metadata_snapshot import (
    ContentRating,
    EmbeddedDocument,
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.schemas.metadata_sources import (
    MetadataDomain,
    PrioritySource,
    ProviderIssueRead,
    ProviderSeriesRead,
    ProviderStoryArcRead,
    SourcePolicyRead,
)
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.metadata_publication_refresh import publication_values
from pullbox.services.metadata_story_titles import (
    Inferences,
    profile_story_title,
    reported_inferences,
)
from pullbox.services.provider_artwork import allowed_artwork_url

type MetadataCandidate = ProviderSeriesRead | ProviderIssueRead | ProviderStoryArcRead


RATING_SOURCES = frozenset(
    {MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2, MetadataSource.METRON_API}
)
RATING_REVIEW = "review:issue:content_rating"


class MetadataAssemblyError(ValueError):
    """Evidence cannot safely describe one canonical entity."""


class EmbeddedIdentityMismatchError(MetadataAssemblyError):
    """One archive identifier contradicts a verified identifier for this target."""

    def __init__(self, embedded: ExternalIdentityRef, verified: ExternalIdentityRef) -> None:
        super().__init__("Exact identities disagree. Review the match.")
        self.embedded = embedded
        self.verified = verified


def missing_metadata_value(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value == ()


type FieldRank = tuple[int, bool, str]


class FieldPriority:
    """Rank field evidence independently of which providers this run contacted."""

    def __init__(self, policies: Sequence[SourcePolicyRead]) -> None:
        self.registered = {policy.source: policy for policy in policies}
        if len(self.registered) != len(policies):
            raise MetadataAssemblyError("Metadata source policies repeat a source.")
        self.locg = next((p.locg_priority for p in policies if p.locg_priority), None)

    def rank(self, source: PrioritySource, domain: MetadataDomain) -> FieldRank:
        if source == "locg":
            # Without a saved position, LOCG fills gaps after all enabled sources.
            # A tie also favors a registered source, as in SourcePolicyRead.prefers_locg.
            return (self.locg.rank(domain) if self.locg else 1001, True, source)
        policy = self.registered.get(source)
        if not policy or not policy.enabled:
            return (1002, False, source.value)
        return (policy.domain_priorities.get(domain, policy.priority), False, source.value)

    def may_replace(
        self, source: PrioritySource, prior: FieldOrigin | None, *, locg_linked: bool
    ) -> bool:
        if not prior or prior.user_override or prior.embedded_documents:
            return False
        # An explicit issue title always supersedes a title inferred from the story index.
        if prior.story_title_fallback:
            return True
        saved: PrioritySource | None = prior.managed_source
        if (
            prior.passive_release
            and prior.passive_release.match_kind == "locg_primary"
            and locg_linked
            and locg_enabled()
        ):
            saved = "locg"
        if prior.provider_managed and prior.copied_from == "locg":
            if not locg_linked or not locg_enabled():
                return True
            saved = "locg"
        if saved is None:
            # Only explicitly unlocked edits and inferred/release facts are replaceable.
            return (
                prior.provider_managed
                or prior.derivation is not None
                or prior.passive_release is not None
            )
        return self.rank(source, prior.domain) <= self.rank(saved, prior.domain)


def eligible(
    snapshot: MetadataSnapshot,
    field: str,
    policies: Sequence[SourcePolicyRead] = (),
    *,
    source: PrioritySource = "locg",
) -> bool:
    """Apply the same replacement rules to supplemental, verified detail facts."""
    prior = next((o for o in snapshot.origins if o.field == field), None)
    if prior and (prior.user_override or prior.embedded_documents):
        return False
    if any(d.startswith(f"archive:{snapshot.entity_kind}:{field}:") for d in snapshot.diagnostics):
        return False
    if missing_metadata_value(getattr(snapshot.values, field)):
        return True
    return bool(policies) and FieldPriority(policies).may_replace(
        source,
        prior,
        locg_linked=any(ref.namespace is IdentityNamespace.LOCG for ref in snapshot.identities),
    )


def _brand_choice(
    origin: FieldOrigin | None, publisher: str | None, field: str, incoming: object
) -> Literal["publisher", "brand"] | None:
    if (
        field not in {"publisher", "imprint"}
        or not origin
        or not origin.publisher_brands
        or not publisher
        or not isinstance(incoming, str)
    ):
        return None
    if field == "publisher" and incoming.casefold() == publisher.casefold():
        return "publisher"
    if is_brand_label(publisher, origin.publisher_brands, incoming):
        return "brand"
    return None


def supplement(
    snapshot: MetadataSnapshot,
    fields: dict[str, object],
    checked: datetime,
    policies: Sequence[SourcePolicyRead] = (),
    *,
    source: PrioritySource = "locg",
    story_title_fallback: bool = False,
) -> MetadataSnapshot:
    values = snapshot.values.model_dump()
    origins = {o.field: o for o in snapshot.origins}
    for field, value in fields.items():
        if field == "publication_frequency" and isinstance(value, str):
            value = normalize_frequency(value)
        if field in SERIES_CODES and snapshot.entity_kind == MetadataEntityKind.SERIES:
            normalize = SERIES_CODES[field]
            saved = getattr(snapshot.values, field)
            if saved and not normalize(saved):
                continue
            value = normalize(value) if isinstance(value, str) else None
        if _brand_choice(origins.get("publisher"), snapshot.values.publisher, field, value):
            continue
        if missing_metadata_value(value) or not eligible(snapshot, field, policies, source=source):
            continue
        prior = origins.get(field)
        if (
            field == "store_date"
            and source == "locg"
            and prior
            and prior.passive_release
            and prior.passive_release.match_kind == "locg_primary"
            and checked < prior.passive_release.fetched_at
        ):
            continue
        values[field] = value
        origins[field] = FieldOrigin(
            field=field,
            domain=field_domain(snapshot.entity_kind, field),
            observed_at=checked,
            provider_managed=True,
            copied_from=source,
            story_title_fallback=story_title_fallback,
        )
    return MetadataSnapshot.model_validate(
        {**snapshot.model_dump(), "values": values, "origins": tuple(origins.values())}
    )


def fill_issue_title(
    snapshot: MetadataSnapshot,
    profiles: Sequence[ProviderIssueRead],
    policies: Sequence[SourcePolicyRead],
    *,
    locg_title: str | None = None,
    locg_checked: datetime | None = None,
    inferred: Inferences = frozenset(),
) -> MetadataSnapshot:
    """Only fill a gap after all explicit issue title candidates have been considered."""
    if not eligible(snapshot, "title"):
        return snapshot
    inferred = inferred | reported_inferences(profiles)
    choices: dict[PrioritySource, str] = {
        profile.source: title
        for profile in profiles
        if profile.indexed_contents and (title := profile_story_title(profile, inferred))
    }
    if locg_title:
        choices["locg"] = locg_title
    if not choices:
        return snapshot
    priority = FieldPriority(policies)
    domain = field_domain(snapshot.entity_kind, "title")
    source = min(choices, key=lambda s: priority.rank(s, domain))
    checked = locg_checked if source == "locg" else None
    return supplement(
        snapshot,
        {"title": choices[source]},
        checked or datetime.now(UTC),
        source=source,
        story_title_fallback=True,
    )


def _identity_map(
    identities: Sequence[ExternalIdentityRef], kind: MetadataEntityKind
) -> dict[str, ExternalIdentityRef]:
    result: dict[str, ExternalIdentityRef] = {}
    for identity in identities:
        if identity.entity_kind is not kind or (
            identity.namespace in result and result[identity.namespace] != identity
        ):
            raise MetadataAssemblyError("Exact identities disagree. Review the match.")
        result[identity.namespace] = identity
    return result


def _candidate_values(
    kind: MetadataEntityKind,
    candidate: MetadataCandidate,
    diagnostics: set[str],
    fields: frozenset[str] | None,
    publishers: PublisherNames,
) -> MetadataValues:
    expected = {
        MetadataEntityKind.SERIES: ProviderSeriesRead,
        MetadataEntityKind.ISSUE: ProviderIssueRead,
        MetadataEntityKind.STORY_ARC: ProviderStoryArcRead,
    }[kind]
    if not isinstance(candidate, expected):
        raise MetadataAssemblyError("Metadata belongs to a different entity kind.")
    values = {
        key: value
        for key, value in candidate.model_dump().items()
        if key in MetadataValues.model_fields and key not in PUBLICATION_FIELDS
    }
    if isinstance(candidate, ProviderIssueRead):
        values["cover_date"] = candidate.confirmed_cover_date
    if isinstance(candidate, ProviderIssueRead):
        # A provider placeholder is not a rating. Keep the raw offer for comparison.
        values["content_rating"] = (
            None
            if not candidate.content_rating
            or candidate.content_rating.casefold() == "unknown"
            or candidate.source not in RATING_SOURCES
            else ContentRating(label=candidate.content_rating)
        )
    if isinstance(candidate, ProviderIssueRead) and candidate.publication_frequency:
        values["publication_frequency"] = normalize_frequency(candidate.publication_frequency)
    if fields and isinstance(candidate, (ProviderSeriesRead, ProviderIssueRead)):
        values.update(publication_values(candidate, fields))
    if isinstance(candidate, (ProviderSeriesRead, ProviderStoryArcRead)) and candidate.publisher:
        parent, implied = publishers.split(candidate.publisher)
        values["publisher"] = parent
        if isinstance(candidate, ProviderSeriesRead) and (fields is None or "imprint" in fields):
            if fields is None:
                values.update(publication_values(candidate, frozenset({"imprint"})))
            imprint = values.get("imprint") or implied
            if isinstance(imprint, str):
                values["imprint"] = publishers.imprint(parent, imprint)
    # List choices are opt-in. Ordinary refresh, add and link must not pick a cast.
    if isinstance(candidate, ProviderIssueRead) and fields:
        for key in APPEARANCE_FIELDS:
            names = candidate.list_choices.get(key)
            if (
                key not in fields
                or not names
                or not selectable_labels(
                    names,
                    places_or_teams=key in ("teams", "locations"),
                )
            ):
                continue
            ids = candidate.resource_ids.get(key, ())
            known = [identifier for identifier in ids if identifier]
            if ids and (len(ids) != len(names) or not known or len(known) != len(set(known))):
                continue
            values[key] = names
        if "universes" in fields:
            values["universes"] = candidate.universe_choices
    if isinstance(candidate, ProviderSeriesRead):
        values["language"] = language_code(candidate.language)
        try:
            MetadataValues(issue_count=candidate.issue_count)
        except ValidationError:
            # Summary counts are advisory; retain the raw provider row as evidence.
            values["issue_count"] = None
            diagnostics.add(f"{candidate.source.value}:invalid_advisory_issue_count")
    if candidate.image_url and (
        candidate.source in {MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2}
        or not allowed_artwork_url(candidate.image_url)
    ):
        values["image_url"] = None
        diagnostics.add(f"{candidate.source.value}:invalid_artwork_url")
    return MetadataValues.model_validate(values)


def note_locg_offers(
    offers: dict[str, dict[str, int]],
    kind: MetadataEntityKind,
    values: dict[str, object],
    policies: Sequence[SourcePolicyRead],
) -> None:
    """LOCG enters the cascade separately, after registered adapters."""
    priority = FieldPriority(policies)
    for field, value in values.items():
        if field in MetadataValues.model_fields and not missing_metadata_value(value):
            offers.setdefault(field, {})["locg"] = priority.rank("locg", field_domain(kind, field))[
                0
            ]


def assemble_metadata(
    kind: MetadataEntityKind,
    identities: Sequence[ExternalIdentityRef],
    candidates: Sequence[MetadataCandidate],
    policies: Sequence[SourcePolicyRead],
    *,
    now: datetime,
    current: MetadataValues | None = None,
    previous: MetadataSnapshot | None = None,
    overrides: frozenset[str] = frozenset(),
    replace_managed: bool = False,
    parent_identities: Sequence[ExternalIdentityRef] = (),
    verified_edition_parent: bool = False,
    fields: frozenset[str] | None = None,
    archive: ArchiveMetadataReconciliation | None = None,
    publisher_names: PublisherNames | None = None,
    offers: dict[str, dict[str, int]] | None = None,
) -> MetadataSnapshot:
    """Apply authority only after identity agreement; never attach observed crosswalks.

    Unknown existing values are local, not implicitly provider-managed. A changed
    or cleared value relative to the last snapshot becomes a durable override.
    Callers own proof of the supplied identities, independent file-to-target and
    issue-to-parent matching for archive input, and persistence of the result.
    Archive input supplies local values, never proof of those bindings or write
    permission. Writers must still preserve unsupported XML and validate output.
    """
    publisher_names = publisher_names or PublisherNames()
    if now.tzinfo is None or now.utcoffset() is None:
        raise MetadataAssemblyError("Assembly requires an aware observation timestamp.")
    now = now.astimezone(UTC)
    if (overrides | (fields or frozenset())) - MetadataValues.model_fields.keys():
        raise MetadataAssemblyError("Unknown metadata override field.")
    verified = _identity_map(identities, kind)
    parents = _identity_map(parent_identities, MetadataEntityKind.SERIES)
    if previous is not None and (
        previous.entity_kind is not kind or not set(previous.identities) <= set(identities)
    ):
        raise MetadataAssemblyError("The previous snapshot belongs to different identities.")
    priority = FieldPriority(policies)
    policy = priority.registered
    current = current or (previous.values if previous else MetadataValues())
    diagnostics = {
        item
        for item in (previous.diagnostics if previous else ())
        if item.startswith("archive:") and archive is None
    }
    evidence = _identity_map(previous.observed_identities if previous else (), kind)
    for namespace, identity in verified.items():
        if namespace in evidence and evidence[namespace] != identity:
            if kind is not MetadataEntityKind.ISSUE:
                raise MetadataAssemblyError("Exact identities disagree. Review the match.")
            # A later verified issue link supersedes an old hint, never a current
            # archive ID or provider claim. Both are checked against this map below.
            diagnostics.add(f"{namespace}:superseded_issue_observation")
        evidence[namespace] = identity
    normalized: dict[MetadataSource, tuple[MetadataCandidate, MetadataValues]] = {}
    designations: set[str] = set()
    archive_values = _archive_values(
        archive, kind, evidence, verified, parents, current, diagnostics, designations
    )
    for candidate in candidates:
        source = candidate.source
        native = ExternalIdentityRef(source.identity_namespace, kind, candidate.external_id)
        if (
            candidate.identity_namespace is not native.namespace
            or candidate.external_id != native.external_id
            or verified.get(native.namespace) != native
        ):
            raise MetadataAssemblyError("Metadata requires a verified exact identity.")
        if source not in policy or not policy[source].enabled or source in normalized:
            raise MetadataAssemblyError("Metadata requires one enabled policy per source.")
        for claim in candidate.cross_identities:
            if claim.entity_kind is not kind or (
                claim.namespace in evidence and evidence[claim.namespace] != claim
            ):
                raise MetadataAssemblyError("Exact identities disagree. Review the match.")
            evidence[claim.namespace] = claim
        if isinstance(candidate, ProviderIssueRead):
            parent = ExternalIdentityRef(
                source.identity_namespace, MetadataEntityKind.SERIES, candidate.series_external_id
            )
            if parents.get(parent.namespace) != parent:
                raise MetadataAssemblyError("Issue metadata requires independent parent proof.")
            try:
                _, designation = parse_issue_number_text(candidate.issue_number_text)
            except ValueError as exc:
                raise MetadataAssemblyError("Unsupported issue designation.") from exc
            designations.add(designation.casefold())
        normalized[source] = (
            candidate,
            _candidate_values(kind, candidate, diagnostics, fields, publisher_names),
        )
    if len(designations) > 1:
        raise MetadataAssemblyError("Issue designations disagree. Review the issue match.")

    # Record only normalized, identity-checked offers. Presence is not acceptance.
    if offers is not None:
        offers.clear()
        for source, (_, incoming) in normalized.items():
            for field in incoming.model_fields_set:
                if not missing_metadata_value(getattr(incoming, field)):
                    offers.setdefault(field, {})[source.value] = priority.rank(
                        source, field_domain(kind, field)
                    )[0]

    if current.image_url and not allowed_artwork_url(current.image_url):
        raise MetadataAssemblyError("Existing artwork requires a supported public provider URL.")
    origins = {item.field: item for item in previous.origins} if previous else {}
    imprint_origin = origins.get("imprint")
    publisher_origin = (
        origins.get("publisher")
        if previous and previous.values.publisher == current.publisher
        else None
    )
    normalized_pair = (
        kind is MetadataEntityKind.SERIES
        and previous is not None
        and imprint_origin is not None
        and imprint_origin.derivation == "normalization"
        and current.publisher == previous.values.publisher
        and current.imprint == previous.values.imprint
        and {IdentityNamespace.COMICVINE, IdentityNamespace.GCD}
        <= {ref.namespace for ref in previous.identities}
    )
    values = {field: getattr(current, field) for field in MetadataValues.model_fields}
    assembled: list[FieldOrigin] = []

    for field, existing in values.items():
        domain = field_domain(kind, field)
        prior = origins.get(field)
        edited = previous is not None and existing != getattr(previous.values, field)
        if kind is MetadataEntityKind.SERIES and field in SERIES_CODES:
            normalize = SERIES_CODES[field]
            code = normalize(existing)
            if code and previous and code == normalize(getattr(previous.values, field)):
                edited = False
            if (
                code
                and (fields is None or field in fields)
                and not (field in overrides or edited or (prior and prior.user_override))
            ):
                existing = values[field] = code
        if edited and field == "prices" and previous and current.prices and previous.values.prices:
            edited = not equivalent_prices(current.prices, previous.values.prices)
        protected = field in overrides or edited or (prior is not None and prior.user_override)
        chosen = prior or FieldOrigin(field=field, domain=domain, observed_at=now)
        if field == "alternative_number" and kind is MetadataEntityKind.ISSUE:
            # A pending choice, including a protected blank, is not a provider gap.
            legacy = origins.get("legacy_number")
            if current.legacy_number is not None or (legacy and legacy.user_override):
                if prior or existing is not None:
                    assembled.append(chosen)
                continue
        if (
            kind == MetadataEntityKind.SERIES
            and field in SERIES_CODES
            and existing
            and not SERIES_CODES[field](existing)
            and not protected
        ):
            assembled.append(chosen)
            continue
        if protected:
            # Keep an explicit source choice on refresh, not on out-of-editor changes.
            if edited or not (
                prior
                and prior.user_override
                and (
                    prior.copied_from
                    or prior.pinned_from
                    or prior.retained_cast
                    or prior.retained_world_source
                    or field == "community_rating"
                )
            ):
                chosen = FieldOrigin(
                    field=field, domain=domain, observed_at=now, user_override=True
                )
        elif (fields is None or field in fields) and not any(
            f"archive:{kind.value}:{field}:{reason}" in diagnostics
            for reason in ("disagreement", "current_disagreement")
        ):
            local_value = getattr(archive_values, field)
            if (
                field == "prices"
                and current.prices
                and archive_values.prices
                and equivalent_prices(current.prices, archive_values.prices)
            ):
                local_value = existing
            has_local_value = local_value is not None and (
                local_value == () or not missing_metadata_value(local_value)
            )
            if archive is not None and has_local_value:
                if missing_metadata_value(existing) and not (
                    prior is not None and prior.embedded_documents
                ):
                    values[field] = local_value
                    chosen = FieldOrigin(
                        field=field,
                        domain=domain,
                        observed_at=now,
                        embedded_documents=_archive_documents(archive, kind, field, local_value),
                    )
                elif existing != local_value:
                    diagnostics.add(f"archive:{kind.value}:{field}:current_disagreement")
            unchanged_managed = (
                prior is not None
                and (
                    prior.source is not None
                    or prior.derivation is not None
                    or prior.provider_managed
                )
                and existing == local_value
            )
            if chosen.embedded_documents or (has_local_value and not unchanged_managed):
                if not missing_metadata_value(values[field]) or chosen.embedded_documents:
                    assembled.append(chosen)
                continue
            for source in sorted(normalized, key=lambda source: priority.rank(source, domain)):
                candidate, incoming = normalized[source]
                value = getattr(incoming, field)
                if missing_metadata_value(value):
                    continue
                if kind is MetadataEntityKind.SERIES:
                    brand_choice = _brand_choice(publisher_origin, current.publisher, field, value)
                    # A confirmed publisher wins its priority slot without losing
                    # its evidence. A cover label is not a publisher candidate.
                    if brand_choice == "publisher":
                        break
                    if brand_choice == "brand":
                        continue
                    if (
                        field == "publisher"
                        and normalized_pair
                        and current.publisher
                        and current.imprint
                        and is_imprint_label(
                            publisher_names, current.publisher, current.imprint, value
                        )
                    ):
                        continue
                    if field in {"year_start_uncertain", "year_end_uncertain"}:
                        year = field.removesuffix("_uncertain")
                        if not values[year] or values[year] != getattr(incoming, year):
                            continue
                    if field == "imprint" and (
                        not values["publisher"]
                        or (
                            incoming.publisher
                            and not publisher_names.same(incoming.publisher, values["publisher"])
                        )
                    ):
                        continue
                # A matching provider summary is weaker evidence than the catalog itself.
                if (
                    field == "issue_count"
                    and prior is not None
                    and prior.derivation == "catalog"
                    and value == existing
                ):
                    break
                # A standalone book can inherit a parent's labels without owning
                # its series identity, including on a Metron-only refresh.
                parent_labels = (
                    verified_edition_parent
                    and kind is MetadataEntityKind.SERIES
                    and field in {"genres", "keywords"}
                )
                may_replace = replace_managed and priority.may_replace(
                    source, prior, locg_linked=IdentityNamespace.LOCG in verified or parent_labels
                )
                if missing_metadata_value(existing) or may_replace:
                    if isinstance(existing, ContentRating) and isinstance(value, ContentRating):
                        if existing.label == value.label:
                            value = existing
                        elif existing.normalized and not value.normalized:
                            # Never attach an old classification to new, ambiguous wording.
                            # Keep the accepted label and origin together pending review.
                            diagnostics.add(RATING_REVIEW)
                            break
                    values[field] = value
                    # Ordered lists have their own relational projections and need
                    # the same managed provenance as a provider choice in the editor.
                    managed_list = field in APPEARANCE_GROUP or field in {"keywords", "genres"}
                    chosen = FieldOrigin(
                        field=field,
                        domain=domain,
                        source=None if managed_list else source,
                        copied_from=source if managed_list else None,
                        provider_managed=managed_list,
                        resource_ids=candidate.resource_ids.get(field, ())
                        if isinstance(candidate, ProviderIssueRead) and field in APPEARANCE_GROUP
                        else (),
                        source_updated_at=candidate.source_updated_at,
                        observed_at=now,
                    )
                break
        if not missing_metadata_value(values[field]) or protected or prior is not None:
            assembled.append(chosen)
    return MetadataSnapshot(
        entity_kind=kind,
        primary_provider=previous.primary_provider
        if previous
        and any(
            i.namespace == previous.primary_provider and i in previous.identities
            for i in identities
        )
        else None,
        reference_pages=previous.reference_pages if previous else (),
        identities=tuple(
            sorted(set(identities), key=lambda item: (item.namespace, item.external_id))
        ),
        values=MetadataValues.model_validate(values),
        origins=tuple(assembled),
        observed_identities=tuple(
            sorted(
                set(evidence.values()) - set(identities),
                key=lambda item: (item.namespace, item.external_id),
            )
        ),
        diagnostics=tuple(sorted(diagnostics)),
    )


def _archive_values(
    archive: ArchiveMetadataReconciliation | None,
    kind: MetadataEntityKind,
    evidence: dict[str, ExternalIdentityRef],
    verified: dict[str, ExternalIdentityRef],
    parents: dict[str, ExternalIdentityRef],
    current: MetadataValues,
    diagnostics: set[str],
    designations: set[str],
) -> MetadataValues:
    if archive is None:
        return MetadataValues()
    if kind is MetadataEntityKind.STORY_ARC:
        raise MetadataAssemblyError("Issue archive metadata cannot assign a story arc.")
    if archive.identity_conflicts:
        raise MetadataAssemblyError("Exact identities disagree. Review the match.")
    if any(item.code != "unmapped_content" for item in archive.diagnostics):
        raise MetadataAssemblyError("Embedded metadata needs review before adoption.")
    for observation in archive.evidence:
        claim = observation.identity
        target = evidence if claim.entity_kind is kind else parents
        if claim.namespace in target and target[claim.namespace] != claim:
            saved = verified if claim.entity_kind is kind else parents
            if claim.namespace in saved:
                raise EmbeddedIdentityMismatchError(claim, saved[claim.namespace])
            raise MetadataAssemblyError("Exact identities disagree. Review the match.")
        if claim.entity_kind is kind:
            evidence[claim.namespace] = claim
    diagnostics.update(f"archive:{item.document}:{item.code}" for item in archive.diagnostics)
    diagnostics.update(
        f"archive:{item.entity}:{item.field}:disagreement" for item in archive.differences
    )
    if kind is MetadataEntityKind.ISSUE:
        if current.cover_date is not None:
            saved_date = current.cover_date
            if any(
                part is not None and part != saved
                for part, saved in zip(
                    archive.comicinfo.publication_date_parts,
                    (saved_date.year, saved_date.month, saved_date.day),
                    strict=True,
                )
            ):
                diagnostics.add("archive:issue:cover_date:current_disagreement")
        for values in (current, archive.comicinfo.issue, archive.metroninfo.issue):
            number = values.issue_number_text
            if number is not None:
                try:
                    _, designation = parse_issue_number_text(number)
                except ValueError as exc:
                    raise MetadataAssemblyError("Unsupported issue designation.") from exc
                designations.add(designation.casefold())
        return archive.issue
    if archive.series.language and not language_code(archive.series.language):
        # Keep the raw value for file review without promoting it to the library.
        diagnostics.add("archive:series:language:disagreement")
        return archive.series.model_copy(update={"language": None})
    return archive.series


def _archive_documents(
    archive: ArchiveMetadataReconciliation, kind: MetadataEntityKind, field: str, value: object
) -> tuple[EmbeddedDocument, ...]:
    sources: tuple[tuple[EmbeddedDocument, MetadataValues], ...] = (
        ("ComicInfo.xml", getattr(archive.comicinfo, kind.value)),
        ("MetronInfo.xml", getattr(archive.metroninfo, kind.value)),
    )
    return tuple(name for name, fields in sources if getattr(fields, field) == value)
