"""Metadata may corroborate a release, never replace the series or the grab policy."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from pullbox.api.v1.issues import build_interactive_results
from pullbox.models.issue import IssueType
from pullbox.models.library import MatchConfidence
from pullbox.providers.base import ReleaseResult
from pullbox.providers.direct.contract import DirectCandidate, DirectParsedCandidate
from pullbox.schemas.publication import PublicationRead
from pullbox.services.direct_search_coordinator import _validate_direct_candidate
from pullbox.services.release_validator import ReleaseValidator
from pullbox.services.search_acquisition_router import route_search_acquisition
from pullbox.services.search_evaluation import _select_best_validation, build_search_details
from pullbox.services.search_targets import IssueSearchOutcome, IssueSearchTarget


def _book(**facts):
    return IssueSearchTarget(
        7,
        3,
        "The Joker: Death of the Family",
        1,
        IssueType.TPB,
        series_year=2013,
        series_issue_count=1,
        publication=PublicationRead(
            publication_type="collected_edition", sources={"binding": "gcd_local"}, **facts
        ),
    )


def _release(title):
    return ReleaseResult(
        title, "test", "https://example.invalid/", 150 * 1024**2, 1, None, None, None, False
    )


def _check(t, title):
    good, bad = ReleaseValidator().validate_all_results(
        [_release(title)],
        wanted_series=t.series_title,
        wanted_issue=t.issue_number,
        wanted_issue_number_text=t.effective_issue_number_text,
        wanted_issue_type=t.issue_type,
        wanted_year=t.search_year,
        year_context=t.year_context,
        wanted_series_issue_count=t.series_issue_count,
        target=t,
    )
    return (good + bad)[0]


async def test_verified_binding_wins_but_wrong_binding_needs_review_even_at_low():
    t = _book(binding="hardcover")
    hc = _check(t, "The Joker Death of the Family HC 01 (2013)")
    wrong = _check(t, "The Joker Death of the Family TPB 01 (2013)")
    assert hc.is_match and hc.confidence is MatchConfidence.HIGH
    assert wrong.is_match and "binding" in wrong.review_reason.lower()
    assert not hc.review_reason and _select_best_validation([wrong, hc]) is hc
    assert wrong.review_reason in str(build_search_details([wrong], []))
    thresholds = {"tpb": "low", "hc": "low"}
    items, _ = build_interactive_results(
        [hc, wrong], [], {}, issue_type=t.issue_type, type_thresholds=thresholds
    )
    assert [i.auto_grabbable for i in items] == [True, False]
    assert items[1].match_details.review_reason == wrong.review_reason
    for result, overrides in [(wrong, thresholds), (hc, {"tpb": "never"}), (hc, {"hc": "never"})]:
        downloads, reviews = AsyncMock(), AsyncMock()
        reviews.has_pending_for_issue.return_value = False
        outcome = IssueSearchOutcome(
            t, "fast", 1, [], [], [result], [], result.release, result, {}, 0
        )
        await route_search_acquisition(
            AsyncMock(),
            outcome=outcome,
            search_log_id=1,
            eval_kwargs={},
            type_thresholds=overrides,
            download_service=downloads,
            intervention_service=reviews,
            runner=None,
        )
        downloads.send_to_client.assert_not_called()
        reviews.create_pending_match.assert_awaited_once()


def test_verified_collection_and_volume_take_precedence_over_regular_issue_slot():
    t = replace(
        _book(binding="trade_paperback", volume_number=2),
        series_title="Judge Dredd",
        issue_type=IssueType.ISSUE,
        series_issue_count=3,
    )
    assert _check(t, "Judge Dredd TPB 02 (2013)").is_match
    assert not _check(t, "Judge Dredd TPB 01 (2013)").is_match
    assert not _check(t, "Judge Dredd Vol. 1 (2013)").is_match
    assert not _check(t, "Judge Dredd #2 (2013)").is_match
    assert t.effective_issue_number_text == "1"


def test_publication_schedule_does_not_turn_a_hardcover_graphic_novel_into_a_single_issue():
    t = IssueSearchTarget(
        7,
        3,
        "Bowling with Corpses",
        1,
        IssueType.HC,
        series_year=2024,
        publication=PublicationRead(
            publication_type="graphic_novel", publishing_format="one_shot", binding="hardcover"
        ),
    )
    v = _check(t, "Bowling with Corpses HC 01 (2024)")
    assert v.is_match and v.matching_type == IssueType.GN


def test_legacy_only_series_hint_does_not_reclassify_issue():
    t = IssueSearchTarget(
        7,
        3,
        "Black Mass Rising",
        1,
        IssueType.ISSUE,
        series_year=2024,
        publication=PublicationRead(
            publication_type="collected_edition",
            binding="trade_paperback",
            sources={"publication_type": "legacy", "binding": "legacy"},
        ),
    )
    assert t.discovery_type == IssueType.TPB
    assert _check(t, "Black Mass Rising 01 (2024)").matching_type == IssueType.ISSUE


def test_compound_edition_is_independent_of_binding():
    t = replace(_book(binding="hardcover", edition_types=("omnibus",)), series_title="Death Metal")
    for label in ("Omnibus", "Omnibus HC"):
        v = _check(t, f"Death Metal {label} 01 (2013)")
        assert v.is_match and not v.review_reason
    assert _check(t, "Death Metal Omnibus TPB 01 (2013)").review_reason
    assert not _check(t, "Death Metal Compendium HC 01 (2013)").is_match


def test_designation_and_protected_blank_do_not_resurrect_legacy_annual():
    t = IssueSearchTarget(
        1,
        1,
        "Daredevil",
        1,
        IssueType.ANNUAL,
        publication=PublicationRead(
            issue_designation="regular", sources={"issue_designation": "library"}
        ),
    )
    assert _check(t, "Daredevil #1").is_match
    assert not _check(t, "Daredevil Annual #1").is_match
    t = replace(t, publication=PublicationRead(sources={"issue_designation": "library"}))
    assert not _check(t, "Daredevil Annual #1").is_match


def test_alternative_number_needs_verified_origin_exact_year_series_and_suffix():
    t = IssueSearchTarget(
        1, 1, "Daredevil", 1, IssueType.ISSUE, series_year=2026, alternative_number="688"
    )
    assert not _check(t, "Daredevil 688 (2026)").is_match
    t = replace(t, verified_alternative=True)
    assert _check(t, "Daredevil #688 (2026)").is_match
    for release in (
        "Daredevil #688",
        "Daredevil #688 (2025)",
        "Daredevil #688A (2026)",
        "Daredevil Adventures 688 (2026)",
        "Daredevil #688-690 (2026)",
    ):
        assert not _check(t, release).is_match
    assert not _check(replace(t, issue_number_text="1AU"), "Daredevil #1 (2026)").is_match


def test_full_identifiers_only_corroborate_an_existing_match():
    t = IssueSearchTarget(
        1,
        1,
        "Daredevil",
        1,
        IssueType.ISSUE,
        series_year=2026,
        isbn="9780306406157",
        upc="03600029145200111",
    )
    for tag in ("ISBN 0-306-40615-2", "UPC 036000291452 00111"):
        assert _check(t, f"Daredevil #1 [{tag}]").confidence == MatchConfidence.HIGH
        assert not _check(t, f"Daredevil #2 [{tag}]").is_match
        assert not _check(t, f"Batman #1 [{tag}]").is_match
    for tag in ("UPC 036000291452", "ISBN 9780306406156"):
        assert _check(t, f"Daredevil #1 [{tag}]").confidence == MatchConfidence.MEDIUM
    assert _check(t, "Daredevil #1 (2026) [UPC 03600029145200121]").review_reason


@pytest.mark.parametrize("publisher,confidence", [("DC", "high"), ("Marvel", "medium")])
def test_direct_publisher_alias_and_structured_edition(publisher, confidence):
    t = replace(_book(binding="hardcover"), publisher="DC Comics")
    title = "The Joker Death of the Family HC 01 (2013)"
    c = DirectCandidate(
        provider_candidate_id="test",
        source_reference="test",
        raw_title=title,
        display_title=title,
        provider_confidence=1,
        parsed=DirectParsedCandidate(
            series_title=t.series_title, publisher=publisher, language="fr"
        ),
    )
    v = _validate_direct_candidate(
        ReleaseValidator(), release=_release(title), candidate=c, target=t
    )
    assert v.confidence.value == confidence
    en, _ = build_interactive_results([v], [], {"preferred_language": "en"})
    fr, _ = build_interactive_results([v], [], {"preferred_language": "fr"})
    assert en[0].quality_score < fr[0].quality_score
    c = c.model_copy(update={"parsed": c.parsed.model_copy(update={"edition": "TPB"})})
    assert _validate_direct_candidate(
        ReleaseValidator(), release=_release(title), candidate=c, target=t
    ).review_reason
