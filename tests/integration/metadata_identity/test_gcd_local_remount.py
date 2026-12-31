"""Read-only recovery must not rotate catalog history or change the source revision."""

from unittest.mock import AsyncMock

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models.config import SystemConfig
from pullbox.providers.metadata import gcd_local_database as database
from pullbox.schemas.metadata_sources import SourcePolicyWrite, SourceSettings
from pullbox.services import gcd_local_activation as activation
from pullbox.services.metadata_sources import save_source_policy
from tests.api.test_gcd_local import gcd_dump


async def test_saved_mount_recovers_in_settings_and_checksum_consumers(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    path = str(gcd_dump(tmp_path / "catalog.db"))
    mounted = await database.validate_candidate(path)
    saved = mounted.model_copy(update={"signature": (9999, *mounted.signature[1:])})
    async with factory.begin() as db:
        policy = await save_source_policy(
            db,
            MetadataSource.GCD_LOCAL,
            SourcePolicyWrite(
                revision=0, enabled=True, priority=50, settings=SourceSettings(database_path=path)
            ),
        )
        await activation.activate_snapshot(db, saved)

    probe = AsyncMock(wraps=database.validate_candidate)
    monkeypatch.setattr(database, "validate_candidate", probe)
    async with factory() as db:
        history = await activation.catalog_history(db)
        assert history.current.file_state == "matches"
        assert history.current.validated_at == saved.validated_at
        assert history.previous is None and history.revision == policy.revision
        assert await activation.mounted_catalog_checksum(db) == saved.sha256
        assert (await db.get(SystemConfig, activation.ACTIVE_KEY)).value == saved.model_dump_json()
        assert not (db.new or db.dirty or db.deleted)
    probe.assert_awaited_once_with(path)
