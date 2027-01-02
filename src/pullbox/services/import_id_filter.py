"""Bounded SQL parameters for large Import review selections."""

from collections.abc import Collection

from sqlalchemy import JSON, BigInteger, Select, bindparam, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession


def selection_ids(
    session: AsyncSession, ids: Collection[int]
) -> Collection[int] | Select[tuple[int]]:
    """Keep small IN lists cheap; send large sets in one parameter, not one per ID."""
    if len(ids) <= 500:
        return ids

    # Splitting IN lists with OR still exceeds the per-statement parameter limit.
    # Keep the exact selection in one query and the caller's transaction.
    if session.get_bind().dialect.name == "postgresql":
        array = bindparam(None, list(ids), type_=ARRAY(BigInteger))
        return select(func.unnest(array, type_=BigInteger))

    values = func.json_each(bindparam(None, list(ids), type_=JSON)).table_valued("value")
    return select(values.c.value)
