"""Exact, reviewed publishing labels. Do not infer ownership from punctuation."""

from collections.abc import Mapping
from dataclasses import dataclass, field


def label(value: str) -> str:
    return " ".join(value.split())


def key(value: str) -> str:
    return label(value).casefold()


_PUBLISHERS = {
    "Marvel Comics": ("Marvel",),
    "DC Comics": ("DC",),
    "Image Comics": ("Image",),
    "Dark Horse Comics": ("Dark Horse",),
    "IDW Publishing": ("IDW",),
    "BOOM! Studios": (),
    "AfterShock Comics": ("AfterShock",),
    "Vault Comics": ("Vault",),
}
STANDARD_ALIASES = {alias: full for full, aliases in _PUBLISHERS.items() for alias in aliases}
BUILTINS = {
    key(spelling): full
    for full, alternatives in _PUBLISHERS.items()
    for spelling in (full, *alternatives)
}
_COMPOUNDS = {
    "dc comics - vertigo": ("DC Comics", "Vertigo"),
    "marvel comics - max": ("Marvel Comics", "MAX"),
    "boom! - archaia": ("BOOM! Studios", "Archaia"),
}
_IMPRINTS = {
    ("DC Comics", "vertigo comics"): "Vertigo",
    ("DC Comics", "vertigo"): "Vertigo",
    ("Marvel Comics", "max"): "MAX",
    ("BOOM! Studios", "archaia"): "Archaia",
}


@dataclass(frozen=True)
class PublisherNames:
    aliases: Mapping[str, str] = field(default_factory=dict)

    def split(self, name: str) -> tuple[str, str | None]:
        token = key(name)
        if token in _COMPOUNDS:
            return _COMPOUNDS[token]
        return BUILTINS.get(token) or self.aliases.get(token) or label(name), None

    def same(self, left: str, right: str) -> bool:
        return key(self.split(left)[0]) == key(self.split(right)[0])

    def imprint(self, publisher: str, value: str) -> str:
        parent = self.split(publisher)[0]
        token = key(value)
        if token in _COMPOUNDS and _COMPOUNDS[token][0] == parent:
            return _COMPOUNDS[token][1]
        return _IMPRINTS.get((parent, token), label(value))
