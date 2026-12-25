"""Optional local catalog hints for hard-to-index issue numbers, never identity evidence."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.services.catalog.contract import CatalogError
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.metadata_baselines import verified_baseline_identities
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_sources import read_source_policies

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.providers.base import IssueMetadata

_EVENT = re.compile(r'\bpart of [^"\n]{0,60}"([a-z][a-z ]{1,32})" month\b', re.I)
_PARTNER = re.compile(
    r"\bco-published by [^&\n]{1,60}&\s+([a-z][a-z ]{1,32})(?=\s*\(|[.;]|$)", re.I
)


def _same_number(expected: str, value: float | str | None) -> bool:
    if value is None:
        return False
    try:
        return normalize_issue_number_text(value) == expected
    except ValueError:
        return False


def catalog_terms(
    expected: str,
    cv_number: float | str | None,
    title: str | None,
    gcd_number: str | None,
    notes: str | None,
) -> tuple[str, ...]:
    """Only public labels, never a raw notes field or a library override."""
    terms = []
    if (
        notes
        and _same_number(expected, gcd_number)
        and (match := _EVENT.search(notes) or _PARTNER.search(notes))
    ):
        terms.append(match[1].strip())
    if (
        title
        and _same_number(expected, cv_number)
        and re.fullmatch(r"[\w &'?.,!:()-]{2,96}", title)
    ):
        terms.append(title.strip())
    return tuple(terms)


async def verified_terms(
    session: AsyncSession, numbers: dict[int, str]
) -> dict[int, tuple[str, ...]]:
    claims = await verified_baseline_identities(session, MetadataEntityKind.ISSUE, list(numbers))
    links: dict[IdentityNamespace, dict[int, str]] = {}
    for iid, refs in claims.items():
        for namespace in (IdentityNamespace.COMICVINE, IdentityNamespace.GCD):
            ids = [r.external_id for r in refs if r.namespace == namespace]
            if len(ids) == 1 and re.fullmatch(r"[1-9][0-9]{0,17}", ids[0]):
                links.setdefault(namespace, {})[iid] = ids[0]
    if not links:
        return {}
    cv = links.get(IdentityNamespace.COMICVINE, {})
    gcd = links.get(IdentityNamespace.GCD, {})
    titles: dict[str, IssueMetadata] = {}
    labels: dict[str, tuple[str, str]] = {}
    for policy in await read_source_policies(session):
        if not policy.enabled or policy.configuration_status:
            continue
        try:
            if cv and policy.source == MetadataSource.COMICVINE_LOCAL:
                reader = get_catalog_reader()
                if reader.available:
                    titles = await reader.issue_batch([int(x) for x in cv.values()])
            if gcd and policy.source == MetadataSource.GCD_LOCAL:
                snapshot = await active_snapshot(session)
                if snapshot and snapshot.path == policy.settings.database_path:
                    labels = await GcdLocalSource(snapshot).issue_search_labels(
                        [int(x) for x in gcd.values()]
                    )
        except (CatalogError, MetadataSourceError, OSError, ValueError):
            continue
    result = {}
    for iid, number in numbers.items():
        issue = titles.get(cv.get(iid, ""))
        label = labels.get(gcd.get(iid, ""))
        result[iid] = catalog_terms(
            number,
            (issue.issue_number_text or issue.issue_number) if issue else None,
            issue.title if issue else None,
            label[0] if label else None,
            label[1] if label else None,
        )
    return result
