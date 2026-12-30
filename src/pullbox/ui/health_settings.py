"""Read-only Settings links to the same saved checks displayed by Health."""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.health import HealthCurrentStatus
from pullbox.services.direct_host_settings import DirectHostSettingRead
from pullbox.services.direct_provider_registration import DirectProviderRecord
from pullbox.services.health_metadata import SOURCE_LABELS
from pullbox.services.health_signals import direct_signal, parse_health_details, signal_label
from pullbox.ui.health_check_items import build_health_checks_from_details
from pullbox.ui.health_data import _load_latest_health_subject_summary_rows
from pullbox.ui.health_presenters import _health_pill_tone


@dataclass(frozen=True)
class HealthLink:
    href: str
    label: str = "Not checked"
    tone: str = "pill-neutral"
    checked_at: datetime | None = None


async def subject_links(session: AsyncSession, component: str) -> dict[str, HealthLink]:
    rows = await _load_latest_health_subject_summary_rows(session, component)
    return {
        key: HealthLink(
            f"/health/{component}/{key}",
            signal_label(
                parse_health_details(row.details_json),
                "Not checked" if row.status.value == "unknown" else row.status.value,
            ),
            _health_pill_tone(row.status.value),
            row.checked_at,
        )
        for key, row in rows.items()
        if key.isdecimal() or key in {"prowlarr", "jackett"}
    }


def direct_link(config: DirectHostSettingRead | DirectProviderRecord) -> HealthLink:
    state, at = direct_signal(config, datetime.now(UTC))
    key = (
        f"direct-provider:{config.id}"
        if isinstance(config, DirectProviderRecord)
        else f"artifact-host:{config.host_kind.value}"
    )
    return HealthLink(
        f"/health/download_clients#health-{key}",
        signal_label(state.details(), state.value),
        _health_pill_tone(state.severity.value),
        at,
    )


async def metadata_links(session: AsyncSession) -> dict[str, HealthLink]:
    rows = await session.scalars(
        select(HealthCurrentStatus).where(
            HealthCurrentStatus.is_summary.is_(True),
            HealthCurrentStatus.subject_key_norm == "",
            HealthCurrentStatus.component.in_(("comicvine", "metadata")),
        )
    )
    links = {
        key: HealthLink("/health/comicvine" if key == "comicvine_api" else "/health/metadata")
        for key in SOURCE_LABELS
    }
    for row in rows:
        details = parse_health_details(row.details_json)
        if row.component == "comicvine":
            links["comicvine_api"] = HealthLink(
                "/health/comicvine",
                signal_label(details, row.status.value),
                _health_pill_tone(row.status.value),
                row.checked_at,
            )
            continue
        for item in build_health_checks_from_details(details):
            if item.key in links and item.key != "comicvine_api":
                links[item.key] = HealthLink(
                    f"/health/metadata#health-{item.key}",
                    item.status_label,
                    item.pill_tone,
                    row.checked_at,
                )
    return links
