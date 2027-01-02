"""Offline checks for the contributor index, local references and integration guide."""

import re
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from pullbox.api.v2.contracts import PREFIX
from pullbox.api.v2.router import integration_contract, public_router

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs/development"
INDEX = DOCS / "ARCHITECTURE_OVERVIEW.md"


def test_all_development_guides_have_an_owner_in_the_overview():
    overview = INDEX.read_text(encoding="utf-8")
    owners = overview.split("## 1. Related Standards\n", 1)[1].split("\n## ", 1)[0]
    linked = re.findall(r"\]\(([\w-]+\.md)\)", owners)
    assert sorted(linked) == sorted(p.name for p in DOCS.glob("*.md") if p != INDEX)


def prose(path):
    fence = None
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if fence:
            if line.strip() == fence:
                fence = None
        elif marker:
            fence = marker[1]
        else:
            yield number, line


@cache
def anchors(path):
    """Match the ATX heading and duplicate suffix conventions used in these guides."""
    ids = set()
    for _, line in prose(path):
        ids.update(re.findall(r'<a (?:name|id)="([^"]+)"', line))
        if not (heading := re.match(r"^#{1,6} +(.+)", line)):
            continue
        title = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", heading[1])
        base = re.sub(r"[^\w -]", "", title.strip().lower()).replace(" ", "-")
        name = base
        suffix = 0
        while name in ids:
            suffix += 1
            name = f"{base}-{suffix}"
        ids.add(name)
    return ids


def test_development_links_resolve():
    failures = []
    for doc in sorted(DOCS.glob("*.md")):
        for number, line in prose(doc):
            for href in re.findall(r"\]\(([^)]+)\)", line):
                link = urlsplit(href)
                if link.scheme or href.startswith("/"):
                    continue
                target = (doc.parent / unquote(link.path)).resolve() if link.path else doc
                if not target.is_relative_to(ROOT) or not target.exists():
                    failures.append(f"{doc.name}:{number}: missing target {href}")
                elif (
                    link.fragment
                    and target.suffix == ".md"
                    and unquote(link.fragment) not in anchors(target)
                ):
                    failures.append(f"{doc.name}:{number}: missing heading {href}")
    assert not failures, "\n".join(failures)


def test_integration_guide_matches_public_operations_and_permissions():
    documented = {}
    guide = (DOCS / "API_V2.md").read_text(encoding="utf-8")
    table = guide.split("## Operations\n", 1)[1].split("\n## ", 1)[0]
    for line in table.splitlines():
        if not line.startswith("| "):
            continue
        _, permissions, operations, _ = line.split("|")
        if not (paths := re.findall(r"`(/[^`]+)`", operations)):
            continue
        scopes = frozenset(re.findall(r"`([^`]+)`", permissions))
        for path in paths:
            operation = f"{operations.split()[0]} {PREFIX}{path}"
            assert operation not in documented, operation
            documented[operation] = scopes
    assert documented == integration_contract(public_router(reader_enabled=True))
