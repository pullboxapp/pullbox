"""Independent story evidence affects display counts, not provider or library records."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update

from pullbox.models import (
    ContentAppearance,
    CreatorCredit,
    IssueAppearance,
    IssueContent,
    LibraryCharacter,
)
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.creator import billing
from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import IndexedAppearance
from pullbox.services import character_issues, character_registry
from pullbox.services.creator_registry import index_credits
from pullbox.services.metadata_issue_contents import save_index
from tests.ui.test_creator_matches import credits


def entry(key, label, name, role, *, title=None, person="81"):
    return LocgContent(
        external_id=str(key),
        sequence_number=key,
        content_type=label,
        content_kind="story",
        title=title,
        title_inferred=False,
        page_count_uncertain=False,
        appearances=(
            IndexedAppearance(
                kind="characters",
                resource_external_id=person,
                external_id=person,
                name=name,
                role=role,
            ),
        ),
    )


def baseline(iid, names, *, manual=False, external=None):
    snapshot = MetadataSnapshot.model_validate(
        dict(
            entity_kind="issue",
            identities=[
                dict(namespace="locg", entity_kind="issue", external_id=external or str(iid))
            ],
            values=MetadataValues(characters=names),
            origins=(
                FieldOrigin(
                    field="characters",
                    domain="core",
                    copied_from="locg",
                    provider_managed=not manual,
                    user_override=manual,
                    observed_at=datetime.now(UTC),
                ),
            ),
        )
    )
    return IssueMetadataBaseline(issue_id=iid, revision=1, snapshot_json=snapshot.model_dump_json())


async def pair(db):
    await credits(db, 3, ("locg", "gcd"))
    await db.execute(delete(CreatorCredit))
    for iid in (1, 2, 3):
        for source, base, key in (("gcd_local", 50, 101), ("locg", 60, 201)):
            locg = source == "locg"
            title = ("Untitled" if locg else None) if iid == 1 else "The Mission"
            story = entry(
                key,
                "Story" if locg else "comic story",
                "Hero",
                "Main" if locg else "featured",
                title=title,
                person=str(base),
            )
            await save_index(db, iid, source, str(iid), "42", (story,))
            items = tuple(
                c
                for index, role in enumerate(("Writer", "Letterer", "Colorist"))
                for c in billing(
                    base + index, f"Alex {role}", role, scope="story", content=str(key)
                )
            )
            await index_credits(db, iid, source, str(iid), "42", items)
    db.add(baseline(1, ("Hero",)))
    db.add(IssueAppearance(issue_id=1, kind="characters", position=0, name="Hero"))
    await db.flush()
    return await db.scalar(select(LibraryCharacter.id).where(LibraryCharacter.source == "locg"))


async def test_count_shared_stories_once_across_profiles_and_pages(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        pid = await pair(db)
        group, saved = await character_issues.linked_issues(
            db, pid, library=True, limit=1, offset=0
        )
        assert len(group) == 2
        assert saved.total == 1
        (row,) = saved.items
        assert row.appearance_count == 1
        assert row.roles == ["Main", "featured"]
        assert set(row.character_ids) == {p.id for p in group}
        _, evidence = await character_issues.linked_issues(db, pid, limit=1, offset=1)
        assert evidence.total == 3 and evidence.items[0].appearance_count == 1
        _, filtered = await character_issues.linked_issues(db, pid, limit=1, offset=0, role="main")
        assert filtered.items[0].appearance_count == 1 and filtered.items[0].roles == ["Main"]
        assert len(await character_registry.cast(db, 1)) == 2
        assert not db.dirty and not db.deleted and not db.new


@pytest.mark.parametrize(
    "reason", ["two_stories", "titles", "writer", "too_few", "related", "unverified", "disputed"]
)
async def test_keep_independent_stories_without_proof(identity_probe_db, reason):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        pid = await pair(db)
        if reason == "two_stories":
            await save_index(
                db,
                1,
                "locg",
                "1",
                "42",
                (
                    entry(201, "Story", "Hero", "Main", person="60"),
                    entry(202, "Story", "Another", "Main", person="88"),
                ),
            )
        elif reason in ("writer", "too_few"):
            missing = "writer" if reason == "writer" else "letterer"
            await db.execute(delete(CreatorCredit).where(CreatorCredit.role == missing))
        elif reason == "disputed":
            alternate = entry(101, "text story", "Other", None).model_copy(
                update={"appearances": ()}
            )
            await save_index(db, 1, "gcd_api_v2", "1", "42", (alternate,))
        elif reason == "unverified":
            await db.execute(
                update(IssueExternalIdentity)
                .where(
                    IssueExternalIdentity.issue_id.in_([2, 3]),
                    IssueExternalIdentity.identity_namespace == "gcd",
                )
                .values(verification_state="stale")
            )
        else:
            change = (
                {"title": "Another story"}
                if reason == "titles"
                else {"related_issue_external_id": "394"}
            )
            await db.execute(
                update(IssueContent)
                .where(IssueContent.issue_id == 1, IssueContent.source == "locg")
                .values(**change)
            )
        result = await character_issues.list_issues(
            db, pid, include_linked=True, include_supplemental=False, role=None, limit=1, offset=0
        )
        assert result.items[0].appearance_count == (1 if reason == "unverified" else 2)
        if reason == "unverified":
            assert result.items[0].character_ids == [pid]


async def supplemental(db, iid=1, *, manual=False, external=None):
    entries = (
        entry(1, "Story", "Lead", "Main", person="80"),
        entry(2, "Story Excerpt", "Guest", "Supporting", title="Tomorrow <Part 1>"),
        entry(3, "Text Story", "Reader", None, person="82"),
        entry(4, "Story Excerpt", "Lead", "Main", person="80"),
        entry(5, "Unknown", "Unknown Hero", None, person="83"),
    )
    await save_index(db, iid, "locg", str(iid), "42", entries)
    names = ("Lead", "Guest", "Reader", "Unknown Hero", "Local")
    db.add(baseline(iid, names, manual=manual, external=external))
    db.add_all(
        IssueAppearance(issue_id=iid, name=n, kind="characters", position=j)
        for j, n in enumerate(names)
    )
    await db.flush()


async def test_only_current_provider_managed_supplemental_memberships(identity_probe_db):
    from pullbox.services import character_reconciliation

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, 4, ("locg",))
        await supplemental(db)
        await supplemental(db, 2, manual=True)
        await supplemental(db, 3, external="999")
        await supplemental(db, 4)
        await db.execute(
            update(IssueExternalIdentity)
            .where(IssueExternalIdentity.issue_id == 4)
            .values(verification_state="stale")
        )
        report = await character_reconciliation.preview(db)
        assert (report.total, report.issue_count) == (2, 1)
        (issue,) = report.issues
        assert issue.id == 1
        assert [(m.name, m.entries[0].kind) for m in issue.members] == [
            ("Guest", "Story Excerpt"),
            ("Reader", "Text Story"),
        ]
        assert len((await db.scalars(select(IssueAppearance))).all()) == 20
        assert not db.dirty and not db.deleted and not db.new


async def test_preview_marks_aliases_and_skips_changed_lists(identity_probe_db):
    from pullbox.services import character_reconciliation

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, 1, ("locg",))
        await supplemental(db)
        await db.execute(
            update(ContentAppearance)
            .where(ContentAppearance.name == "Lead")
            .values(alternate_name="Guest")
        )
        (issue,) = (await character_reconciliation.preview(db)).issues
        assert [(m.name, m.other_evidence) for m in issue.members] == [
            ("Guest", True),
            ("Reader", False),
        ]
        await db.execute(
            update(IssueAppearance).where(IssueAppearance.position == 0).values(name="Custom")
        )
        assert (await character_reconciliation.preview(db)).total == 0
