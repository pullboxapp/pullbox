"""Explicit issue-only provider removal. Never accept a projection from the browser."""

from pydantic import BaseModel, ConfigDict, Field

from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace


class UnlinkRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    namespace: IdentityNamespace
    external_id: str = Field(pattern=r"^[1-9][0-9]{0,254}$")


class UnlinkApproval(UnlinkRequest):
    review_key: str = Field(pattern=r"^[0-9a-f]{64}$")


class UnlinkIntent(BaseModel):
    """The reviewed operation, including any dependent crosswalks, for recovery."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    actor_id: int = Field(gt=0)
    removed: tuple[ExternalIdentityRef, ...] = Field(min_length=1)
    cleared: tuple[str, ...]
    replaced: tuple[str, ...]
    preserved: tuple[str, ...]
    stories: tuple[int, ...]
    evidence: str = Field(pattern=r"^[0-9a-f]{64}$")


class UnlinkReplacement(BaseModel):
    field: str
    source: str
    value: str


class UnlinkPreview(BaseModel):
    removed: tuple[ExternalIdentityRef, ...]
    cleared: tuple[str, ...]
    replaced: tuple[str, ...]
    replacements: tuple[UnlinkReplacement, ...]
    preserved: tuple[str, ...]
    stories: int
    file_name: str | None
    documents: tuple[str, ...]
    review_key: str
