"""Library classification of issue summary text, not its origin or format."""

from enum import StrEnum


class SummaryType(StrEnum):
    SYNOPSIS = "synopsis"
    SOLICITATION = "solicitation"
