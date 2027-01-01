"""Prove ownership of a previously published list before replacing it on refresh."""

from collections import Counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata import ArchiveMetadataFiles
from pullbox.core.featured_names import APPEARANCE_GROUP
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models import LibraryFile
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.schemas.metadata_labels import LABEL_XML_PATHS, MANAGED_LIST_FIELDS, METRON_TITLE_LISTS
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.archive_metadata_preservation import (
    embedded_labels,
    embedded_metron_titles,
    embedded_universes,
    preserved_roots,
)
from pullbox.services.archive_metadata_publication import (
    ArchivePublicationError,
    ArchivePublicationPlan,
    _digest,
    _file_work,
    _receipt,
)
from pullbox.services.metadata_series_refresh_state import RefreshEntityState


def provider_managed(snapshot: MetadataSnapshot, state: RefreshEntityState, key: str) -> bool:
    value = getattr(snapshot.values, key)
    if not value or key in state.overrides or value != getattr(state.values, key):
        return False
    origin = next((o for o in snapshot.origins if o.field == key), None)
    if not origin or origin.user_override:
        return False
    if origin.managed_source:
        provider = origin.managed_source.identity_namespace
    elif origin.provider_managed and origin.copied_from == "locg" and key != "universes":
        provider = IdentityNamespace.LOCG
    else:
        return False
    return any(ref.namespace == provider and ref in state.identities for ref in snapshot.identities)


async def last_managed_write(
    session: AsyncSession, target: ArchiveMetadataTarget
) -> ArchivePublicationPlan | None:
    """Match the finalized receipt to this issue and file. Callers verify the actual digest."""
    binding = target.binding
    row = (
        await session.execute(
            select(ArchiveMetadataPublication, LibraryFile.file_hash)
            .join(LibraryFile, LibraryFile.id == ArchiveMetadataPublication.library_file_id)
            .where(
                LibraryFile.id == binding.library_file_id,
                ArchiveMetadataPublication.state == PublicationState.FINALIZED,
            )
            .order_by(ArchiveMetadataPublication.id.desc())
            .limit(1)
        )
    ).first()
    if not row:
        return None
    try:
        plan = _receipt(row[0]).plan
    except ArchivePublicationError:
        return None
    previous = plan.target.binding
    member = binding.metadata.issues[0]
    if (
        plan.output_digest != row[1]
        or plan.identity_only
        or plan.unlink is not None
        or plan.target.path != target.path
        or previous.library_file_id != binding.library_file_id
        or previous.library_root_id != binding.library_root_id
        or previous.metadata.series.local_id != binding.metadata.series.local_id
        or len(previous.metadata.issues) != 1
        or previous.metadata.issues[0].local_id != member.local_id
        or plan.issue.values.issue_number_text != member.values.issue_number_text
        or not set(plan.series.identities) <= set(binding.metadata.series.identities)
        or not set(plan.issue.identities) <= set(member.identities)
    ):
        return None
    return plan


def _eligible(
    previous: ArchivePublicationPlan, target: ArchiveMetadataTarget, fields: frozenset[str]
) -> frozenset[str]:
    old = previous.target.binding.metadata.issues[0]
    current = target.binding.metadata.issues[0]
    return frozenset(
        key
        for key in MANAGED_LIST_FIELDS
        if key in fields
        and (previous.propagation_fields is None or key in previous.propagation_fields)
        and current.baseline
        and provider_managed(previous.issue, old, key)
        and provider_managed(current.baseline, current, key)
        and getattr(previous.issue.values, key) != getattr(current.values, key)
    )


def same_links(previous: ArchivePublicationPlan, target: ArchiveMetadataTarget) -> bool:
    prior = previous.target.binding.metadata
    current = target.binding.metadata
    old, member = prior.issues[0], current.issues[0]
    return (
        not previous.unlink
        and not previous.identity_only
        and prior.series.claims == current.series.claims
        and prior.series.event_id == current.series.event_id
        and old.claims == member.claims
        and old.event_id == member.event_id
    )


def prior_link_additions(
    previous: ArchivePublicationPlan, target: ArchiveMetadataTarget, fields: frozenset[str]
) -> frozenset[str]:
    """A missing XML ID is not a new link if the verified write saw the same claims."""
    if not same_links(previous, target):
        return frozenset()
    old = previous.target.binding.metadata.issues[0]
    member = target.binding.metadata.issues[0]

    # Callers already proved the original XML and digest. A reorder is harmless,
    # but losing a member, universe designation or exact library role is not.
    before, after = previous.issue.values, member.values
    retained = {
        key
        for key in APPEARANCE_GROUP
        if key in fields and Counter(getattr(before, key)) <= Counter(getattr(after, key))
    }
    if (
        "credits" in fields
        and provider_managed(previous.issue, old, "credits")
        and member.baseline
        and provider_managed(member.baseline, member, "credits")
    ):
        from pullbox.services.issue_file_metadata_review import _billing

        if _billing(before.credits) <= _billing(after.credits):
            retained.add("credits")
    return frozenset(retained)


def _matches_original(
    files: ArchiveMetadataFiles, previous: MetadataSnapshot, fields: frozenset[str]
) -> frozenset[str]:
    ci, mi = preserved_roots(files)
    verified = set()
    for key in fields:
        tag = "Stories" if key == "story_titles" else key.capitalize()
        parent = mi.find(tag)
        # An embedded resource ID or annotation can carry information absent from the roster.
        if parent is None or any(node.attrib for node in parent.iter()):
            continue
        if key == "story_titles":
            try:
                if (
                    embedded_metron_titles(mi, METRON_TITLE_LISTS[key])
                    == previous.values.story_titles
                ):
                    verified.add(key)
            except ValueError:
                continue
        elif key == "universes":
            try:
                if embedded_universes(mi) == previous.values.universes:
                    verified.add(key)
            except ValueError:
                continue
        else:
            left, right = LABEL_XML_PATHS[key]
            if (
                embedded_labels(ci, left)
                == embedded_labels(mi, right)
                == getattr(previous.values, key)
            ):
                verified.add(key)
    return frozenset(verified)


async def verified_replacements(
    session: AsyncSession,
    target: ArchiveMetadataTarget,
    files: ArchiveMetadataFiles,
    fields: frozenset[str],
) -> tuple[frozenset[str], ArchivePublicationPlan | None]:
    previous = await last_managed_write(session, target)
    await session.commit()
    if previous is None or not (eligible := _eligible(previous, target, fields)):
        return frozenset(), None
    verified = await _file_work(lambda _: _matches_original(files, previous.issue, eligible))
    if (
        verified
        and await _file_work(lambda stop: _digest(target.path, target.fingerprint, stop))
        == previous.output_digest
    ):
        return verified, previous
    return frozenset(), None


async def require_replacements(
    session: AsyncSession, plan: ArchivePublicationPlan, fields: frozenset[str]
) -> None:
    # The staged write hashed the source again. Do not read the archive under the write lock.
    previous = await last_managed_write(session, plan.target)
    if (
        previous is None
        or previous.output_digest != plan.source_digest
        or _eligible(previous, plan.target, fields) != fields
        or any(
            getattr(plan.issue.values, key)
            != getattr(plan.target.binding.metadata.issues[0].values, key)
            for key in fields
        )
    ):
        raise ArchivePublicationError("approval_changed")
