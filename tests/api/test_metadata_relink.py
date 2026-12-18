"""An unlink prevents automatic matches, not a newly reviewed manual link."""

import pytest
from sqlalchemy import select

from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, IssueIdentityEvent
from pullbox.services.metadata_identity_review import unlinked_issue_ids
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_issue_metadata_links import issue_target as issue_target
from tests.api.test_issue_metadata_links import link, preview, url
from tests.api.test_issue_unlink import unlink
from tests.api.test_locg_links import paused as paused
from tests.api.test_locg_links import post, release, reviewed, seed_releases
from tests.api.test_locg_links import target as target
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_links import confirmation

pytest_plugins = ["conftest_security"]


async def test_only_fresh_confirmation_restores_the_same_issue(
    authenticated_client, issue_target, sec_db
):
    client, iid = authenticated_client, issue_target
    await link(client, iid)
    key = (await unlink(client, iid)).json()["review_key"]
    assert (await unlink(client, iid, key)).status_code == 200
    fresh = await preview(client, iid)
    assert fresh.status_code == 200, fresh.text
    async with sec_db() as session:
        sid = (await session.get(Issue, iid)).series_id
        assert (await unlinked_issue_ids(session, sid))[iid]
        assert not await session.scalar(select(IssueExternalIdentity))
    result = await client.post(
        url(iid) + "/confirm", json=confirmation(fresh.json()), headers=csrf(client)
    )
    assert result.status_code == 200, result.text
    async with sec_db() as session:
        assert not (await unlinked_issue_ids(session, sid)).get(iid)
        assert (await session.scalar(select(IssueExternalIdentity))).external_id == "123"
    assert (await unlink(client, iid, key)).status_code == 409


async def test_locg_relink_requires_new_review_after_every_unlink(
    paused, authenticated_client, sec_db
):
    reader, issue, _ = paused
    client = authenticated_client
    iid = int(issue.split("/")[-2])
    await seed_releases(sec_db, release())
    found = await post(client, issue, action="candidates", parent_id="42")
    (row,) = found.json()["results"]
    choice = dict(parent_id="42", external_id="74", release_revision=row["release_revision"])
    decision = await reviewed(client, issue, **choice)
    for _ in range(2):
        result = await post(client, issue, action="confirm", **decision)
        assert result.status_code == 200, result.text
        async with sec_db() as session:
            sid = (await session.get(Issue, iid)).series_id
            assert not (await unlinked_issue_ids(session, sid)).get(iid)
            assert (await session.scalar(select(IssueExternalIdentity))).external_id == "74"
        args = dict(namespace="locg", external_id="74")
        check = await unlink(client, iid, **args)
        assert check.status_code == 200, check.text
        result = await unlink(client, iid, check.json()["review_key"], **args)
        assert result.status_code == 200, result.text
        assert (await post(client, issue, action="confirm", **decision)).status_code == 409
        decision = await reviewed(client, issue, **choice)
        async with sec_db() as session:
            assert (await unlinked_issue_ids(session, sid))[iid]
            assert not await session.scalar(select(IssueExternalIdentity))
    assert not reader.mock_calls


@pytest.mark.parametrize("state", ["rejected", "conflicted"])
async def test_locg_disputed_matches_are_not_manual_unlinks(
    paused, authenticated_client, sec_db, state
):
    _, issue, _ = paused
    client = authenticated_client
    await seed_releases(sec_db, release())
    found = await post(client, issue, action="candidates", parent_id="42")
    (row,) = found.json()["results"]
    async with sec_db.begin() as db:
        db.add(
            IssueIdentityEvent(
                issue_id=int(issue.split("/")[-2]),
                identity_namespace="locg",
                external_id="74",
                verification_state=state,
                evidence_kind="user_selection",
                event_key="1" * 64,
                request_fingerprint="2" * 64,
                request_json="{}",
            )
        )
    response = await post(
        client,
        issue,
        action="preview",
        parent_id="42",
        external_id="74",
        release_revision=row["release_revision"],
    )
    assert response.status_code == 409
    assert "rejected or disputed" in response.json()["detail"]
