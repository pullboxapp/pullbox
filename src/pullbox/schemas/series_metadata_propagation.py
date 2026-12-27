"""Bounded server-owned approvals for a single series' managed comic files."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

type PropagationField = Literal[
    "title",
    "publisher",
    "language",
    "genres",
    "format",
    "sort_title",
    "year_start",
    "volume",
    "volume_count",
    "publication_titles",
]


class PropagationReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    fields: frozenset[PropagationField] = Field(min_length=1, max_length=10)


class PropagationApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    issue_ids: list[Annotated[int, Field(gt=0, lt=2**63, strict=True)]] = Field(
        min_length=1, max_length=10000
    )


class PropagationRetry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    job_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class SyncSizeRequest(PropagationRetry):
    issue_id: int = Field(gt=0, lt=2**63, strict=True)
    include_rescan: bool = Field(default=False, strict=True)


class SyncSizeReview(BaseModel):
    """Server evidence for the exact managed file and rendered metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    limit_bytes: int = Field(gt=0, lt=2**63, strict=True)
    expanded_bytes: int = Field(gt=0, lt=2**63, strict=True)
    target_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    review_key: str = Field(pattern=r"^[a-f0-9]{64}$")


class _PropagationIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    issue_id: int = Field(gt=0, strict=True)
    label: str = Field(max_length=500)


class PropagationReceipt(_PropagationIssue):
    outcome: Literal["written", "current"]


class SyncSibling(_PropagationIssue):
    """Report-only reference to a sibling, never a write target."""

    item_id: str = Field(min_length=1, max_length=64)
    file_id: int = Field(gt=0, strict=True)
    rescan_key: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )


class PropagationTarget(_PropagationIssue):
    rescan_key: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$", exclude_if=lambda v: v is None
    )
    file_id: int | None = Field(default=None, gt=0, strict=True, exclude_if=lambda v: v is None)
    review_key: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    operation_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class PropagationPlan(PropagationReview):
    series_id: int = Field(gt=0, strict=True)
    series_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    mode: Literal["preview", "write", "sync"]
    previous_xml: dict[str, str] | None = Field(default=None, exclude_if=lambda v: v is None)
    # A refresh inspects all shared fields but can update only changed library values.
    refresh_paths: frozenset[str] | None = Field(default=None, exclude_if=lambda v: v is None)
    targets: tuple[PropagationTarget, ...] = Field(min_length=1, max_length=10000)
    # Report-only receipts. No review key or operation ID can authorize another write.
    previous_results: tuple[PropagationReceipt, ...] = Field(default=(), max_length=10000)
    size_approval: SyncSizeReview | None = Field(default=None, exclude_if=lambda v: v is None)
    remember_size: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    include_rescan: bool = Field(default=False, strict=True, exclude_if=lambda v: not v)
    sync_siblings: tuple[SyncSibling, ...] = Field(
        default=(), max_length=9999, exclude_if=lambda v: not v
    )
