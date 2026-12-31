"""Discovery fills verified content gaps, never a different issue or an edited list."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import select

from pullbox.models import ContentCredit, CreatorCredit, IssueContent, IssueCreator
from pullbox.providers.metadata.gcd_local_contents import read_contents
from pullbox.services.metadata_issue_contents import save_index
from tests.integration.metadata_identity.test_content_attribution import rich_dump, stored
from tests.integration.metadata_identity.test_issue_contents import records
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


def contents(path):
    with closing(sqlite3.connect(rich_dump(path))) as db:
        db.row_factory = sqlite3.Row
        result = read_contents(db, 9000)
        assert result
        return result


async def test_discovery_completes_occurrences_without_replacing_saved_evidence(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    entries = contents(tmp_path / "gcd.db")
    earlier = entries[1].model_copy(update={"title": "Earlier", "genres": ("Earlier genre",)})
    async with factory.begin() as db:
        await save_index(db, iid, "gcd_local", "9000", "2999", (earlier,))
        await db.flush()
        credit = await db.scalar(select(ContentCredit).order_by(ContentCredit.id))
        credit.creator_name = "Earlier name"
        credit_id = credit.id
    before = await records(factory)
    for _ in range(2):
        async with factory.begin() as db:
            assert await save_index(
                db, iid, "gcd_local", "9000", "2999", entries, missing_only=True
            )
    after = await records(factory)
    assert [r.external_id for r in after] == ["102", "101", "103"]
    assert after[1].id == before[0].id and after[1].title == "Earlier"
    credits, labels = await stored(factory)
    assert [(k, c.creator_name) for k, c in credits if c.id == credit_id] == [
        ("101", "Earlier name")
    ]
    assert [name for key, _, name in labels if key == "101"] == ["Earlier genre"]
    assert any(key == "103" for key, _ in credits)
    assert any(key == "102" for key, _, _ in labels)
    async with factory() as db:
        assert sorted(
            await db.execute(select(CreatorCredit.content_external_id, CreatorCredit.credit_id))
        ) == [("101", "8"), ("102", "10")]
        # Uncertain credit 9 and literal text stay on the story only.
        assert not await db.scalar(select(IssueCreator.creator_id))


async def test_discovery_adds_only_absent_creator_groups(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    entries = contents(tmp_path / "gcd.db")
    async with factory.begin() as db:
        assert await save_index(
            db, iid, "gcd_local", "9000", "2999", entries[:1], missing_only=True
        )
        credit = (await db.scalars(select(CreatorCredit))).one()
        credit.credited_as = "Preserve"
        original_id = credit.id
    async with factory.begin() as db:
        assert await save_index(db, iid, "gcd_local", "9000", "2999", entries, missing_only=True)
        assert (await db.get(CreatorCredit, original_id)).credited_as == "Preserve"
        assert set(await db.scalars(select(CreatorCredit.credit_id))) == {"8", "10"}
        assert list(
            await db.scalars(select(CreatorCredit.position).order_by(CreatorCredit.id))
        ) == [0, 1]


@pytest.mark.parametrize("case", ["changed_link", "short", "duplicate", "reordered", "new_type"])
async def test_recovery_declines_ambiguous_or_stale_content(identity_probe_db, tmp_path, case):
    from pullbox.models.metadata_identity import IssueExternalIdentity

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    entries = contents(tmp_path / "gcd.db")
    async with factory.begin() as db:
        await save_index(db, iid, "gcd_local", "9000", "2999", (entries[1],))
        if case == "changed_link":
            link = await db.scalar(
                select(IssueExternalIdentity).filter_by(issue_id=iid, identity_namespace="gcd")
            )
            link.external_id = "9999"
        elif case == "short":
            entries = (entries[0],)
        elif case == "duplicate":
            entries = (*entries, entries[0])
        elif case == "reordered":
            entries = (entries[0], entries[1].model_copy(update={"sequence_number": 3}))
        else:
            entries = (entries[0], entries[1].model_copy(update={"content_type": "cover"}))
    async with factory.begin() as db:
        assert not await save_index(
            db, iid, "gcd_local", "9000", "2999", entries, missing_only=True
        )
        assert list(await db.scalars(select(IssueContent.external_id))) == ["101"]
