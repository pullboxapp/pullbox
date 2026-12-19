"""Issue evidence belongs to a series link or a confirmed standalone edition."""

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column


class RegistryOwner:
    identity_id: Mapped[int] = mapped_column(
        ForeignKey("issue_external_identities.id", ondelete="CASCADE")
    )
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("series_external_identities.id", ondelete="CASCADE"), index=True
    )
    edition_event_id: Mapped[int | None] = mapped_column(
        ForeignKey("issue_identity_events.id", ondelete="CASCADE")
    )
    edition_series_id: Mapped[int | None] = mapped_column(
        ForeignKey("series.id", ondelete="CASCADE")
    )
    edition_revision: Mapped[int | None]
    edition_parent_external_id: Mapped[str | None] = mapped_column(String(32))


def owner_check(name: str) -> CheckConstraint:
    return CheckConstraint(
        "(parent_id IS NOT NULL AND edition_event_id IS NULL AND edition_series_id IS NULL "
        "AND edition_revision IS NULL AND edition_parent_external_id IS NULL) OR "
        "(parent_id IS NULL AND edition_event_id IS NOT NULL AND edition_series_id IS NOT NULL "
        "AND edition_revision IS NOT NULL AND edition_parent_external_id IS NOT NULL)",
        name=name,
    )
