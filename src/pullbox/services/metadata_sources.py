"""Persist validated source policy without executing providers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Annotated

from pydantic import (
    BaseModel,
    Field,
    SecretStr,
    SerializerFunctionWrapHandler,
    ValidationError,
    ValidatorFunctionWrapHandler,
    WrapSerializer,
    WrapValidator,
)
from sqlalchemy import false, or_, select, update
from sqlalchemy.exc import IntegrityError

from pullbox.config import get_settings
from pullbox.core.comicvine_key import get_comicvine_api_key, save_comicvine_api_key
from pullbox.core.encryption import decrypt_secret, encrypt_secret, is_encrypted
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.schemas.metadata_sources import (
    LocgPriority,
    MetadataDomain,
    PrioritySource,
    SourceOutcome,
    SourcePolicyRead,
    SourcePolicyWrite,
    SourcePriorityWrite,
    SourceSettings,
    SourceStatus,
)

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement

    from pullbox.providers.metadata.gcd_local_database import GcdSnapshot
    from pullbox.services.metadata_account_admission import MetadataAccountAdmission


# A separate encrypted slot keeps beta and production tokens apart on upgrades and downgrades.
_GCD_PRODUCTION_SETTING = "gcd_www_comics_org_api_token"
_LOCG_PRIORITY = "metadata_locg_priority"
_CACHE_PREFIX = "metadata_response_revision_"
_REMOTE = {MetadataSource.COMICVINE_API, MetadataSource.METRON_API, MetadataSource.GCD_API_V2}


class _ResponseRevision(BaseModel):
    policy: int = Field(gt=0, strict=True)
    response: int = Field(gt=0, strict=True)


def _response_revision(value: str | None, revision: int) -> int:
    if value:
        try:
            saved = _ResponseRevision.model_validate_json(value)
        except ValidationError:
            return revision
        if saved.policy == revision and saved.response < revision:
            return saved.response
    return revision


def _dump_bound_policy(
    policy: SourcePolicyRead, handler: SerializerFunctionWrapHandler
) -> dict[str, object]:
    data: dict[str, object] = handler(policy)
    if policy.cache_revision != policy.revision:
        data["response_revision"] = policy.cache_revision
    return data


def _load_bound_policy(value: object, handler: ValidatorFunctionWrapHandler) -> SourcePolicyRead:
    policy: SourcePolicyRead = handler(value)
    if isinstance(value, dict) and "response_revision" in value:
        revision = value["response_revision"]
        if (
            policy.source not in _REMOTE
            or type(revision) is not int
            or not 0 < revision < policy.revision
        ):
            raise ValueError("Invalid provider response revision in saved metadata.")
        policy._response_revision = revision
    return policy


# Only durable read sets need the cache hint. Keep public policies unchanged
# and leave the actual settings revision in the approval and replay checks.
type BoundSourcePolicy = Annotated[
    SourcePolicyRead, WrapSerializer(_dump_bound_policy), WrapValidator(_load_bound_policy)
]


async def _preserve_responses(session: AsyncSession, source: MetadataSource, revision: int) -> None:
    # The source row is locked by the caller. Only carry forward an exact chain of
    # priority-only edits. Any other configuration write breaks that chain.
    if source not in _REMOTE or not revision:
        return
    key = _CACHE_PREFIX + source.value
    row = await session.get(SystemConfig, key, populate_existing=True)
    previous = _response_revision(row.value if row else None, revision)
    if row is None:
        row = SystemConfig(key=key, value_type="json")
        session.add(row)
    row.value = _ResponseRevision(policy=revision + 1, response=previous).model_dump_json()


class SourceConfigurationConflictError(ValueError):
    """Source policy was edited after the displayed revision."""


@dataclass(frozen=True)
class SourceRuntime:
    policy: SourcePolicyRead
    credential: SecretStr | None = None
    unavailable: SourceStatus | None = None
    account_admission: MetadataAccountAdmission | None = field(
        default=None, repr=False, compare=False
    )
    gcd_snapshot: GcdSnapshot | None = field(default=None, repr=False)
    explicit_token_test: bool = False


def default_policy(source: MetadataSource) -> SourcePolicyRead:
    return SourcePolicyRead(
        source=source,
        identity_namespace=source.identity_namespace,
        enabled=source in {MetadataSource.COMICVINE_LOCAL, MetadataSource.COMICVINE_API},
        priority=(list(MetadataSource).index(source) + 1) * 10,
        domain_priorities={},
        settings=SourceSettings(),
        credential_configured=False,
        revision=0,
    )


def _locg_order(value: str | None) -> LocgPriority | None:
    if value:
        try:
            return LocgPriority.model_validate_json(value)
        except ValidationError:
            # Never promote LOCG on an unreadable setting.
            return None
    return None


async def read_source_policies(session: AsyncSession) -> list[SourcePolicyRead]:
    # Read both parts of the order in one snapshot, including during a concurrent save.
    setting = select(SystemConfig.value).where(SystemConfig.key == _LOCG_PRIORITY).scalar_subquery()
    response = (
        select(SystemConfig.value)
        .where(SystemConfig.key == _CACHE_PREFIX + MetadataSourceConfig.source)
        .scalar_subquery()
    )
    records = (
        await session.execute(
            select(MetadataSourceConfig, setting, response).execution_options(
                populate_existing=True
            )
        )
    ).all()
    rows = {row.source: row for row, _, _ in records}
    revisions = {row.source: value for row, _, value in records}
    locg = _locg_order(records[0][1]) if records else None
    configured = set(
        await session.scalars(
            select(SystemConfig.key).where(
                SystemConfig.key.in_(("comicvine_api_key", _GCD_PRODUCTION_SETTING)),
                SystemConfig.value != "",
            )
        )
    )
    result = []
    for source in MetadataSource:
        policy = default_policy(source)
        row = rows.get(source.value)
        if row is not None:
            try:
                body = SourcePolicyWrite(
                    revision=row.revision,
                    enabled=row.enabled,
                    priority=row.priority,
                    domain_priorities=row.domain_priorities,
                    settings=row.settings,
                )
                _validate(source, body, gcd_api_enabled=True)
                policy = SourcePolicyRead(
                    **{
                        **policy.model_dump(),
                        **body.model_dump(exclude={"clear_credential"}),
                        "last_tested_at": row.last_tested_at,
                        "last_success_at": row.last_success_at,
                        "last_status": row.last_status,
                    }
                )
            except (ValueError, ValidationError):
                policy = policy.model_copy(
                    update={
                        "enabled": False,
                        "revision": row.revision,
                        "configuration_status": SourceStatus.INVALID_CONFIG,
                    }
                )
        if source is MetadataSource.COMICVINE_API:
            policy.credential_configured = "comicvine_api_key" in configured or bool(
                get_settings().comicvine_api_key
            )
        elif source is MetadataSource.GCD_API_V2:
            policy.credential_configured = _GCD_PRODUCTION_SETTING in configured
            if row and row.credential_secret and not policy.credential_configured:
                policy.enabled = False
                policy.last_success_at = policy.last_tested_at = policy.last_status = None
        else:
            policy.credential_configured = bool(row and row.credential_secret)
        # A refresh may filter its runtime to just one source. Keep the same
        # ordering context even when the other providers aren't being queried.
        policy.locg_priority = locg
        if source in _REMOTE and row is not None:
            cache_revision = _response_revision(revisions[source.value], row.revision)
            if cache_revision != row.revision:
                policy._response_revision = cache_revision
        result.append(policy)
    return sorted(result, key=lambda item: (item.priority, item.source.value))


async def settings_token(
    session: AsyncSession, source: MetadataSource, *, read_secret: bool
) -> tuple[int, SecretStr | None]:
    """Read the operator-selected credential with its revision, including disabled sources."""
    secret: ColumnElement[str | None]
    if source is MetadataSource.GCD_API_V2:
        # Never substitute the retired origin's credential from the source row.
        secret = (
            select(SystemConfig.value)
            .where(SystemConfig.key == _GCD_PRODUCTION_SETTING)
            .scalar_subquery()
        )
    elif source is MetadataSource.METRON_API:
        secret = MetadataSourceConfig.credential_secret.__clause_element__()
    else:
        raise ValueError("This source does not have token controls")
    query = select(MetadataSourceConfig.revision, secret).where(
        MetadataSourceConfig.source == source.value
    )
    result = (await session.execute(query)).one_or_none()
    if not result:
        return 0, None
    revision, encrypted = result
    if not read_secret or not encrypted:
        return revision, None
    if not is_encrypted(encrypted):
        raise ValueError("Invalid stored credential")
    return revision, SecretStr(decrypt_secret(encrypted))


def _validate(source: MetadataSource, body: SourcePolicyWrite, *, gcd_api_enabled: bool) -> None:
    if source is MetadataSource.GCD_API_V2 and body.enabled and not gcd_api_enabled:
        raise ValueError("GCD API is disabled by the release feature flag")
    if any(
        type(value) is not int or not 0 <= value <= 1000
        for value in body.domain_priorities.values()
    ):
        raise ValueError("Domain priorities must be integers between 0 and 1000")
    if source is MetadataSource.GCD_LOCAL and MetadataDomain.ARTWORK in body.domain_priorities:
        raise ValueError("This source does not provide artwork")
    path = body.settings.database_path
    if path is not None and (
        source is not MetadataSource.GCD_LOCAL
        or not PurePosixPath(path).is_absolute()
        or ".." in PurePosixPath(path).parts
        or "\x00" in path
    ):
        raise ValueError("Only GCD Local accepts an absolute database candidate path")
    if body.credential is not None and body.clear_credential:
        raise ValueError("Choose a replacement credential or clear it, not both")
    if (body.credential is not None or body.clear_credential) and source in {
        MetadataSource.COMICVINE_LOCAL,
        MetadataSource.GCD_LOCAL,
    }:
        raise ValueError("A local source does not accept credentials")
    if body.credential is not None:
        token = body.credential.get_secret_value()
        if (
            not token
            or len(token) > 4096
            or token.startswith("enc:")
            or any(char.isspace() for char in token)
        ):
            raise ValueError("Enter a non-empty provider token, not an encrypted value")


async def save_source_policy(
    session: AsyncSession,
    source: MetadataSource,
    body: SourcePolicyWrite,
    *,
    gcd_api_enabled: bool = False,
) -> SourcePolicyRead:
    _validate(source, body, gcd_api_enabled=gcd_api_enabled)
    encrypted = (
        encrypt_secret(body.credential.get_secret_value()) if body.credential is not None else None
    )
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(
            update(MetadataSourceConfig)
            .where(false())
            .values(revision=MetadataSourceConfig.revision)
        )
    try:
        async with session.begin_nested():
            row = await session.scalar(
                select(MetadataSourceConfig)
                .where(MetadataSourceConfig.source == source.value)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (row.revision if row else 0) != body.revision:
                raise SourceConfigurationConflictError(
                    "Source settings changed; reload before saving"
                )
            if row is None:
                row = MetadataSourceConfig(source=source.value)
                session.add(row)
            elif (
                body.credential is None
                and not body.clear_credential
                and row.enabled == body.enabled
                and row.settings == body.settings.model_dump(exclude_none=True)
                and (
                    row.priority != body.priority or row.domain_priorities != body.domain_priorities
                )
            ):
                await _preserve_responses(session, source, body.revision)
            row.enabled, row.priority = body.enabled, body.priority
            row.domain_priorities = {
                key.value: value for key, value in body.domain_priorities.items()
            }
            row.settings = body.settings.model_dump(exclude_none=True)
            row.revision = body.revision + 1
            row.last_status = None
            row.last_tested_at = row.last_success_at = None
            if source is MetadataSource.COMICVINE_API:
                if body.credential is not None or body.clear_credential:
                    await save_comicvine_api_key(
                        session, body.credential.get_secret_value() if body.credential else ""
                    )
            elif source is MetadataSource.GCD_API_V2 and (
                encrypted is not None or body.clear_credential
            ):
                token_row = await session.get(
                    SystemConfig, _GCD_PRODUCTION_SETTING, populate_existing=True
                )
                if encrypted is not None:
                    if token_row is None:
                        session.add(
                            SystemConfig(
                                key=_GCD_PRODUCTION_SETTING, value_type="secret", value=encrypted
                            )
                        )
                    else:
                        token_row.value = encrypted
                elif token_row is not None:
                    await session.delete(token_row)
                row.credential_secret = None
            elif encrypted is not None or body.clear_credential:
                row.credential_secret = encrypted if encrypted is not None else None
            await session.flush()
    except IntegrityError as exc:
        raise SourceConfigurationConflictError(
            "Source settings changed; reload before saving"
        ) from exc
    return next(item for item in await read_source_policies(session) if item.source is source)


async def load_source_runtime(
    session: AsyncSession,
    *,
    gcd_api_enabled: bool,
    sources: frozenset[MetadataSource] | None = None,
) -> list[SourceRuntime]:
    """Load configuration only. Disabled and flagged sources never decrypt secrets."""
    from pullbox.services.gcd_local_activation import active_snapshot
    from pullbox.services.metadata_account_admission import source_account_admission

    admission = source_account_admission(session, gcd_api_enabled=gcd_api_enabled)
    policies = await read_source_policies(session)
    rows = {row.source: row for row in await session.scalars(select(MetadataSourceConfig))}
    result = []
    for policy in policies:
        if sources is not None and policy.source not in sources:
            continue
        status = policy.configuration_status
        if policy.source is MetadataSource.GCD_API_V2 and not gcd_api_enabled:
            status = SourceStatus.FEATURE_DISABLED
        elif not policy.enabled:
            status = status or SourceStatus.DISABLED
        credential = None
        gcd_snapshot = None
        if status is None:
            try:
                if policy.source is MetadataSource.COMICVINE_API:
                    token = await get_comicvine_api_key(session)
                    credential = SecretStr(token) if token else None
                elif policy.source in {MetadataSource.METRON_API, MetadataSource.GCD_API_V2}:
                    if policy.source is MetadataSource.GCD_API_V2:
                        token_row = await session.get(
                            SystemConfig, _GCD_PRODUCTION_SETTING, populate_existing=True
                        )
                        encrypted = token_row.value if token_row else None
                    else:
                        row = rows.get(policy.source.value)
                        encrypted = row.credential_secret if row else None
                    if encrypted and not is_encrypted(encrypted):
                        raise ValueError("Source credential is not encrypted")
                    token = decrypt_secret(encrypted) if encrypted else ""
                    credential = SecretStr(token) if token else None
                elif policy.source is MetadataSource.GCD_LOCAL:
                    gcd_snapshot = await active_snapshot(session)
                    if gcd_snapshot is None or gcd_snapshot.path != policy.settings.database_path:
                        status = SourceStatus.UNCONFIGURED
                        gcd_snapshot = None
            except ValueError:
                status = SourceStatus.INVALID_CONFIG
        result.append(SourceRuntime(policy, credential, status, admission, gcd_snapshot))
    return result


async def record_source_health(
    session: AsyncSession,
    source: MetadataSource,
    revision: int,
    outcome: SourceOutcome,
    checked_at: datetime,
) -> bool:
    """Apply only to the tested configuration, never over a newer probe."""
    if outcome.source is not source:
        raise ValueError("Health outcome belongs to another metadata source")
    result = await session.execute(
        update(MetadataSourceConfig)
        .where(
            MetadataSourceConfig.source == source.value,
            MetadataSourceConfig.revision == revision,
            or_(
                MetadataSourceConfig.last_tested_at.is_(None),
                MetadataSourceConfig.last_tested_at <= checked_at,
            ),
        )
        .values(
            last_tested_at=checked_at,
            last_status=outcome.status.value,
            last_success_at=checked_at
            if outcome.status is SourceStatus.OK
            else MetadataSourceConfig.last_success_at,
        )
        .returning(MetadataSourceConfig.id)
    )
    return result.scalar_one_or_none() is not None


async def _save_locg_order(session: AsyncSession, body: SourcePriorityWrite) -> None:
    # Keep the five registered sources on their existing 10-point scale.
    # An older client can reorder those five without losing LOCG's position.
    existing = await session.get(SystemConfig, _LOCG_PRIORITY, populate_existing=True)
    if "locg" in body.order:
        order = LocgPriority(
            priority=body.order.index("locg") * 10 + 5,
            domain_priorities={
                domain: items.index("locg") * 10 + 5
                for domain, items in body.domain_orders.items()
                if "locg" in items
            },
        )
    elif existing and (previous := _locg_order(existing.value)):
        order = LocgPriority(
            priority=previous.priority,
            domain_priorities={
                key: value
                for key, value in previous.domain_priorities.items()
                if key in body.domain_orders
            },
        )
    else:
        return
    if existing is None:
        existing = SystemConfig(key=_LOCG_PRIORITY, value_type="json")
        session.add(existing)
    existing.value = order.model_dump_json()


def _registered_rank(order: list[PrioritySource], source: MetadataSource) -> int:
    return ([item for item in order if item != "locg"].index(source) + 1) * 10


async def save_source_priorities(
    session: AsyncSession, body: SourcePriorityWrite
) -> list[SourcePolicyRead]:
    """Save one revision-checked global and domain ordering transaction."""
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(
            update(MetadataSourceConfig)
            .where(false())
            .values(revision=MetadataSourceConfig.revision)
        )
    try:
        async with session.begin_nested():
            rows = {
                row.source: row
                for row in await session.scalars(
                    select(MetadataSourceConfig)
                    .order_by(MetadataSourceConfig.source)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            }
            for source, revision in body.revisions.items():
                row = rows.get(source.value)
                if (row.revision if row else 0) != revision:
                    raise SourceConfigurationConflictError(
                        "Source settings changed; reload before saving"
                    )
            # This setting shares the same transaction and all five revision checks.
            await _save_locg_order(session, body)
            # Missing default rows follow the same lock order as existing rows.
            for source in sorted(MetadataSource):
                row = rows.get(source.value)
                await _preserve_responses(session, source, body.revisions[source])
                if row is None:
                    row = MetadataSourceConfig(
                        source=source.value, enabled=default_policy(source).enabled
                    )
                    session.add(row)
                row.priority = _registered_rank(body.order, source)
                row.domain_priorities = {
                    domain.value: _registered_rank(order, source)
                    for domain, order in body.domain_orders.items()
                    if source in order
                }
                row.revision = body.revisions[source] + 1
            await session.flush()
    except IntegrityError as exc:
        raise SourceConfigurationConflictError(
            "Source settings changed; reload before saving"
        ) from exc
    return await read_source_policies(session)
