"""Creator identity review uses saved library evidence, never name-only links."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select, update

from pullbox.models import CreatorCredit, CreatorProfile, Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.schemas.creator import billing
from pullbox.services import creator_profiles
from pullbox.services.creator_registry import index_credits
from tests.ui.test_character_match_review import review
from tests.ui.test_enrichment_jobs import headers, post
from tests.ui.test_utilities_enrichment import URL

pytest_plugins = ["conftest_security"]
PATH = URL + "/creator-matches"
LABELS = {"metron": "metron_api", "comicvine": "comicvine_api", "locg": "locg", "gcd": "gcd_local"}


async def credits(
    db, count=2, providers=("metron", "locg"), *, names=None, roles=None, scope="issue", covers=None
):
    series = Series(title="The Secret", sort_title="The Secret")
    db.add(series)
    await db.flush()
    issues = [
        Issue(series_id=series.id, issue_number=n + 1, issue_number_text=str(n + 1))
        for n in range(count)
    ]
    db.add_all(issues)
    await db.flush()
    for i, provider in enumerate(providers):
        attrs = dict(
            identity_namespace=provider,
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(Parent(series_id=series.id, external_id="42", **attrs))
        for issue in issues:
            db.add(Link(issue_id=issue.id, external_id=str(issue.id), **attrs))
        await db.flush()
        for issue in issues:
            items = billing(
                str(71 + i),
                names[i] if names else "Kurt Busiek",
                roles[i] if roles else "writer",
                scope=scope,
            )
            kw = {"cover_upc": covers[i][issue.id - 1]} if covers else {}
            await index_credits(db, issue.id, LABELS[provider], str(issue.id), "42", items, **kw)
    people = {p.namespace: p for p in await db.scalars(select(CreatorProfile))}
    return series.id, people


async def test_creator_preview_scores_off_the_request_loop(sec_db, monkeypatch):
    from threading import get_ident

    from pullbox.services import creator_links, creator_matches

    threads = []
    links = creator_links.links

    def score(roster):
        threads.append(get_ident())
        return links(roster)

    async with sec_db.begin() as db:
        sid, _ = await credits(db)
        monkeypatch.setattr(creator_links, "links", score)
        plan = await creator_matches.preview(db, sid, 1, images=False)
        assert plan.title == "The Secret"
        assert threads and get_ident() not in threads


@pytest.mark.parametrize(
    "role", ["Writer", "Editor", "Assistant Editor", "Associate Editor", "Penciler"]
)
async def test_matching_roles_and_distinct_issues(sec_db, role):
    async with sec_db.begin() as db:
        _, people = await credits(
            db,
            roles=(role, "penciller" if role == "Penciler" else role),
            names=("Kurt Busiek", "KURT  BUSIEK"),
        )
        for p in people.values():
            assert {m.id for m in await creator_profiles.group(db, p.id)} == {
                n.id for n in people.values()
            }
        await db.execute(update(Link).where(Link.issue_id == 1).values(verification_state="stale"))
        assert len(await creator_profiles.group(db, people["metron"].id)) == 1


@pytest.mark.parametrize(
    "options",
    [
        dict(count=1, roles=("writer, artist", "artist, writer")),
        dict(roles=("Artist", "Penciller")),
        dict(roles=("Editor", "Assistant Editor")),
        dict(roles=("Editor in Chief",) * 2),
        dict(roles=("Other",) * 2),
        dict(names=("Jock",) * 2),
        dict(names=("K. Busiek", "Kurt Busiek")),
        dict(names=("Kurt Busiek", "Kurt Busiek Jr.")),
        dict(scope="cover"),
        dict(scope="supplement"),
        dict(scope="preview"),
        dict(scope="production"),
    ],
)
async def test_inadequate_evidence_does_not_link(sec_db, options):
    async with sec_db.begin() as db:
        _, people = await credits(db, **options)
        assert len(await creator_profiles.group(db, people["metron"].id)) == 1


@pytest.mark.parametrize("initial", ["J.", "J"])
async def test_middle_initial_matches_require_two_direct_issues_and_respect_undo(
    authenticated_client, sec_db, initial
):
    async with sec_db.begin() as db:
        sid, people = await credits(db, names=(f"Benito {initial} Cereno", "Benito Cereno"))
        await db.execute(update(Link).where(Link.issue_id == 2).values(verification_state="stale"))
        assert len(await creator_profiles.group(db, people["locg"].id)) == 1
        await db.execute(
            update(Link).where(Link.issue_id == 2).values(verification_state="verified")
        )
        for person in people.values():
            group = await creator_profiles.group(db, person.id)
            assert {p.name for p in group} == {f"Benito {initial} Cereno", "Benito Cereno"}
    token, _ = await review(authenticated_client, PATH + f"?series_id={sid}&view=confirmed")
    await post(authenticated_client, PATH, review_token=token, action="undo")
    async with sec_db() as db:
        assert len(await creator_profiles.group(db, people["locg"].id)) == 1


@pytest.mark.parametrize(
    "other", ["Benito K. Cereno", "Benito John Cereno", "Benito Cereno III", "B. Cereno"]
)
async def test_middle_initial_never_drops_a_conflicting_name(sec_db, other):
    async with sec_db.begin() as db:
        _, people = await credits(db, names=("Benito J. Cereno", other))
        assert len(await creator_profiles.group(db, people["locg"].id)) == 1


@pytest.mark.parametrize("rival", ["initial", "alias", "roles"])
async def test_middle_initial_rejects_ambiguous_or_incompatible_billing(sec_db, rival):
    async with sec_db.begin() as db:
        _, people = await credits(
            db,
            providers=("metron", "locg", "gcd"),
            names=(
                "Benito J. Cereno",
                "Benito Cereno",
                "Benito K. Cereno" if rival == "initial" else "Another Writer",
            ),
            roles=("writer", "editor" if rival == "roles" else "writer", "writer"),
        )
        if rival == "alias":
            people["gcd"].aliases = ["Benito K. Cereno"]
            await db.flush()
        assert len(await creator_profiles.group(db, people["locg"].id)) == 1


@pytest.mark.parametrize(
    "other,expected", [("76194138648500311", 2), ("76194138648500321", 1), ("761941386485", 1)]
)
async def test_cover_match_needs_two_exact_edition_codes(sec_db, other, expected):
    first = "76194138584601811"
    async with sec_db.begin() as db:
        _, people = await credits(
            db,
            scope="cover",
            roles=("Cover", "Cover"),
            covers=[[first, "76194138648500311"], [first, other]],
        )
        assert len(await creator_profiles.group(db, people["locg"].id)) == expected


@pytest.mark.parametrize("action", ["confirm", "reject"])
async def test_single_issue_review_and_stale_form(authenticated_client, sec_db, action):
    async with sec_db.begin() as db:
        sid, _ = await credits(db, 1, names=("Jason Aaron",) * 2)
    client = authenticated_client
    path = PATH + f"?series_id={sid}"
    assert "Creator matches" in (await client.get(URL)).text
    token, body = await review(client, path)
    assert "Jason Aaron" in body and "1 shared issue" in body and "Writer" in body
    assert "Metron #71" in body and "LOCG #72" in body and 'href="/issues/1"' in body
    destination = await post(client, PATH, review_token=token, action=action)
    assert "No suggested matches" in (await client.get(destination)).text
    async with sec_db() as db:
        assert len(await creator_profiles.group(db, 1)) == (2 if action == "confirm" else 1)
    assert (
        await client.post(
            PATH, headers=headers(client), data=dict(review_token=token, action=action)
        )
    ).status_code == 409
    undo, _ = await review(client, PATH + "?scope=library&view=" + action + "ed")
    await post(client, PATH, review_token=undo, action="undo")
    new, body = await review(client, path)
    assert new != token and "Previously undone" in body


async def test_three_providers_with_explicit_cv_have_independent_undo(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        sid, p = await credits(db, 4, ("metron", "comicvine", "gcd", "locg"))
        p["metron"].metron_cv_id = "72"
        p["metron"].checked_at = datetime.now(UTC)
    client = authenticated_client
    path = PATH + f"?series_id={sid}"
    token, body = await review(client, path + "&view=confirmed")
    assert body.count('value="undo"') == 2 and "4 shared issues" in body
    assert "Automatic" in body and "Comic Vine #72" in body
    async with sec_db() as db:
        for i in range(1, 5):
            assert len(await creator_profiles.group(db, i)) == 4
    await post(client, PATH, review_token=token, action="undo")
    async with sec_db() as db:
        assert len(await creator_profiles.group(db, 1)) == 3
        assert len(await creator_profiles.group(db, 2)) == 3
    token, body = await review(client, path)
    assert "Previously undone" in body
    await post(client, PATH, review_token=token, action="confirm")
    async with sec_db() as db:
        assert len(await creator_profiles.group(db, 1)) == 4


async def test_review_is_invalidated_by_role_drift(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        await credits(db, 1)
    client = authenticated_client
    token, _ = await review(client, PATH + "?scope=library")
    async with sec_db.begin() as db:
        await db.execute(update(CreatorCredit).values(role="penciller"))
    assert (
        await client.post(
            PATH, headers=headers(client), data=dict(review_token=token, action="confirm")
        )
    ).status_code == 409


async def test_profile_claim_conflict_cannot_be_confirmed(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(db, providers=("metron", "gcd"))
        people["metron"].checked_at = datetime.now(UTC)
        people["metron"].metron_gcd_id = "9999"
    token, body = await review(authenticated_client, PATH + "?scope=library")
    assert "different creator" in body and 'value="confirm"' not in body
    assert (
        await authenticated_client.post(
            PATH,
            headers=headers(authenticated_client),
            data=dict(action="confirm", review_token=token),
        )
    ).status_code == 409
    async with sec_db() as db:
        assert len(await creator_profiles.group(db, 1)) == 1


async def test_prior_decision_does_not_extend_to_new_explicit_profiles(
    authenticated_client, sec_db
):
    async with sec_db.begin() as db:
        await credits(db, 1, providers=("metron", "locg", "comicvine"))
    client = authenticated_client
    path = PATH + "?scope=library"
    token, body = await review(client, path)
    assert body.count('value="confirm"') == 2
    response = await client.post(
        PATH,
        headers={**headers(client), "HX-Request": "true"},
        data=dict(action="confirm", review_token=token),
    )
    assert response.status_code == 200 and 'id="creator-match-review"' in response.text
    async with sec_db.begin() as db:
        person = await db.get(CreatorProfile, 1)
        person.checked_at = datetime.now(UTC)
        person.metron_cv_id = "73"
    async with sec_db() as db:
        assert {p.namespace for p in await creator_profiles.group(db, 1)} == {"metron", "comicvine"}
        assert len(await creator_profiles.group(db, 2)) == 1
    undo, body = await review(client, path + "&view=confirmed")
    assert "identities changed" in body
    await post(client, PATH, review_token=undo, action="undo")


@pytest.mark.parametrize("matching_provider", ["metron", "comicvine"])
async def test_explicit_link_keeps_pair_specific_name_and_role_evidence(sec_db, matching_provider):
    async with sec_db.begin() as db:
        names = {"metron": "Rogê Antônio", "comicvine": "Roge Antonio"}
        _, people = await credits(
            db,
            providers=("metron", "comicvine", "locg", "gcd"),
            names=(*names.values(), names[matching_provider], names[matching_provider]),
            roles=("Artist", "Artist", "Artist", "Penciller"),
        )
        person = people["metron"]
        person.checked_at = datetime.now(UTC)
        person.metron_cv_id = "72"
        await db.flush()
        for ns in ("metron", "comicvine", "locg"):
            group = await creator_profiles.group(db, people[ns].id)
            assert {p.namespace for p in group} == {"metron", "comicvine", "locg"}
        assert len(await creator_profiles.group(db, people["gcd"].id)) == 1


async def test_name_and_compatible_roles_must_come_from_the_same_pair(sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(
            db,
            providers=("metron", "comicvine", "locg"),
            names=("Rogê Antônio", "Roge Antonio", "Rogê Antônio"),
            roles=("Penciller", "Artist", "Artist"),
        )
        people["metron"].checked_at = datetime.now(UTC)
        people["metron"].metron_cv_id = "72"
        await db.flush()
        assert len(await creator_profiles.group(db, people["locg"].id)) == 1


async def test_alias_ambiguity_and_split_evidence_require_review(sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(db, 2, providers=("metron", "comicvine", "locg"))
        person = people["metron"]
        person.checked_at = datetime.now(UTC)
        person.metron_cv_id = "72"
        await db.execute(
            update(Link)
            .where(Link.issue_id == 1, Link.identity_namespace == "comicvine")
            .values(verification_state="stale")
        )
        await db.execute(
            update(Link)
            .where(Link.issue_id == 2, Link.identity_namespace == "metron")
            .values(verification_state="stale")
        )
    async with sec_db() as db:
        assert len(await creator_profiles.group(db, 1)) == 2
        assert len(await creator_profiles.group(db, 3)) == 1


async def test_competing_alias_never_resolves_automatically(sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(db)
        for iid in (1, 2):
            await index_credits(
                db,
                iid,
                "metron_api",
                str(iid),
                "42",
                billing("71", "Kurt Busiek", "writer") + billing("99", "Other Name", "Writer"),
            )
        await db.execute(
            update(CreatorProfile)
            .where(CreatorProfile.external_id == "99")
            .values(aliases=["Kurt Busiek"])
        )
        assert len(await creator_profiles.group(db, people["metron"].id)) == 1


async def test_manual_review_survives_new_credits_and_rejection(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        await credits(db)
        await db.execute(update(Link).where(Link.issue_id == 2).values(verification_state="stale"))
    token, _ = await review(authenticated_client, PATH + "?scope=library")
    await post(authenticated_client, PATH, review_token=token, action="reject")
    async with sec_db.begin() as db:
        await db.execute(
            update(Link).where(Link.issue_id == 2).values(verification_state="verified")
        )
        assert len(await creator_profiles.group(db, 1)) == 1


async def test_live_group_is_not_an_explicit_provider_claim(sec_db):
    from pullbox.api.v1.covers import get_creator, get_creator_issues

    async with sec_db.begin() as db:
        await credits(db, 2, providers=("metron", "locg", "gcd"))
        await db.execute(update(CreatorProfile).values(checked_at=datetime.now(UTC)))
    async with sec_db() as db:
        for pid in range(1, 4):
            assert (await get_creator(pid, None, db))["identity_links"] == []
            result = await get_creator_issues(pid, None, db)
            assert result.total == 2 and all(len(row.creator_ids) == 3 for row in result.items)
