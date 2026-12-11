"""Only descriptive fields may be overridden by the local Story Arc editor."""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ArcEditorPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1, strict=True)
    title: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=200000)
    publisher: str | None = Field(default=None, max_length=255)

    @field_validator("title", "publisher", "description")
    @classmethod
    def clean_text(cls, value: str | None) -> str | None:
        if value and any(ord(c) < 32 and c not in "\t\r\n" for c in value):
            raise ValueError("Unsupported control character")
        return (value or "").strip() or None

    @field_validator("title")
    @classmethod
    def require_title(cls, value: str | None) -> str:
        if not value:
            raise ValueError("Title cannot be blank")
        return " ".join(value.split())


class ArcEditorState(BaseModel):
    revision: int
    title: str
    description: str | None
    publisher: str | None
    title_locked: bool
    protected_fields: list[str]
