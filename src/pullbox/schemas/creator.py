"""Private, person-identified billing. Never infer an identity from display text."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from pullbox.core.featured_names import resource_id
from pullbox.schemas.metadata_credits import MetadataCredit

type PersonId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,31}$")]
type Scope = Literal["issue", "story", "cover", "production", "preview", "supplement"]
type Name = Annotated[str, Field(min_length=1, max_length=255)]


class CreatorDetails(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    external_id: PersonId
    name: Name
    aliases: list[Name] = Field(default_factory=list, max_length=128)
    biography: str | None = Field(default=None, max_length=20000)
    resource_url: str | None = Field(default=None, max_length=2048)
    image_url: str | None = Field(default=None, max_length=2048)
    cv_id: PersonId | None = None
    gcd_id: PersonId | None = None


class CreatorEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    person_id: PersonId
    name: Name
    credited_as: Name
    role: str = Field(max_length=100)
    raw_role: str = Field(max_length=100)
    scope: Scope
    content_external_id: Name | None = None
    credit_id: PersonId | None = None
    name_id: PersonId | None = None
    role_id: PersonId | None = None
    # Transient proof for legacy GCD rows. The original note stays on ContentCredit.
    page_assignment: Name | None = Field(default=None, exclude_if=lambda v: v is None)
    resource_url: str | None = Field(default=None, max_length=2048)
    image_url: str | None = Field(default=None, max_length=2048, exclude_if=lambda v: v is None)


def billing(
    person: object,
    name: object,
    raw: object,
    *,
    scope: Scope = "issue",
    role_id: object = None,
    content: str | None = None,
    url: str | None = None,
    image: str | None = None,
) -> tuple[CreatorEvidence, ...]:
    key = resource_id(person)
    if not key or not isinstance(name, str) or not isinstance(raw, str) or len(raw) > 100:
        return ()
    roles = raw.split(",")
    if {r.strip().casefold() for r in roles} == {"assistant", "editor"}:
        roles = [raw]
    try:
        result = []
        for label in roles:
            credit = MetadataCredit(name=name, role=label)
            kind: Scope = scope
            if scope == "issue" and (credit.role == "cover" or credit.role.startswith("cover ")):
                kind = "cover"
            result.append(
                CreatorEvidence(
                    person_id=key,
                    name=credit.name,
                    credited_as=credit.name,
                    role=credit.role,
                    raw_role=label.strip(),
                    role_id=resource_id(role_id),
                    scope=kind,
                    content_external_id=content,
                    resource_url=url,
                    image_url=image,
                )
            )
        return tuple(result)
    except ValueError:
        # Optional evidence must not invalidate an otherwise usable issue.
        return ()
