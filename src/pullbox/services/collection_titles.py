"""Keep a book's descriptive title separate from its individual stories."""

from dataclasses import replace
from xml.etree.ElementTree import Element

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.archive_metadata_fields import archive_issue_title
from pullbox.core.issue_title import meaningful_issue_title
from pullbox.schemas.metadata_snapshot import MAX_TITLE_LENGTH, MetadataSnapshot
from pullbox.services.archive_metadata_preservation import metron_simple_text, set_text
from pullbox.services.archive_metadata_reconciliation import ArchiveMetadataReconciliation
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState
from pullbox.services.publication_classification import import_publications


def _protected(entity: RefreshEntityState, name: str) -> bool:
    return name in entity.overrides or bool(
        entity.baseline
        and any(o.field == name and o.user_override for o in entity.baseline.origins)
    )


async def verified_collection(session: AsyncSession, metadata: SeriesRefreshState) -> bool:
    """Use current linked type observations, falling back to the series only if necessary."""
    issue = metadata.issues[0]
    records = (await import_publications(session, {issue.local_id})).get(issue.local_id, {})
    for scope, entity in (("issue", issue), ("series", metadata.series)):
        saved = entity.values.publication_type
        if saved != "collected_edition" and (saved or _protected(entity, "publication_type")):
            return False
        types = {
            facts["publication_type"]
            for key, facts in records.items()
            if key.endswith("_" + scope) and facts.get("publication_type")
        }
        if types:
            return types == {"collected_edition"}
    return False


def _descriptive(title: str | None) -> bool:
    # Use the search predicate, never its rewritten or prefix-stripped output.
    name = meaningful_issue_title(title)
    return bool(name and name.casefold() not in {"omnibus", "compendium", "[untitled]", "untitled"})


def with_collection_title(
    archive: ArchiveMetadataReconciliation, saved: RefreshEntityState, mi: Element
) -> ArchiveMetadataReconciliation:
    """Offer a plain MetronInfo book name as evidence only for a genuinely empty Title."""
    if (
        not archive.files.verified_collection
        or saved.values.title
        or _protected(saved, "title")
        or archive.comicinfo.issue.title
        or archive.metroninfo.issue.title
        or len(mi.findall("CollectionTitle")) != 1
    ):
        return archive
    try:
        title = metron_simple_text(mi, "CollectionTitle")
    except ValueError:
        return archive
    if (
        not title
        or len(title) > MAX_TITLE_LENGTH
        or not _descriptive(title)
        or (
            (saved.values.collection_title or _protected(saved, "collection_title"))
            and saved.values.collection_title != title
        )
    ):
        return archive
    metron = archive.metroninfo
    return replace(
        archive,
        metroninfo=replace(metron, issue=metron.issue.model_copy(update={"title": title})),
        issue=archive.issue.model_copy(update={"title": title}),
    )


def project_collection_title(
    mi: Element,
    issue: MetadataSnapshot,
    *,
    previous: MetadataSnapshot | None = None,
    comic_title: str | None = None,
) -> None:
    """Only rename an existing label when both documents still mirror the saved title."""
    title = archive_issue_title(issue.values.title)
    if not _descriptive(title) or issue.values.publication_type not in {None, "collected_edition"}:
        return
    legacy = issue.values.collection_title
    if legacy != title and (
        legacy or any(o.field == "collection_title" and o.user_override for o in issue.origins)
    ):
        return
    if mi.find("CollectionTitle") is not None:
        if (
            not previous
            or not comic_title
            or comic_title != archive_issue_title(previous.values.title)
            or len(mi.findall("CollectionTitle")) != 1
            or not any(o.field == "title" and o.user_override for o in issue.origins)
        ):
            return
        try:
            if metron_simple_text(mi, "CollectionTitle") != comic_title:
                return
        except ValueError:
            return
    set_text(mi, "CollectionTitle", title)


def refresh_book_titles(ci: Element, mi: Element, issue: MetadataSnapshot) -> None:
    title = archive_issue_title(issue.values.title)
    if not _descriptive(title) or (ci.find("Title") is not None and ci.findtext("Title") != title):
        return
    if ci.find("Title") is None:
        set_text(ci, "Title", title)
    project_collection_title(mi, issue)
