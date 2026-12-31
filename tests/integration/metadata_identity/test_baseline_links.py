"""A confirmed provider link must survive an absent or failed follow-up refresh."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update

from pullbox.core.metadata_identity import ExternalIdentityRef
from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity_state import IdentityVerificationAction as Action
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models.metadata_baseline import SeriesMetadataBaseline
from pullbox.models.metadata_identity import SeriesExternalIdentity as Link
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.metadata_identity_attachment import attach_verified_identities
from pullbox.services.metadata_identity_review import record_identity_observation
from pullbox.services.metron_crosslinks import crosslink_request
from tests.integration.metadata_identity.test_identity_review import claim, decide, seed
from tests.integration.metadata_identity.test_metadata_baselines import seed as existing
from tests.integration.metadata_identity.test_metadata_baselines import snapshot


def protected(kind, *, observed=()):
    return MetadataSnapshot(
        entity_kind=kind,
        identities=(),
        observed_identities=observed,
        values=MetadataValues(title="Preserved", description=None),
        origins=(
            FieldOrigin(
                field="description",
                domain=field_domain(kind, "description"),
                observed_at=datetime.now(UTC),
                user_override=True,
            ),
        ),
        diagnostics=("existing",),
    )


@pytest.mark.parametrize("kind", list(Kind))
@pytest.mark.parametrize("reviewed", [True, False])
async def test_commit_retains_verified_link_before_any_refresh(identity_probe_db, kind, reviewed):
    _, factory, _ = identity_probe_db
    target, user, parent = await seed(factory, kind)
    request = claim(target, kind, parent=parent)
    ref = request.evidence.claim.identity
    original = protected(kind, observed=(ref,))
    async with factory.begin() as db:
        await save_metadata_baselines(db, [MetadataBaselineWrite(target, original)])
    async with factory.begin() as db:
        if reviewed:
            observation = await record_identity_observation(db, request)
            await decide(db, kind, target, observation.event_id, user)
        else:
            await attach_verified_identities(db, [replace(request, action=Action.VERIFY)])
    async with factory() as db:
        saved = await load_metadata_baseline(db, kind, target)
        assert saved.snapshot == original.model_copy(
            update={"identities": (ref,), "observed_identities": ()}
        )
        assert saved.revision == 2
        with pytest.raises(MetadataBaselineConflictError):
            await save_metadata_baselines(db, [MetadataBaselineWrite(target, saved.snapshot, 1)])


async def test_commit_does_not_interfere_with_same_transaction_baseline_or_rollback(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    kind = Kind.SERIES
    target, _, _ = await seed(factory, kind)
    original = protected(kind)
    request = claim(target, kind, action=Action.VERIFY)
    async with factory.begin() as db:
        await save_metadata_baselines(db, [MetadataBaselineWrite(target, original)])
    async with factory() as db:
        await attach_verified_identities(db, [request])
        await db.rollback()
    async with factory.begin() as db, db.begin_nested() as nested:
        await attach_verified_identities(db, [request])
        await nested.rollback()
    async with factory.begin() as db:
        assert not await db.scalar(select(Link))
        assert (await load_metadata_baseline(db, kind, target)).snapshot == original
        await attach_verified_identities(db, [request])
        updated = original.model_copy(update={"identities": (request.evidence.claim.identity,)})
        await save_metadata_baselines(
            db, [MetadataBaselineWrite(target, updated, 1)], workflow="refresh"
        )
    async with factory() as db:
        assert (await load_metadata_baseline(db, kind, target)).revision == 2


async def test_multiple_provider_confirmations_share_one_revision_and_replay_is_a_noop(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    target = await existing(factory)
    kind = Kind.SERIES
    original = snapshot()
    async with factory.begin() as db:
        await save_metadata_baselines(db, [MetadataBaselineWrite(target, original)])
    cv = claim(target, kind, "99", Action.VERIFY)
    gcd = crosslink_request(ExternalIdentityRef(Namespace.GCD, kind, "715"), target, "42", "b" * 64)
    for _ in range(2):
        async with factory.begin() as db:
            await attach_verified_identities(db, [cv])
            await attach_verified_identities(db, [gcd])
        async with factory() as db:
            saved = await load_metadata_baseline(db, kind, target)
            assert saved.revision == 2
            assert set(saved.snapshot.identities) == {
                *original.identities,
                cv.evidence.claim.identity,
                gcd.evidence.claim.identity,
            }


def extra(target):
    return Link(
        series_id=target,
        identity_namespace=Namespace.GCD,
        external_id="715",
        verification_state=State.VERIFIED,
        evidence_kind="user_selection",
    )


async def test_startup_addition_only_backfill_is_idempotent(identity_probe_db):
    from pullbox.services.metadata_baseline_links import backfill

    _, factory, _ = identity_probe_db
    sid = await existing(factory)
    original = snapshot()
    async with factory.begin() as db:
        await save_metadata_baselines(db, [MetadataBaselineWrite(sid, original)])
        db.add(extra(sid))
    assert await backfill(factory) == 1
    assert await backfill(factory) == 0
    async with factory() as db:
        saved = await load_metadata_baseline(db, Kind.SERIES, sid)
        assert saved.revision == 2
        assert set(saved.snapshot.identities) == {
            *original.identities,
            ExternalIdentityRef(Namespace.GCD, Kind.SERIES, "715"),
        }
        assert saved.snapshot.model_copy(update={"identities": original.identities}) == original


@pytest.mark.parametrize(
    "case", ["removed", "replaced", "disputed", "observed_conflict", "invalid", "no_baseline"]
)
async def test_startup_does_not_hide_conflicts_or_invent_metadata(identity_probe_db, case):
    from pullbox.services.metadata_baseline_links import backfill

    _, factory, _ = identity_probe_db
    sid = await existing(factory)
    original = snapshot()
    if case == "observed_conflict":
        original = original.model_copy(
            update={
                "observed_identities": (ExternalIdentityRef(Namespace.GCD, Kind.SERIES, "716"),)
            }
        )
    async with factory.begin() as db:
        if case != "no_baseline":
            await save_metadata_baselines(db, [MetadataBaselineWrite(sid, original)])
        if case == "removed":
            await db.execute(delete(Link))
        elif case == "replaced":
            await db.execute(update(Link).values(external_id="43"))
        elif case == "disputed":
            await db.execute(update(Link).values(verification_state=State.CONFLICTED))
        elif case == "invalid":
            await db.execute(update(SeriesMetadataBaseline).values(snapshot_json="{bad"))
        db.add(extra(sid))
    assert await backfill(factory) == 0
    async with factory() as db:
        row = await db.scalar(select(SeriesMetadataBaseline))
        if case == "no_baseline":
            assert row is None
        else:
            assert row.revision == 1
            assert row.snapshot_json == (
                "{bad" if case == "invalid" else original.model_dump_json()
            )
