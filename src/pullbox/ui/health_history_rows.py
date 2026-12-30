"""Shared health history row presenter helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pullbox.core.health_schedule import PROVIDERS
from pullbox.services.health_signals import signal_label
from pullbox.ui.health_data import _parse_health_details_json
from pullbox.ui.health_presenters import (
    HealthHistoryRowView,
    _health_pill_tone,
    _health_response_label,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from pullbox.models.health import HealthCheckResult


def build_health_history_rows(
    rows: Sequence[HealthCheckResult],
    *,
    key_prefix: str,
    current_time: datetime,
    relative_time_label: Callable[[datetime, datetime], str],
) -> tuple[HealthHistoryRowView, ...]:
    """Map health result rows to reusable history row presenters."""
    return tuple(
        HealthHistoryRowView(
            key=f"{key_prefix}-{row.id}",
            time_label=relative_time_label(row.checked_at, current_time),
            check_name=(
                PROVIDERS[row.check_name][1]
                if row.check_name in PROVIDERS
                else str(row.check_name).replace("_", " ").title()
            ),
            status_label=signal_label(
                _parse_health_details_json(getattr(row, "details_json", None)),
                str(row.status.value),
            ),
            pill_tone=_health_pill_tone(str(row.status.value)),
            response_label=_health_response_label(row.response_time_ms),
        )
        for row in rows
    )
