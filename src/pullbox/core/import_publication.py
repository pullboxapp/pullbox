"""Import-time observations, independent of matching, naming and ownership."""

import re
from dataclasses import dataclass
from functools import lru_cache

from pullbox.core.publication import binding_options, normalize
from pullbox.core.release_parser import release_type_markers
from pullbox.models.issue import IssueType
from pullbox.schemas.publication import PublicationFacts

_EXPLICIT_STANDARD_ISSUE_RE = re.compile(
    r"(?:^|[\s._-])issues?\s*(?:#|no\.?)?\s*[+-]?\d+(?:\.\d+)?[A-Za-z]?\b",
    re.IGNORECASE,
)
_ORDINAL = re.compile(
    r"\b(vol(?:ume)?\.?|book)\s*(\d{1,6}|one|two|three|four|five|six|seven|eight|nine|ten)\b", re.I
)
_BINDING_TYPES = {IssueType.TPB, IssueType.HC}
_LABEL_TYPES = {
    "print": IssueType.ISSUE,
    "standard": IssueType.ISSUE,
    "issue": IssueType.ISSUE,
    "single issue": IssueType.ISSUE,
    "volume": IssueType.VOLUME,
    "vol": IssueType.VOLUME,
}


class ImportFacts(PublicationFacts):
    binding_options: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PublicationHint:
    issue_type: IssueType | None
    facts: PublicationFacts


def explicit_standard_issue(filename: str) -> bool:
    """Do not mistake e.g. 'Issue 2 - Special Selection' for a special."""
    return _EXPLICIT_STANDARD_ISSUE_RE.search(filename) is not None


@lru_cache(maxsize=1024)
def publication_hint(
    text: str, *, label: bool = False, binding: str | None = None
) -> PublicationHint:
    """Use one import vocabulary, but only accept bare enum names in structured fields."""
    text = text.replace("_", " ").strip()
    if label:
        text = text.replace("-", " ")
    kinds = dict(release_type_markers(text))
    if label and text.casefold() in _LABEL_TYPES:
        kinds[_LABEL_TYPES[text.casefold()]] = text
    # Preserve what this is (e.g. OGN) independently from how it is bound.
    primary = next(
        (k for k in kinds if k not in _BINDING_TYPES and k != IssueType.VOLUME),
        next(iter(kinds), None),
    )
    if not kinds and not label and not binding and not _ORDINAL.search(text):
        return PublicationHint(None, PublicationFacts())
    ordinal = None
    if match := _ORDINAL.search(text):
        number = match[2]
        if number.isdigit():
            number = str(int(number))
        if not (number.isdigit() and 1800 <= int(number) <= 2199):
            ordinal = f"{match[1]} {number}"
    markers = tuple(
        "one shot" if k == IssueType.ONE_SHOT else value.replace(".", " ")
        for k, value in kinds.items()
    )
    facts = normalize(
        title=ordinal, label=text if label else None, markers=markers, binding=binding
    )
    if primary == IssueType.VOLUME and label and text.casefold() in {"volume", "vol"}:
        facts = facts.model_copy(update={"volume_designation": "volume"})
    # A source may mention both bindings. Preserve the alternatives without
    # deciding which printing the user owns.
    options = binding_options(binding)
    options |= (binding_options(text) if label else set()) or binding_options(" ".join(markers))
    if len(options) > 1:
        facts = ImportFacts(
            **facts.model_dump(exclude={"binding"}), binding_options=tuple(sorted(options))
        )
    return PublicationHint(primary, facts)


def sidecar_type_applies(current: IssueType, default: IssueType) -> bool:
    """A series-wide default may fill a gap but not erase a specific file type."""
    if current == IssueType.ISSUE or current == default:
        return True
    if default in {IssueType.ISSUE, IssueType.VOLUME}:
        return False
    if default in _BINDING_TYPES:
        return current == IssueType.VOLUME
    return True


def add_facts(diagnostics: dict[str, object], source: str, facts: PublicationFacts) -> None:
    fields = facts.model_dump(mode="json", exclude_defaults=True)
    if fields:
        previous = diagnostics.get("publication_evidence")
        diagnostics["publication_evidence"] = {
            **(previous if isinstance(previous, dict) else {}),
            source: fields,
        }


def merge_publication_evidence(diagnostics: dict[str, object], incoming: dict[str, object]) -> None:
    """Source maps are independent; combining diagnostics must not replace other sources."""
    extra = incoming.get("publication_evidence")
    if isinstance(extra, dict) and extra:
        prior = diagnostics.get("publication_evidence")
        diagnostics["publication_evidence"] = {
            **(prior if isinstance(prior, dict) else {}),
            **extra,
        }


def path_evidence(filename: str, folder: str, sidecar: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {}
    if previous := sidecar.get("publication_evidence"):
        result["publication_evidence"] = previous
    if not explicit_standard_issue(filename):
        add_facts(result, "filename", publication_hint(filename).facts)
    add_facts(result, "folder", publication_hint(folder).facts)
    return result
