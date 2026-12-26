"""Safe, per-download recovery decisions. A retry can resolve more than one hold."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from pullbox.models.download import DownloadHistory


@dataclass(frozen=True)
class RecoveryEvent:
    label: str
    reason: str
    at: datetime


_ACTIONS = {
    "automatic": "Reconnected automatically",
    "manual": "Reconnected manually",
    "cleared": "Hold cleared",
}
_REASONS = {
    "torrent_hash": "The torrent hash matched.",
    "submission_reference": "The client returned the original submission reference.",
    "title_only": "You selected a transfer that matched by title only.",
    "user_cleared": "You released the local hold. No cancellation or new request was sent.",
}


def record_recovery(
    row: DownloadHistory,
    action: Literal["automatic", "manual", "cleared"],
    *,
    verified: bool = False,
) -> None:
    """Save only the evidence category, never the actual client identifiers."""
    if action == "cleared":
        reason = "user_cleared"
    elif verified:
        reason = "torrent_hash" if row.download_client.is_torrent else "submission_reference"
    elif action == "manual":
        reason = "title_only"
    else:
        raise ValueError("Automatic recovery requires a verified match")
    row.recovery_history = [
        *(row.recovery_history or []),
        {"action": action, "reason": reason, "at": datetime.now(UTC).isoformat()},
    ]


def recovery_events(row: DownloadHistory) -> list[RecoveryEvent]:
    """Newest first, using only recognized labels and timestamped decisions."""
    events = []
    for entry in reversed(row.recovery_history or []):
        try:
            label = _ACTIONS[entry["action"]]
            reason = _REASONS[entry["reason"]]
            at = datetime.fromisoformat(entry["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if at.tzinfo is not None:
            events.append(RecoveryEvent(label, reason, at))
    return events
