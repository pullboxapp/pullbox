"""Cover catalog and per-file decisions are independent, even for the same issue."""

from collections import defaultdict
from dataclasses import asdict
from itertools import batched
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, IssueVariant, IssueVariantSource, LibraryFile, LibraryFileVariant
from pullbox.models.issue import IssueStatus
from pullbox.models.issue_variant import (
    IssueVariantIdentifier as Code,
)
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.services.file_variants import catalog_states
from pullbox.services.variant_catalog import catalog
from pullbox.services.variant_confidence import assess_identifiers
from pullbox.services.variant_presentation import cover_credits

type Cover = dict[str, Any]


def _details(variant: IssueVariant) -> Cover:
    return {
        key: getattr(variant, key)
        for key in (
            "name",
            "designation",
            "category",
            "printing",
            "is_reprint",
            "ratio",
            "finish",
            "treatment",
        )
        if getattr(variant, key) is not None
    }


async def _cover_evidence(
    session: AsyncSession, sources: dict[int, tuple[int, int]], exported: dict[int, Cover]
) -> None:
    codes: dict[int, list[tuple[int, Code]]] = defaultdict(list)
    for batch in batched((sid for sid, (_, vid) in sources.items() if vid in exported), 400):
        for code in await session.scalars(select(Code).where(Code.source_id.in_(batch))):
            iid, vid = sources[code.source_id]
            codes[iid].append((vid, code))
    billing = await cover_credits(session, list(exported), approved_sources=sources.keys())
    for vid, credits in billing.items():
        exported[vid]["credits"] = [asdict(credit) for credit in credits]
    for observations in codes.values():
        for vid, identifiers in assess_identifiers(observations).items():
            exported[vid]["identifiers"] = [asdict(code) for code in identifiers]


async def cover_rows(
    session: AsyncSession,
    ids: set[int],
    files: list[LibraryFile],
    *,
    include_variants: bool,
    include_registry: bool = False,
) -> tuple[dict[int, list[Cover]], dict[int, Cover]]:
    choices: dict[int, Cover] = {}
    variants: dict[int, list[Cover]] = defaultdict(list)
    by_owner: dict[int, list[LibraryFile]] = defaultdict(list)
    for file in files:
        if (iid := file.issue_id or file.copy_issue_id) is not None:
            by_owner[iid].append(file)
            choices[file.id] = {"status": "unidentified"}
    decisions: dict[int, LibraryFileVariant] = {}
    for fids in batched(choices, 400):
        for decision in await session.scalars(
            select(LibraryFileVariant).where(LibraryFileVariant.library_file_id.in_(fids))
        ):
            decisions[decision.library_file_id] = decision
    chosen = {iid for iid, owned in by_owner.items() if any(f.id in decisions for f in owned)}
    for batch in batched(ids if include_variants else chosen, 400):
        owners = set()
        if chosen.intersection(batch):
            # Match the cover editor's ownership guard, including when only
            # additional copies are selected by the current scope.
            owners = set(
                await session.scalars(
                    select(Issue.id)
                    .join(LibraryFile, LibraryFile.issue_id == Issue.id)
                    .where(Issue.id.in_(batch), Issue.status == IssueStatus.OWNED)
                    .group_by(Issue.id)
                    .having(func.count() == 1)
                )
            )
        groups = await catalog(session, None, issue_ids=batch)
        registry: dict[int, dict[int, IssueVariant]] = defaultdict(dict)
        members: dict[int, set[int]] = defaultdict(set)
        bases: dict[int, list[Cover]] = defaultdict(list)
        sources: dict[int, tuple[int, int]] = {}
        exported: dict[int, Cover] = {}
        for variant, source, claim in await session.execute(
            select(IssueVariant, IssueVariantSource, IssueExternalIdentity)
            .outerjoin(IssueVariantSource, IssueVariantSource.variant_id == IssueVariant.id)
            .outerjoin(
                IssueExternalIdentity, IssueExternalIdentity.id == IssueVariantSource.identity_id
            )
            .where(IssueVariant.issue_id.in_(batch))
            .order_by(IssueVariant.id, IssueExternalIdentity.identity_namespace)
        ):
            registry[variant.issue_id][variant.id] = variant
            if source and source.listing_id is not None:
                members[variant.id].add(source.listing_id)
                sources[source.id] = (variant.issue_id, variant.id)
            if (
                source
                and claim
                and claim.issue_id == variant.issue_id
                and claim.verification_state == IdentityVerificationState.VERIFIED
            ):
                sources[source.id] = (variant.issue_id, variant.id)
                bases[variant.id].append(
                    {"provider": claim.identity_namespace.value, "external_id": claim.external_id}
                )
        for iid in batch:
            owned = by_owner[iid] if iid in owners and iid in chosen else []
            known = registry[iid]
            matched, states = catalog_states(owned, decisions, known, members, groups.get(iid, []))
            for fid, state in states.items():
                choice: Cover = {"status": state.view.status}
                if state.view.variant_id is not None:
                    choice.update(_details(known[state.view.variant_id]))
                choices[fid] = choice
            if not include_variants:
                continue
            for v in sorted(
                known.values(), key=lambda v: (v.variant_key != "primary", v.name.casefold(), v.id)
            ):
                if v.variant_key == "primary":
                    providers = bases[v.id]
                    if not providers and not matched:
                        continue
                elif group := matched.get(v.id):
                    # GCD Local and API are two observations of one provider ID.
                    refs = {(row.provider, row.external_id) for row in group.rows}
                    providers = [
                        {"provider": name, "external_id": external}
                        for name, external in sorted(refs, key=lambda ref: (ref[0], ref[1] or ""))
                    ]
                else:
                    continue
                exported[v.id] = {
                    **_details(v),
                    "providers": providers,
                    "credits": [],
                    "identifiers": [],
                }
                if include_registry:
                    current = matched.get(v.id)
                    exported[v.id].update(
                        id=v.id,
                        primary=v.variant_key == "primary",
                        listings=[
                            {
                                "provider": row.provider,
                                "source": row.source,
                                "external_id": row.external_id,
                                "name": row.name,
                                "designation": row.designation,
                                "has_image_reference": bool(row.image_url),
                            }
                            for row in (current.rows if current else ())
                        ],
                    )
                variants[iid].append(exported[v.id])
        if exported:
            await _cover_evidence(session, sources, exported)
    return variants, choices
