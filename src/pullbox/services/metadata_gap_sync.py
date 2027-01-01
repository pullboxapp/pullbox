"""Prove each direction of a gap against the original XML pair and the saved issue."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pullbox.core.archive_metadata_fields import COMICINFO_ROLES, comicinfo_credits, xml_credits
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.services.archive_metadata_preservation import preserved_roots
from pullbox.services.archive_series_metadata import verified_count_pair
from pullbox.services.issue_file_metadata_review import identified_comicinfo
from pullbox.services.managed_appearance_sync import provider_managed

if TYPE_CHECKING:
    from pullbox.schemas.issue_file_metadata import FileMetadataChange
    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.schemas.metadata_snapshot import MetadataSnapshot
    from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
    from pullbox.services.metadata_series_refresh_state import (
        RefreshEntityState,
        SeriesRefreshState,
    )

_SCALAR_PATHS = {
    "title": ("ComicInfo/Title[1]",),
    "description": ("ComicInfo/Summary[1]", "MetronInfo/Summary[1]"),
    "store_date": ("MetronInfo/StoreDate[1]",),
    "volume": ("MetronInfo/Series[1]/Volume[1]",),
}


def unclaimed_field(member: RefreshEntityState, key: str) -> bool:
    """A cleared, locked or previously sourced blank isn't an invitation to import."""
    previous = member.baseline
    return (
        getattr(member.values, key) is None
        and key not in member.overrides
        and (
            previous is None
            or (
                getattr(previous.values, key) is None
                and not any(o.field == key for o in previous.origins)
            )
        )
    )


def has_embedded_gap(member: RefreshEntityState, existing: set[str]) -> bool:
    return (
        ("MetronInfo/Prices[1]/Price[1]" in existing and unclaimed_field(member, "prices"))
        or (
            not existing.isdisjoint(_SCALAR_PATHS["description"])
            and unclaimed_field(member, "description")
        )
        or (
            unclaimed_field(member, "credits")
            and (
                any(f"ComicInfo/{tag}[1]" in existing for tag in COMICINFO_ROLES)
                or any(path.startswith("MetronInfo/Credits[") for path in existing)
            )
        )
    )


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


def embedded_gap_keys(
    state: SeriesRefreshState,
    archive: ArchiveMetadataReconciliation,
    issue: MetadataSnapshot,
    file_credits: tuple[MetadataCredit, ...],
) -> frozenset[str]:
    """Only original, agreeing documents can fill a genuinely empty issue field."""
    member = state.issues[0]
    if (
        issue.values == member.values
        or not verified_count_pair(state.series.identities, member.identities, archive)
        or not identified_comicinfo(state, archive, issue)
    ):
        return frozenset()
    keys = set()
    for key in ("prices", "description", "credits"):
        value = getattr(issue.values, key)
        if not value or value == getattr(member.values, key):
            continue
        if key == "credits" and file_credits:
            from pullbox.schemas.metadata_credits import parse_credits

            # verified_file_credits already checked the issue's independent registry,
            # including scope, exact role, competing profiles and the complete merge.
            if value != parse_credits((*(member.values.credits or ()), *file_credits)):
                return frozenset()
            keys.add(key)
            continue
        if not unclaimed_field(member, key):
            return frozenset()
        sources = {
            name: getattr(doc.issue, key)
            for name, doc in (
                ("ComicInfo.xml", archive.comicinfo),
                ("MetronInfo.xml", archive.metroninfo),
            )
            if getattr(doc.issue, key) is not None
        }
        origin = next((o for o in issue.origins if o.field == key), None)
        if (
            not sources
            or any(saved != value for saved in sources.values())
            or not origin
            or origin.user_override
            or origin.embedded_documents != tuple(sources)
            or (key == "prices" and tuple(sources) != ("MetronInfo.xml",))
        ):
            return frozenset()
        keys.add(key)
    if "credits" in keys:
        credits = issue.values.credits or ()
        if (
            archive.files.legacy_artist_projection
            or any(not c.role or "," in c.name for c in credits)
            or len({c.name.casefold() for c in credits}) != len(credits)
        ):
            return frozenset()
    expected = member.values.model_copy(update={key: getattr(issue.values, key) for key in keys})
    return frozenset(keys) if expected == issue.values else frozenset()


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
    incoming: frozenset[str],
) -> frozenset[str]:
    """Compare full projected values, never the first 500 characters in the preview."""
    parent, member = state.series, state.issues[0]
    if not incoming and (issue.values != member.values or not identified_gap_pair(state, archive)):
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
    if incoming:
        primary = archive.metroninfo.metron.primary_source if archive.metroninfo.metron else None
        for ref in parent.identities:
            if (
                ref.namespace == primary
                and added.get("MetronInfo/Series[1]/@id") == ref.external_id
            ):
                fields.add("MetronInfo/Series[1]/@id")
        count = parent.values.issue_count
        if (
            count
            and parent.baseline
            and count == parent.baseline.values.issue_count == archive.comicinfo.series.issue_count
            and "issue_count" not in parent.overrides
            and any(
                o.field == "issue_count"
                and not o.user_override
                and (
                    o.derivation == "catalog"
                    or provider_managed(parent.baseline, parent, "issue_count")
                )
                for o in parent.baseline.origins
            )
            and added.get("MetronInfo/Series[1]/IssueCount[1]") == str(count)
        ):
            fields.add("MetronInfo/Series[1]/IssueCount[1]")
        if (
            parent.baseline
            and "sort_title" not in parent.overrides
            and not any(
                o.field == "sort_title" and o.user_override for o in parent.baseline.origins
            )
            and parent.values.sort_title
            == parent.baseline.values.sort_title
            == parent.values.title
            == archive.metroninfo.series.title
            == added.get("MetronInfo/Series[1]/SortName[1]")
        ):
            fields.add("MetronInfo/Series[1]/SortName[1]")
        if (
            member.values.title
            and member.baseline
            and "title" not in member.overrides
            and unclaimed_field(member, "story_titles")
            and mi.find("Stories") is None
            and member.values.title
            == member.baseline.values.title
            == archive.comicinfo.issue.title
            == added.get("MetronInfo/Stories[1]/Story[1]")
        ):
            fields.add("MetronInfo/Stories[1]/Story[1]")
        if "description" in incoming and issue.values.description:
            for path in _SCALAR_PATHS["description"]:
                if added.get(path) == issue.values.description:
                    fields.add(path)
        if "credits" in incoming and issue.values.credits:
            billing = _credit_fields(issue.values.credits)
            # Do not rewrite or extend an existing billing line, even when IDs agree.
            for path, value in billing.items():
                if added.get(path) == value and (
                    path.startswith("ComicInfo/") or mi.find("Credits") is None
                ):
                    fields.add(path)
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
        (fields or incoming)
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
