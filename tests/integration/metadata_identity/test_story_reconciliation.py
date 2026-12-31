"""Reconcile derived story data without turning a supplement into an issue credit."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import CreatorCredit, IssueContent
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.services.metadata_assembly import fill_issue_title, supplement
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
    verified_baseline_identities,
)
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.metadata_issue_labels import read_title_entries
from tests.integration.metadata_identity.test_content_completeness import contents
from tests.integration.metadata_identity.test_issue_contents import api_profile, api_story, runtime
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed
from tests.integration.metadata_identity.test_story_genre_inheritance import entry


def test_gcd_disputed_inference_is_not_a_title_even_when_api_has_priority():
    api = api_profile([api_story()])
    local = api_profile([{**api_story(), "title_inferred": True}])
    local.source = Source.GCD_LOCAL
    blank = MetadataSnapshot(entity_kind=Kind.ISSUE, identities=(), values=MetadataValues())
    policies = [runtime(p.source, revision=1).policy for p in (api, local)]
    for pair in ([api, local], [local, api]):
        assert fill_issue_title(blank, pair, policies).values.title is None
    assert not api.indexed_contents[0].title_inferred
    local.series_external_id = "3000"
    assert fill_issue_title(blank, [api, local], policies).values.title == "An interlude"


async def test_saved_inference_is_bound_to_the_same_gcd_entry_and_title(identity_probe_db):
    from pullbox.services.metadata_story_titles import gcd_inferences, profile_story_title

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    api = api_profile([api_story()])
    local = api_profile([{**api_story(), "title_inferred": True}])
    async with factory.begin() as db:
        await save_index(db, iid, "gcd_local", "9000", "2999", local.indexed_contents)
    async with factory() as db:
        proof = await gcd_inferences(db, iid, [api])
        assert profile_story_title(api, proof) is None
        assert profile_story_title(api_profile([{**api_story(), "id": 103}]), proof)
        assert profile_story_title(api_profile([{**api_story(), "title": "New"}]), proof)
        api.indexed_contents = None
        api.story_title_choice = "An interlude"
        assert profile_story_title(api, proof) is None
        api.external_id = "9001"
        assert profile_story_title(api, proof) == "An interlude"


@pytest.mark.parametrize("path", ["reconcile", "refresh", "wrong_parent"])
async def test_only_exact_text_story_billing_changes_scope_in_place(
    identity_probe_db, tmp_path, path
):
    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    original = contents(tmp_path / "gcd.db")[1]
    async with factory.begin() as db:
        await save_index(db, iid, "gcd_local", "9000", "2999", (original,), missing_only=True)
        credit = (await db.scalars(select(CreatorCredit))).one()
        assert credit.scope == "story"
        key = credit.credit_key
        identity = credit.id, credit.role, credit.profile_id
        saved = (await db.scalars(select(IssueContent))).one()
        saved.content_type, saved.content_kind = "text story", "supplement"
        if path == "wrong_parent":
            saved.series_external_id = "3000"
    for _ in range(2):
        async with factory.begin() as db:
            if path == "refresh":
                prose = original.model_copy(update={"content_type": "text story"})
                await save_index(db, iid, "gcd_local", "9000", "2999", (prose,))
            else:
                from pullbox.services.story_reconciliation import reconcile_content

                await reconcile_content(db, [iid])
    async with factory() as db:
        credit = (await db.scalars(select(CreatorCredit))).one()
        assert (credit.id, credit.role, credit.profile_id) == identity
        assert credit.scope == ("story" if path == "wrong_parent" else "supplement")
        assert (credit.credit_key == key) == (path == "wrong_parent")


@pytest.mark.parametrize("case", ["gap", "old", "custom", "clear", "stale", "partial"])
async def test_story_title_repair_requires_a_verified_index_and_owned_projection(
    identity_probe_db, case
):
    _, factory, _ = identity_probe_db
    sid, iid, _ = await seed(factory)
    claim = dict(
        identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
    )
    async with factory.begin() as db:
        db.add(SeriesExternalIdentity(series_id=sid, external_id="33", **claim))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="77", **claim))
        await db.flush()
        saved = await load_metadata_baseline(db, Kind.ISSUE, iid)
        refs = await verified_baseline_identities(db, Kind.ISSUE, [iid])
        before = saved.snapshot.model_copy(update={"identities": tuple(refs[iid])})
        if case in ("old", "custom", "clear"):
            titles = ("Mine",) if case == "custom" else ("Untitled", "Essay")
            before = supplement(before, {"story_titles": titles}, datetime.now(UTC))
            if case == "clear":
                before = before.model_copy(
                    update={
                        "values": before.values.model_copy(update={"story_titles": None}),
                        "origins": tuple(
                            o.model_copy(
                                update={
                                    "user_override": True,
                                    "provider_managed": False,
                                    "copied_from": None,
                                }
                            )
                            if o.field == "story_titles"
                            else o
                            for o in before.origins
                        ),
                    }
                )
        await save_metadata_baselines(db, [MetadataBaselineWrite(iid, before, saved.revision)])
        entries = (
            entry(1, (), "Story").model_copy(update={"title": "Untitled"}),
            entry(3 if case == "partial" else 2, (), "Text Story").model_copy(
                update={"title": "Essay"}
            ),
        )
        await save_index(db, iid, "locg", "77", "44" if case == "stale" else "33", entries)
    from pullbox.services.story_reconciliation import reconcile_content

    for _ in range(2):
        async with factory.begin() as db:
            await reconcile_content(db, [iid])
    async with factory() as db:
        final = await load_metadata_baseline(db, Kind.ISSUE, iid)
        changed = case in ("gap", "old")
        assert final.revision == saved.revision + 1 + int(changed)
        after = final.snapshot
        assert after.values.title == before.values.title
        expected = ("Untitled",) if changed else before.values.story_titles
        assert after.values.story_titles == expected
        assert (await read_title_entries(db, [iid])).get((iid, "story_titles"), []) == list(
            expected or ()
        )
        if not changed:
            assert after == before
        assert len((await db.scalars(select(IssueContent))).all()) == 2
