"""A different mount is not permission to accept a different GCD dump."""

import asyncio
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pullbox.core.metadata_identity import MetadataSource
from pullbox.providers.metadata import gcd_local_database as database
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.services import gcd_local_activation as activation
from pullbox.services import health_metadata
from pullbox.services.metadata_discovery import MetadataSourceError
from tests.api.test_gcd_local import gcd_dump


def remounted(snapshot):
    dev, *rest = snapshot.signature
    return snapshot.model_copy(update={"signature": (dev + 1, *rest)})


async def test_parallel_reads_verify_once_and_keep_the_original_cache_token(tmp_path, monkeypatch):
    original = await database.validate_candidate(str(gcd_dump(tmp_path / "local.db")))
    saved = remounted(original)
    token = await GcdLocalSource(original).cache_token()
    started, release = asyncio.Event(), asyncio.Event()
    validate = database.validate_candidate

    async def delayed(path):
        started.set()
        await release.wait()
        return await validate(path)

    probe = AsyncMock(side_effect=delayed)
    monkeypatch.setattr(database, "validate_candidate", probe)
    first = asyncio.create_task(GcdLocalSource(saved).check())
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(GcdLocalSource(saved).cache_token())
        status = asyncio.create_task(activation._mounted_state(saved))
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        assert await second == token
        assert await status == "matches"
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
    assert (await GcdLocalSource(saved).issue("10")).data.issue_number_text == "13a"
    probe.assert_awaited_once_with(saved.path)


async def test_remount_cache_never_authorizes_a_different_digest_or_file(tmp_path, monkeypatch):
    path = gcd_dump(tmp_path / "local.db")
    saved = remounted(await database.validate_candidate(str(path)))
    probe = AsyncMock(wraps=database.validate_candidate)
    monkeypatch.setattr(database, "validate_candidate", probe)
    await GcdLocalSource(saved).check()
    wrong = saved.model_copy(update={"sha256": "0" * 64})
    with pytest.raises(MetadataSourceError):
        await GcdLocalSource(wrong).check()
    assert await activation._mounted_state(wrong) == "changed"
    assert await activation._mounted_state(saved) == "matches"
    assert probe.await_count == 1
    path.rename(tmp_path / "original.db")
    gcd_dump(path)
    assert await activation._mounted_state(saved) == "changed"
    with pytest.raises(MetadataSourceError):
        await GcdLocalSource(saved).check()
    assert probe.await_count == 1


async def test_remount_must_stay_stable_until_the_query(tmp_path, monkeypatch):
    path = gcd_dump(tmp_path / "local.db")
    saved = remounted(await database.validate_candidate(str(path)))
    validate = database.validate_candidate

    async def raced(value):
        result = await validate(value)
        path.unlink()
        return result

    probe = AsyncMock(side_effect=raced)
    monkeypatch.setattr(database, "validate_candidate", probe)
    with pytest.raises(MetadataSourceError):
        await GcdLocalSource(saved).check()
    probe.assert_awaited_once()
    assert await activation._mounted_state(saved) == "missing"


async def test_transient_validation_failure_does_not_poison_remount(tmp_path, monkeypatch):
    observed = await database.validate_candidate(str(gcd_dump(tmp_path / "local.db")))
    saved = remounted(observed)
    probe = AsyncMock(side_effect=[database.GcdDatabaseError("busy"), observed])
    monkeypatch.setattr(database, "validate_candidate", probe)
    with pytest.raises(MetadataSourceError):
        await GcdLocalSource(saved).check()
    await GcdLocalSource(saved).check()
    assert probe.await_count == 2


async def test_cancelled_initial_stat_cannot_start_verification(tmp_path, monkeypatch):
    saved = remounted(await database.validate_candidate(str(gcd_dump(tmp_path / "local.db"))))
    signature = database.signature
    started, release = threading.Event(), threading.Event()
    probe = AsyncMock(wraps=database.validate_candidate)

    def delayed(path):
        started.set()
        assert release.wait(timeout=5)
        return signature(path)

    monkeypatch.setattr(database, "signature", delayed)
    monkeypatch.setattr(database, "validate_candidate", probe)
    task = asyncio.create_task(GcdLocalSource(saved).check())
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    probe.assert_not_called()


async def test_mount_must_not_switch_back_during_a_read(tmp_path, monkeypatch):
    mounted = await database.validate_candidate(str(gcd_dump(tmp_path / "local.db")))
    saved = remounted(mounted)
    source = GcdLocalSource(saved)
    await source.check()
    signatures = iter((mounted.signature, saved.signature))
    monkeypatch.setattr(database, "signature", lambda path: next(signatures))
    with pytest.raises(MetadataSourceError):
        await source.issue("10")


async def test_health_waits_without_claiming_a_slow_verification_failed(tmp_path, monkeypatch):
    mounted = await database.validate_candidate(str(gcd_dump(tmp_path / "local.db")))
    saved = remounted(mounted)
    release = asyncio.Event()

    async def delayed(path):
        await release.wait()
        return mounted

    monkeypatch.setattr(health_metadata, "active_snapshot", AsyncMock(return_value=saved))
    monkeypatch.setattr(database, "validate_candidate", delayed)
    item = SimpleNamespace(
        source=MetadataSource.GCD_LOCAL,
        enabled=True,
        availability=None,
        settings=SimpleNamespace(database_path=saved.path),
    )
    try:
        checking = await health_metadata.source_health(None, item, datetime.now(UTC))
        assert checking.details["state"] == "waiting"
        assert saved.path not in checking.message
    finally:
        release.set()
    await GcdLocalSource(saved).check()
    complete = await health_metadata.source_health(None, item, datetime.now(UTC))
    assert complete.details["state"] == "healthy"


async def test_settings_lock_never_starts_full_remount_validation(tmp_path, monkeypatch):
    saved = remounted(await database.validate_candidate(str(gcd_dump(tmp_path / "local.db"))))
    probe = AsyncMock(side_effect=AssertionError("must not hash under the write lock"))
    monkeypatch.setattr(database, "validate_candidate", probe)
    with pytest.raises(database.GcdDatabaseError, match="candidate file changed"):
        await activation.activate_validated_candidate(
            None, saved, keep_previous=False, disconnect=asyncio.get_running_loop().create_future()
        )
    probe.assert_not_called()
