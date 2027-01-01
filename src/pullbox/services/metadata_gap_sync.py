"""Proof for one-way fills from accepted library values into an existing XML pair."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pullbox.core.archive_metadata_fields import COMICINFO_ROLES, comicinfo_credits, xml_credits
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.services.archive_metadata_preservation import preserved_roots
from pullbox.services.archive_series_metadata import verified_count_pair
from pullbox.services.managed_appearance_sync import provider_managed

if TYPE_CHECKING:
    from pullbox.schemas.issue_file_metadata import FileMetadataChange
    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot
    from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
    from pullbox.services.metadata_series_refresh_state import SeriesRefreshState

_SCALAR_PATHS = {
    "title": ("ComicInfo/Title[1]",),
    "description": ("ComicInfo/Summary[1]", "MetronInfo/Summary[1]"),
    "store_date": ("MetronInfo/StoreDate[1]",),
    "volume": ("MetronInfo/Series[1]/Volume[1]",),
}


def has_library_gap(state: SeriesRefreshState, existing: set[str]) -> bool:
    """A full series refresh needs issue review for missing provider-backed fields."""
    member = state.issues[0]
    for key, paths in _SCALAR_PATHS.items():
        owner = state.series if key == "volume" else member
        if (
            existing.isdisjoint(paths)
            and owner.baseline
            and provider_managed(owner.baseline, owner, key)
        ):
            return True
    return bool(
        member.baseline
        and provider_managed(member.baseline, member, "credits")
        and not any(f"ComicInfo/{tag}[1]" in existing for tag in COMICINFO_ROLES)
        and not any(path.startswith("MetronInfo/Credits[") for path in existing)
    )


def identified_gap_pair(state: SeriesRefreshState, archive: ArchiveMetadataReconciliation) -> bool:
    parent, member = state.series, state.issues[0]
    ci, mi = archive.comicinfo, archive.metroninfo
    if (
        not parent.values.title
        or not member.values.issue_number_text
        or not ci.evidence
        or not verified_count_pair(parent.identities, member.identities, archive)
        or any(
            doc.issue.issue_number_text != member.values.issue_number_text
            or doc.series.title != parent.values.title
            for doc in (ci, mi)
        )
    ):
        return False
    # ComicInfo may have only a volume marker. The original MetronInfo must
    # itself identify both issue and parent, before any new IDs are added.
    embedded = {item.identity for item in mi.evidence}
    return any(
        ref in embedded and series in embedded and ref.namespace == series.namespace
        for ref in member.identities
        for series in parent.identities
    )


def _credit_fields(credits: tuple[MetadataCredit, ...]) -> dict[str, str]:
    expected = {}
    visible = comicinfo_credits(credits)
    for tag, role in COMICINFO_ROLES.items():
        names = [c.name for c in visible if role in c.role.split(", ")]
        if names:
            expected[f"ComicInfo/{tag}[1]"] = ", ".join(names)
    for index, credit in enumerate(xml_credits(credits), 1):
        path = f"MetronInfo/Credits[1]/Credit[{index}]"
        expected[path + "/Creator[1]"] = credit.name
        if credit.role:
            for n, role in enumerate(credit.role.split(", "), 1):
                expected[f"{path}/Roles[1]/Role[{n}]"] = role.title()
    return expected


def library_gap_fields(
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    series: MetadataSnapshot,
    issue: MetadataSnapshot,
    changes: list[FileMetadataChange],
    outputs: dict[str, dict[str, str]],
) -> frozenset[str]:
    """Compare full projected values, never the first 500 characters in the preview."""
    parent, member = state.series, state.issues[0]
    if issue.values != member.values or not identified_gap_pair(state, archive):
        return frozenset()
    added = {c.field: outputs[c.document][c.field] for c in changes if c.before is None and c.after}
    fields: set[str] = set()
    for key, paths in _SCALAR_PATHS.items():
        owner = parent if key == "volume" else member
        if not owner.baseline or not provider_managed(owner.baseline, owner, key):
            continue
        if key == "volume" and series.values.volume != parent.values.volume:
            continue
        expected = str(getattr(owner.values, key)).strip()
        if expected and all(added.get(path) == expected for path in paths):
            fields.update(paths)

    ci, mi = preserved_roots(archive.files)
    credits = member.values.credits
    if (
        credits
        and member.baseline
        and provider_managed(member.baseline, member, "credits")
        and not archive.files.legacy_artist_projection
        and archive.comicinfo.issue.credits is None
        and archive.metroninfo.issue.credits is None
        and all(ci.find(tag) is None for tag in COMICINFO_ROLES)
        and mi.find("Credits") is None
    ):
        billing = _credit_fields(credits)
        if billing.items() <= added.items():
            fields.update(billing)

    notes = ci.findtext("Notes")
    marker = "ComicInfo/Notes[1]"
    if (
        fields
        and notes
        and member.comicvine_id
        and any(
            ref.namespace == IdentityNamespace.COMICVINE
            and ref.external_id == str(member.comicvine_id)
            for ref in member.identities
        )
        and outputs["ComicInfo.xml"].get(marker) == f"{notes} [cv_issue_id:{member.comicvine_id}]"
    ):
        fields.add(marker)
    return frozenset(fields)
