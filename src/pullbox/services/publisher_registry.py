"""One publisher lookup for catalog imports, editors, refresh and story arcs."""

import json
import unicodedata
from dataclasses import dataclass

from sqlalchemy import false, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.publisher_names import BUILTINS, PublisherNames, key, label
from pullbox.models import Publisher
from pullbox.models.config import SystemConfig

ALIAS_KEY = "metadata_publisher_aliases"


async def lock_registry(session: AsyncSession) -> None:
    # Publishers have no unique normalized-name column. Serialize first use
    # across workers, including edits to the alias map, until transaction end.
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(select(func.pg_advisory_xact_lock(0x50554C4C, 0x5055424C)))
    else:
        await session.execute(update(Publisher).where(false()).values(name=Publisher.name))


async def custom_aliases(session: AsyncSession) -> dict[str, str]:
    raw = await session.scalar(select(SystemConfig.value).where(SystemConfig.key == ALIAS_KEY))
    return parse_aliases(raw)


def parse_aliases(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    aliases = json.loads(raw)
    if not isinstance(aliases, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in aliases.items()
    ):
        raise ValueError("Invalid publisher aliases in Metadata settings.")
    return aliases


def alias_rules(raw: str | None) -> PublisherNames:
    return PublisherNames({key(k): v for k, v in parse_aliases(raw).items()})


async def publisher_names(session: AsyncSession) -> PublisherNames:
    return alias_rules(
        await session.scalar(select(SystemConfig.value).where(SystemConfig.key == ALIAS_KEY))
    )


@dataclass(frozen=True)
class PublisherMatch:
    name: str
    id: int | None
    imprint: str | None


async def resolve_publisher(
    session: AsyncSession,
    name: str,
    *,
    current_id: int | None = None,
    comicvine_id: int | None = None,
    create: bool = False,
) -> PublisherMatch:
    if comicvine_id is not None and (
        type(comicvine_id) is not int or not 1 <= comicvine_id <= 2147483647
    ):
        raise ValueError("Invalid Comic Vine publisher ID.")
    if not label(name) or len(label(name)) > 255:
        raise ValueError("Enter a publisher name of 1 to 255 characters.")
    if create:
        await lock_registry(session)
    names = await publisher_names(session)
    full, imprint = names.split(name)
    rows = (
        await session.execute(select(Publisher.id, Publisher.name, Publisher.comicvine_id))
    ).all()
    if current_id is not None:
        previous = next((row for row in rows if row.id == current_id), None)
        if (
            previous
            and previous.name == name
            and (comicvine_id is None or previous.comicvine_id == comicvine_id)
        ):
            return PublisherMatch(previous.name, previous.id, None)
    matches = [
        row for row in rows if names.same(row.name, full) and names.split(row.name)[1] is None
    ]
    if comicvine_id is not None:
        exact = next((row for row in rows if row.comicvine_id == comicvine_id), None)
        if exact:
            if matches and exact not in matches:
                raise ValueError("The publisher ID and name identify different publishers.")
            return PublisherMatch(exact.name, exact.id, imprint)
    current = next((row for row in matches if row.id == current_id), None)
    if matches:
        verified = {row.comicvine_id for row in matches if row.comicvine_id is not None}
        if (comicvine_id is not None and verified) or (len(verified) > 1 and not current):
            raise ValueError("Conflicting publisher IDs. Review the publisher before continuing.")
        preferred = [row for row in matches if row.name == full] or matches
        if not current and len(preferred) != 1:
            raise ValueError(
                "Multiple matching publishers. Review the publisher before continuing."
            )
        owner = current or preferred[0]
        return PublisherMatch(owner.name, owner.id, imprint)
    if not create:
        return PublisherMatch(full, None, imprint)
    publisher = Publisher(name=full, comicvine_id=comicvine_id)
    session.add(publisher)
    await session.flush()
    return PublisherMatch(full, publisher.id, imprint)


async def publisher_choices(session: AsyncSession) -> list[tuple[str, str]]:
    names = set(BUILTINS.values())
    standard = PublisherNames()
    for publisher in await session.scalars(select(Publisher.name)):
        parent, imprint = standard.split(publisher)
        if parent and not imprint:
            names.add(parent)
    return [(name, name) for name in sorted(names, key=key)]


async def ensure_publisher(
    session: AsyncSession, name: str, *, current_id: int | None = None
) -> int:
    match = await resolve_publisher(session, name, current_id=current_id, create=True)
    assert match.id is not None
    return match.id


async def edit_alias(
    session: AsyncSession,
    alias: str,
    target: str | None,
) -> None:
    """Change future spelling resolution, never merge or rename existing rows."""
    await lock_registry(session)
    existing = await custom_aliases(session)
    found = next((item for item in existing if key(item) == key(alias)), None)
    if target is None:
        if found is None:
            raise ValueError("This alias no longer exists.")
        del existing[found]
    else:
        for item in (alias, target):
            if (
                not 1 <= len(label(item)) <= 255
                or label(item) in {".", ".."}
                or any(c in "/\\" or unicodedata.category(c).startswith("C") for c in item)
            ):
                raise ValueError(
                    "Use a publisher name without path separators or control characters."
                )
        defaults = PublisherNames()
        if found or key(alias) in BUILTINS or defaults.split(alias)[1]:
            raise ValueError("That publisher spelling is already reserved.")
        if (
            key(alias) == key(target)
            or any(key(alias) == key(v) or key(target) == key(k) for k, v in existing.items())
            or defaults.split(target)[1]
        ):
            raise ValueError("Choose a distinct publisher, not another alias or an imprint.")
        if (await resolve_publisher(session, alias)).id is not None:
            raise ValueError(
                "That name already belongs to a library publisher. No records were merged."
            )
        full = defaults.split(target)[0]
        owner = await resolve_publisher(session, full)
        if not owner.id and key(full) not in BUILTINS:
            raise ValueError("Choose an existing library publisher or a standard publisher name.")
        existing[label(alias)] = BUILTINS.get(key(full), owner.name)
    config = await session.get(SystemConfig, ALIAS_KEY, populate_existing=True)
    if config is None:
        config = SystemConfig(key=ALIAS_KEY, value_type="json")
        session.add(config)
    config.value = json.dumps(existing, sort_keys=True)
    await session.flush()
