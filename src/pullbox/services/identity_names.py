"""Shared name comparisons. Approximate keys are only for suggesting a review."""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Iterator

_TYPOGRAPHY = str.maketrans("\u2019\u2010\u2011", "'--")


def normalized(name: str) -> str:
    text = unicodedata.normalize("NFKC", name).casefold()
    return " ".join(text.translate(_TYPOGRAPHY).split())


def parts(name: str) -> tuple[str, str]:
    match = re.fullmatch(r"(.+?)\s*\(([^()]+)\)\s*", name)
    return (match[1].strip(), match[2]) if match else (name, "")


def close_spelling(a: str, b: str) -> bool:
    if a == b or min(len(a), len(b)) < 6 or max(len(a), len(b)) > 96:
        return False
    if len(a) != len(b):
        short, long = sorted((a, b), key=len)
        pos = next(
            (i for i, (x, y) in enumerate(zip(short, long, strict=False)) if x != y), len(short)
        )
        return long[pos].isalpha() and long[pos + 1 :] == short[pos:]
    diff = [i for i, c in enumerate(a) if c != b[i]]
    i = diff[0]
    if len(diff) == 1:
        return a[i].isalpha() and b[i].isalpha()
    return diff == [i, i + 1] and a[i : i + 2].isalpha() and a[i : i + 2] == b[i : i + 2][::-1]


def spelling_pairs(names: Iterable[tuple[int, str]]) -> Iterator[tuple[int, int]]:
    """Bound the index to one issue, not every possible profile pair in the library."""
    seen: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for key, name in names:
        if not 6 <= len(name) <= 96:
            continue
        probes = {name, *(name[:i] + name[i + 1 :] for i, c in enumerate(name) if c.isalpha())}
        for other, value in {pair for token in probes for pair in seen[token]}:
            if key != other and close_spelling(value, name):
                yield min(key, other), max(key, other)
        for token in probes:
            seen[token].append((key, name))
