"""An issue decision belongs to its exact saved byline, across refresh and edits."""

import pytest
from sqlalchemy import select

from pullbox.models import IssueCreatorDecision
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.services import issue_creator_links, metadata_credits
from pullbox.services.relationship_projection import creator_memberships
from tests.ui.test_creator_matches import credits


@pytest.mark.parametrize("choice", ["local", "confirm"])
async def test_credit_lifetime(identity_probe_db, monkeypatch, choice):
    monkeypatch.setattr(issue_creator_links, "get_application_secret", lambda: "test signing key")
    _, factory, _ = identity_probe_db
    artist = MetadataCredit(name="Xermanico", role="penciller")
    writer = MetadataCredit(name="Joe Writer", role="writer")
    async with factory.begin() as db:
        _, people = await credits(db, 1, ("comicvine",), names=(artist.name,), roles=("artist",))
        pid = people["comicvine"].id
        await metadata_credits.write_issue_credits(db, {1: (artist,)})
        _, token = await issue_creator_links.preview(db, 42, 1, 1)
        with pytest.raises(ValueError):
            await issue_creator_links.decide(db, 43, 1, 1, token, "local")
        await issue_creator_links.decide(
            db, 42, 1, 1, token, str(pid) if choice == "confirm" else choice
        )
    async with factory.begin() as db:
        await metadata_credits.write_issue_credits(db, {1: (artist, writer)})
    async with factory.begin() as db:
        bills, _ = await creator_memberships(db, [1])
        assert bills[1].reviews[artist].state == ("confirmed" if choice == "confirm" else "local")
        await metadata_credits.write_issue_credits(db, {1: (writer,)})
    async with factory.begin() as db:
        assert await db.scalar(select(IssueCreatorDecision)) is None
        await metadata_credits.write_issue_credits(db, {1: (writer, artist)})
        bills, _ = await creator_memberships(db, [1])
        assert bills[1].reviews[artist].state == "pending"
