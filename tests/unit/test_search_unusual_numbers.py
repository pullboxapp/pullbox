"""Search identities for signed and fractional issues must survive release parsing."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.release_parser import parse_release_title
from pullbox.models.issue import IssueType
from pullbox.models.library import MatchConfidence
from pullbox.providers.base import ReleaseResult
from pullbox.services import search_issue_hints
from pullbox.services.release_validator import ReleaseValidator
from pullbox.services.search_query_helpers import build_issue_queries, query_key
from pullbox.services.search_runtime import should_auto_grab
from pullbox.services.search_targets import IssueSearchTarget


def _target(number=0.5):
    return IssueSearchTarget(
        1, 1, "Fantastic Four", number, IssueType.ISSUE, series_year=1998, release_year=1998
    )


def _check(title, target=None):
    t = target or _target()
    release = ReleaseResult(
        title, "test", "https://example.invalid/", 80 * 1024**2, None, None, None, None, False
    )
    good, bad = ReleaseValidator().validate_all_results(
        [release],
        target=t,
        wanted_series=t.series_title,
        wanted_issue=t.issue_number,
        wanted_issue_number_text=t.effective_issue_number_text,
        wanted_year=t.search_year,
        wanted_issue_type=t.issue_type,
        year_context=t.year_context,
    )
    return (good + bad)[0]


@pytest.mark.parametrize(
    "token, exact",
    [
        ("#-01", "-1"),
        ("#\u22121", "-1"),
        ("\u221201", "-1"),
        ("#1/2", "0.5"),
        ("1/2", "0.5"),
        ("#\u00bd", "0.5"),
        ("&frac12;", "0.5"),
        ("&#189;", "0.5"),
        (".5", "0.5"),
        ("#.5", "0.5"),
        ("0.50", "0.5"),
        ("#1/4", "0.25"),
        ("#\u00be", "0.75"),
        ("#-1/2", "-0.5"),
    ],
)
def test_exact_singleton_number(token, exact):
    title = f"Fantastic Four {token} (1998)"
    result = _check(title, _target(float(exact)))
    assert result.is_match and not result.review_reason
    assert result.parsed.issue_number_text == exact
    assert result.parsed.original_title == title
    assert not _check(title, _target(1)).is_match


@pytest.mark.parametrize("text,expected", [("1/2", "0.5"), ("\u2212001", "-1"), ("3/4", "0.75")])
def test_canonical_issue_designations(text, expected):
    assert normalize_issue_number_text(text) == expected


@pytest.mark.parametrize(
    "token",
    [
        "0",
        "#5",
        "1",
        "05",
        "429.1 (Wizard)",
        "1/2/1998",
        "01/02/98",
        "001 (1/2)",
        "1/20",
        "1/2A",
        "1998-01-02",
        "1 (of 2)",
    ],
)
def test_nearby_numbers_are_not_aliases(token):
    assert not _check(f"Fantastic Four {token} (1998)").is_match


@pytest.mark.parametrize("token", ["1", "- 1", "#1", "001", "#1-8"])
def test_positive_one_is_not_negative_one(token):
    assert not _check(f"Fantastic Four {token} (1998)", _target(-1)).is_match


@pytest.mark.parametrize(
    "title",
    [
        "Fantastic Four v3 (&frac12; - 071) (1998 - 2003) (Digital) (AnPy",
        "Fantastic Four #1/2 - #71 (1998)",
        "Fantastic Four 0.5-71 (1998)",
        "Fantastic Four \u00bd \u2013 071 (1998)",
        "Fantastic Four #0-#0.5 (1998)",
    ],
)
def test_fractional_endpoint_needs_manual_review(title):
    result = _check(title)
    assert result.is_match and result.review_reason
    assert result.parsed.is_pack and result.parsed.issue_number is None
    assert result.confidence == MatchConfidence.LOW
    assert not should_auto_grab(
        result.confidence, IssueType.ISSUE, {"issue": "low"}, validation=result
    )
    assert not _check(title, _target(71)).is_match
    assert not _check(title, _target(1)).is_match


@pytest.mark.parametrize(
    "title",
    [
        "Fantastic Four 1-71 (1998)",
        "Fantastic Four 0-71 (1998)",
        "Fantastic Four #-1/2-71 (1998)",
        "Fantastic Four -1/2-71 (1998)",
        "Fantastic Four 0.5-71 (2010-2014)",
        "Fantastic Four #0.5-0 (1998)",
        "Fantastic Four Annual #0.5-71 (1998)",
        "Fantastic Four #0.5-71 (1998) (audiobook)",
        "Fantastic Four #0.5-71 (1998) Preview",
        "Fantastic Four 0.5-71 + Extras (1998)",
        "Fantastic Four Vol. 0.5-71 (1998)",
        "Fantastic Four Adventures 0.5-71 (1998)",
        "Fantastic Four #0.5-71 (1998-2003) #3",
        "Fantastic Four #0.5-71 (1998) (Noir Edition)",
    ],
)
def test_fractional_pack_must_be_explicit_and_compatible(title):
    assert not _check(title).is_match


def test_release_ranges_cannot_be_mistaken_for_interior_integers():
    result = parse_release_title("Other #700.1-700.5 (2022)")
    assert result.is_pack and result.pack_range == "700.1-700.5"
    assert result.issue_number is None


def test_deep_only_terms_preserve_query_budget_and_verified_hints():
    t = replace(
        _target(-1),
        series_title="The Amazing Spider-Man",
        series_year=1963,
        release_year=1997,
        verified_search_terms=("Flashback", "Where Have All the Heroes Gone?"),
    )
    fast = [query_key(q) for q in build_issue_queries(t, mode="fast")]
    deep = [query_key(q) for q in build_issue_queries(t, mode="deep")]
    assert "the amazing spider-man -1" in fast
    assert all("flashback" not in q for q in fast)
    assert "the amazing spider-man 1997" in deep
    assert "the amazing spider-man flashback" in deep
    assert len(deep) == len(set(deep)) <= 12
    half = replace(
        _target(), issue_title="Unverified", verified_search_terms=("Wizard", "Hidden Hearts")
    )
    terms = [query_key(q) for q in build_issue_queries(half, mode="deep")]
    assert {
        "fantastic four 1/2",
        "fantastic four \u00bd",
        "fantastic four wizard",
        "fantastic four hidden hearts",
    }.issubset(terms)
    assert all("unverified" not in q and "429.1" not in q for q in terms)
    assert len(terms) == len(set(terms)) <= 12


def test_special_queries_are_limited_to_exact_issue_numbers():
    for t in (
        _target(1),
        replace(_target(), issue_type=IssueType.HC),
        replace(_target(), issue_number_text="0.5A"),
    ):
        t = replace(t, verified_search_terms=("Hidden Hearts",))
        assert all("hidden hearts" not in query_key(q) for q in build_issue_queries(t, mode="deep"))


def test_catalog_labels_never_forward_notes_or_mismatched_numbers():
    from pullbox.services.search_issue_hints import catalog_terms

    assert catalog_terms(
        "-1",
        -1,
        "Where Have All the Heroes Gone?",
        "-1",
        'Part of Marvel\'s "Flashback" month. Other notes',
    ) == ("Flashback", "Where Have All the Heroes Gone?")
    assert catalog_terms(
        "0.5",
        0.5,
        "Hidden Hearts",
        "1/2",
        "Co-Published by Marvel & Wizard (Gareb Shamus). Other text.",
    ) == ("Wizard", "Hidden Hearts")
    assert not catalog_terms("0.5", 1, "Wrong title", "429.1", "Co-Published by Marvel & Wizard.")
    assert not catalog_terms("0.5", 0.5, "https://example.invalid/", "1/2", "Unrelated notes")


async def test_catalog_hints_require_one_verified_issue_per_namespace(monkeypatch):
    cv = ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, "1")
    other = replace(cv, external_id="2")
    gcd = replace(cv, namespace=IdentityNamespace.GCD, external_id="3")
    claims = {10: {cv, gcd}, 20: {cv, other}, 30: set()}
    monkeypatch.setattr(
        search_issue_hints, "verified_baseline_identities", AsyncMock(return_value=claims)
    )
    settings = SimpleNamespace(database_path="local")
    policies = [
        SimpleNamespace(source=s, enabled=True, configuration_status=None, settings=settings)
        for s in (MetadataSource.COMICVINE_LOCAL, MetadataSource.GCD_LOCAL)
    ]
    monkeypatch.setattr(
        search_issue_hints, "read_source_policies", AsyncMock(return_value=policies)
    )
    reader = Mock(available=True)
    reader.issue_batch = AsyncMock(
        return_value={"1": SimpleNamespace(issue_number_text="0.5", title="Hidden Hearts")}
    )
    monkeypatch.setattr(search_issue_hints, "get_catalog_reader", lambda: reader)
    snapshot = SimpleNamespace(path="local")
    monkeypatch.setattr(search_issue_hints, "active_snapshot", AsyncMock(return_value=snapshot))
    source = Mock()
    source.issue_search_labels = AsyncMock(
        return_value={"3": ("1/2", "Co-Published by Marvel & Wizard.")}
    )
    monkeypatch.setattr(search_issue_hints, "GcdLocalSource", lambda _: source)
    numbers = dict.fromkeys(claims, "0.5")
    result = await search_issue_hints.verified_terms(None, numbers)
    assert result == {10: ("Wizard", "Hidden Hearts"), 20: (), 30: ()}
    reader.issue_batch.assert_awaited_once_with([1])
    source.issue_search_labels.assert_awaited_once_with([3])

    reader.issue_batch.side_effect = OSError("catalog unavailable")
    assert (await search_issue_hints.verified_terms(None, numbers))[10] == ("Wizard",)
    snapshot.path = "different"
    assert not (await search_issue_hints.verified_terms(None, numbers))[10]
    assert source.issue_search_labels.await_count == 2


def test_publication_label_is_not_an_alternative_issue_number():
    target = replace(
        _target(),
        alternative_number="429.1",
        verified_alternative=False,
        verified_search_terms=("Wizard", "Hidden Hearts"),
    )
    assert not _check("Fantastic Four 429.1 (Wizard) (1998)", target).is_match
    assert not _check("Fantastic Four 429.1 (1998)", target).is_match
    assert _check(
        "Fantastic Four 429.1 (1998)", replace(target, verified_alternative=True)
    ).is_match
