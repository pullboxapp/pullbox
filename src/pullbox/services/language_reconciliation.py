"""Preview and apply equivalent Series language spellings to the library only."""

import hashlib
import json
from dataclasses import asdict, dataclass
from itertools import batched

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.languages import LANGUAGE_OPTIONS, language_code, language_label
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Series
from pullbox.models.metadata_baseline import SeriesMetadataBaseline as Baseline
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    save_metadata_baselines,
    verified_baseline_identities,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope

_CODES = tuple(code for code, _ in LANGUAGE_OPTIONS)


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="reconcile-series-language-v1")


@dataclass(frozen=True)
class Change:
    id: int
    title: str
    current: str
    proposed: str
    revision: int
    reason: str


@dataclass(frozen=True)
class Preview:
    records: tuple[Change, ...]

    @property
    def ready_ids(self) -> list[str]:
        return [str(row.id) for row in self.records if not row.reason]

    def fingerprint(self) -> str:
        changes = [asdict(row) for row in self.records if not row.reason]
        return hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()

    def confirmation(self, user_id: int) -> str:
        return _signer().dumps([user_id, self.fingerprint()])


async def preview(session: AsyncSession) -> Preview:
    ids = await session.scalars(
        select(Series.id)
        .where(Series.language.is_not(None), Series.language.not_in([*_CODES, ""]))
        .order_by(Series.sort_title, Series.id)
    )
    changes = []
    for batch in batched(ids, 200):
        changes.extend(await _check(session, batch))
    return Preview(tuple(changes))


async def _check(
    session: AsyncSession,
    ids: tuple[int, ...],
    writes: list[MetadataBaselineWrite] | None = None,
) -> list[Change]:
    query = (
        select(Series.id, Series.title, Series.language, Baseline.revision, Baseline.snapshot_json)
        .outerjoin(Baseline, Baseline.series_id == Series.id)
        .where(Series.id.in_(ids))
        .order_by(Series.id)
    )
    if writes is not None:
        query = query.with_for_update(of=Series)
    rows = {row.id: row for row in await session.execute(query)}
    links = await verified_baseline_identities(session, Kind.SERIES, ids)
    changes = []
    for sid in ids:
        row = rows.get(sid)
        if not row or not row.language:
            continue
        code = language_code(row.language)
        if code == row.language:
            continue
        reason = ""
        if not code:
            reason = "No unambiguous two-letter language code."
        else:
            try:
                saved = MetadataSnapshot.model_validate_json(row.snapshot_json or "")
            except ValueError:
                reason = "No verifiable saved metadata."
            else:
                origin = next((o for o in saved.origins if o.field == "language"), None)
                if origin and origin.user_override:
                    reason = "The language is locked."
                elif (
                    not origin
                    or saved.entity_kind != Kind.SERIES
                    or language_code(saved.values.language) != code
                ):
                    reason = "The saved language differs or has no source."
                elif set(saved.identities) != links[sid]:
                    reason = "The verified provider links have changed."
                elif writes is not None:
                    values = saved.values.model_copy(update={"language": code})
                    snapshot = saved.model_copy(update={"values": values})
                    writes.append(MetadataBaselineWrite(sid, snapshot, row.revision))
        changes.append(
            Change(
                sid,
                row.title,
                row.language,
                language_label(code) if code else "",
                row.revision or 0,
                reason,
            )
        )
    return changes


async def apply(session: AsyncSession, user_id: int, token: str, selected: list[str]) -> int:
    try:
        proof = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid or expired language preview.") from exc
    plan = await preview(session)
    wanted = set(selected)
    if (
        not wanted
        or len(wanted) != len(selected)
        or not wanted.issubset(plan.ready_ids)
        or proof != [user_id, plan.fingerprint()]
    ):
        raise ValueError("Invalid or stale language selection.")
    approved = {row.id: row for row in plan.records if str(row.id) in wanted}
    async with metadata_write_scope(session):
        for batch in batched(sorted(approved), 200):
            writes: list[MetadataBaselineWrite] = []
            checked = await _check(session, batch, writes)
            if checked != [approved[sid] for sid in batch] or len(writes) != len(batch):
                raise ValueError("The selected languages changed.")
            for write in writes:
                await session.execute(
                    update(Series)
                    .where(Series.id == write.local_id)
                    .values(language=write.snapshot.values.language)
                )
            await save_metadata_baselines(session, writes, workflow="reconcile")
    return len(wanted)
