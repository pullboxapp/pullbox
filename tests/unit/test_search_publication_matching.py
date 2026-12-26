"""Metadata may corroborate a release, never replace the series or the grab policy."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from pullbox.api.v1.issues import build_interactive_results
from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.models.issue import IssueType
from pullbox.models.library import MatchConfidence
from pullbox.providers.base import ReleaseResult
from pullbox.providers.direct.contract import DirectCandidate, DirectParsedCandidate
from pullbox.schemas.publication import PublicationRead
from pullbox.services.direct_search_coordinator import _validate_direct_candidate
from pullbox.services.release_validator import ReleaseValidator
from pullbox.services.search_acquisition_router import route_search_acquisition
from pullbox.services.search_evaluation import _select_best_validation, build_search_details
from pullbox.services.search_review import review_notes
from pullbox.services.search_runtime import should_auto_grab
from pullbox.services.search_service import SearchService, has_fast_match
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
        wanted_issue_title=t.issue_title,
        wanted_series_issue_count=t.series_issue_count,
        alternate_names=t.alternate_names,
        target=t,
    )
    return (good + bad)[0]


@pytest.mark.parametrize(
    "kind,release,expected",
    [
        (IssueType.TPB, "Example v02 (2023)", ("trade paperback", "binding")),
        (IssueType.HC, "Example (2023)", ("hardcover", "binding")),
        (IssueType.DELUXE, "Example v02 (2023)", ("deluxe edition",)),
        (IssueType.ONE_SHOT, "Example #1 (2023)", ("one-shot",)),
        (IssueType.TPB, "Example TPB (2023)", ("volume",)),
        (IssueType.ISSUE, "Example #1 (2010)", ("2010", "2023")),
        (IssueType.ISSUE, "Example #1", ("year",)),
    ],
)
async def test_queued_explanations_keep_matching_decisions_separate(kind, release, expected):
    number = 2 if "v02" in release else 1
    t = IssueSearchTarget(7, 3, "Example", number, kind, release_year=2023)
    v = _check(t, release)
    assert v.is_match and v.review_reason is None
    reviews = AsyncMock()
    reviews.has_pending_for_issue.return_value = False
    outcome = IssueSearchOutcome(t, "fast", 1, [], [], [v], [], v.release, v, {}, 0)
    await route_search_acquisition(
        AsyncMock(scalar=AsyncMock(return_value=None)),
        outcome=outcome,
        search_log_id=1,
        eval_kwargs={},
        type_thresholds={},
        download_service=AsyncMock(),
        intervention_service=reviews,
        runner=None,
    )
    reviews.create_pending_match.assert_awaited_once()
    call = reviews.create_pending_match.await_args
    assert call.args[3] is v
    assert call.kwargs["comparison"]["series"]["expected"] == "Example"
    notes = " ".join(call.kwargs["review_notes"]).lower()
    assert all(word in notes for word in expected), notes
    assert should_auto_grab(v.confidence, kind, {kind.value: "low"}, validation=v)


@pytest.mark.parametrize(
    "series,number,year,release",
    [
        ("X-Men", 4, 2013, "Wolverine &amp; The X-Men 004 (2012) (Digital)"),
        ("Batwoman", 10, 2026, "Batman 010 (2026)"),
        ("Star Trek: The Last Starship", 3, 2025, "Star Trek #3 (2025)"),
        ("Moon Knight", 1, 2021, "Moon Knight - Infinity Comic Primer 001 (2021)"),
        ("Moon Knight", 1, 2021, "Moon Knight"),
        ("Wolverine", 1, 2020, "Wolverine (2020)"),
        ("The Punisher", 12, 2026, "The Punisher v6 012"),
        ("Grimm Tales of Terror", 13, 2026, "Grimm Tales of Terror v4 #13"),
    ],
)
def test_weak_identity_needs_review_even_at_low(series, number, year, release):
    t = IssueSearchTarget(1, 1, series, number, IssueType.ISSUE, series_year=year)
    result = _check(t, release)
    assert result.is_match and result.review_reason
    assert not should_auto_grab(
        result.confidence, t.issue_type, {"issue": "low"}, validation=result
    )
    outcome = IssueSearchOutcome(t, "fast", 1, [], [], [result], [], None, None, {}, 0)
    assert not has_fast_match(outcome)


@pytest.mark.parametrize(
    "series,kind,year,release",
    [
        (
            "Absolute Batman 2025 Annual",
            IssueType.ANNUAL,
            2025,
            "Absolute Batman 2025 Annual 001 [2025]",
        ),
        (
            "Energon Universe 2026 Special",
            IssueType.SPECIAL,
            2026,
            "Energon Universe Special 001 (2026)",
        ),
        (
            "The Wicked + The Divine",
            IssueType.ISSUE,
            2014,
            "The.Wicked.+.The.Divine.001.2014.digital.Minutemen-Spaztastic",
        ),
    ],
)
def test_release_labels_do_not_count_as_a_different_series(series, kind, year, release):
    t = IssueSearchTarget(1, 1, series, 1, kind, series_year=year)
    result = _check(t, release)
    assert result.is_match and not result.review_reason


@pytest.mark.parametrize(
    "series,kind,year,aliases,release",
    [
        (
            "The Long Halloween",
            IssueType.TPB,
            1998,
            ["Batman - The Long Halloween"],
            "Batman - The Long Halloween TPB (1998)",
        ),
        (
            "Gargoyles x Fantastic Four",
            IssueType.ONE_SHOT,
            2025,
            [],
            "Gargoyles x Fantastic Four [2025] [One-Shot]",
        ),
    ],
)
def test_numberless_standalone_needs_exact_year_type_and_singleton(
    series, kind, year, aliases, release
):
    t = IssueSearchTarget(
        1, 1, series, 1, kind, series_year=year, alternate_names=aliases, series_issue_count=1
    )
    result = _check(t, release)
    assert result.is_match and not result.review_reason
    assert result.confidence is MatchConfidence.HIGH
    for other in (
        replace(t, series_year=year + 1),
        replace(t, series_issue_count=2),
        replace(t, series_issue_count=None),
    ):
        assert _check(other, release).confidence is not MatchConfidence.HIGH


def test_wrong_year_does_not_stop_deep_or_outrank_correct_run():
    t = IssueSearchTarget(1, 1, "Wolverine", 1, IssueType.ISSUE, series_year=2020)
    weak = _check(t, "Wolverine 001 (2003)")
    exact = _check(t, "Wolverine 001 (2020)")
    outcome = IssueSearchOutcome(t, "fast", 1, [], [], [weak], [], None, None, {}, 0)
    assert weak.is_match and not has_fast_match(outcome)
    assert has_fast_match(replace(outcome, matched=[weak, exact]))
    exact = replace(exact, release=replace(exact.release, protocol=AcquisitionProtocol.TORRENT))
    assert _select_best_validation([weak, exact], source_priority=["usenet", "torrent"]) is exact
    rows, _ = build_interactive_results([weak, exact], [], {}, ["usenet", "torrent"])
    assert rows[0].title == exact.release.title
    assert (
        SearchService.evaluate_results(
            [weak.release, exact.release],
            wanted_series=t.series_title,
            wanted_issue=t.issue_number,
            wanted_year=t.search_year,
            source_priority=["usenet", "torrent"],
        )
        == exact.release
    )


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
            AsyncMock(scalar=AsyncMock(return_value=None)),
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


def test_review_comparison_keeps_edition_binding_and_volume_independent():
    from pullbox.services.intervention_comparison import review_comparison

    t = replace(_book(binding="hardcover", edition_types=("omnibus",)), series_title="Death Metal")
    comparison = review_comparison(t, _check(t, "Death Metal Omnibus TPB 01 (2013)"))
    assert comparison["type"]["expected"] == "Collected Edition"
    assert comparison["binding"] == {
        "expected": "Hardcover",
        "detected": "Trade Paperback",
        "note": "Different",
    }
    assert comparison["edition"]["expected"] == comparison["edition"]["detected"] == "Omnibus"
    assert "binding" in review_comparison(t, _check(t, "Death Metal Omnibus 01 (2013)"))
    assert not review_comparison(t, _check(t, "Death Metal Omnibus 01 (2013)"))["binding"][
        "detected"
    ]

    t = replace(
        _book(binding="trade_paperback", volume_number=2),
        series_title="Judge Dredd",
        issue_type=IssueType.ISSUE,
        series_issue_count=3,
    )
    book = review_comparison(t, _check(t, "Judge Dredd TPB 02 (2013)"))
    assert book["volume"]["expected"] == book["volume"]["detected"] == "2"
    assert "issue" not in book


def test_review_comparison_distinguishes_unknown_from_different_and_alternative():
    from pullbox.services.intervention_comparison import review_comparison

    t = IssueSearchTarget(
        1,
        1,
        "Daredevil",
        1,
        IssueType.ISSUE,
        series_year=2026,
        release_year=2026,
        alternative_number="688",
        verified_alternative=True,
    )
    alt = review_comparison(t, _check(t, "Daredevil #688 (2026)"))
    assert alt["issue"] == {"expected": "#1", "detected": "#688", "note": "Alternative number"}
    missing = review_comparison(t, _check(t, "Daredevil #1"))
    assert missing["year"]["expected"] == "2026" and not missing["year"]["detected"]
    changed = review_comparison(t, _check(t, "Daredevil #1 (2010)"))
    assert changed["year"] == {"expected": "2026", "detected": "2010", "note": "Different"}
    numberless = review_comparison(t, _check(t, "Daredevil.cbr"))
    assert not numberless["issue"]["detected"]


@pytest.mark.parametrize("number", [-1, 0, 0.5])
def test_review_comparison_preserves_exact_issue_numbers_and_pack_coverage(number):
    from pullbox.services.intervention_comparison import review_comparison

    t = IssueSearchTarget(1, 1, "Example", number, IssueType.ISSUE, series_year=2024)
    v = _check(t, f"Example #{number} (2024)")
    row = review_comparison(t, v)["issue"]
    assert row["expected"] == row["detected"] == f"#{number}"
    pack = replace(v, parsed=replace(v.parsed, is_pack=True, pack_range="0.5-5", issue_number=None))
    assert review_comparison(t, pack)["issue"]["detected"] == "#0.5-5"


def test_review_keeps_a_missing_special_designation_visible():
    from pullbox.services.intervention_comparison import review_comparison

    t = IssueSearchTarget(1, 1, "Example", 1, IssueType.SPECIAL, series_year=2023)
    rows = review_comparison(t, _check(t, "Example #1 (2023)"))
    assert rows["designation"] == {"expected": "Special", "detected": ""}


def test_compound_edition_is_independent_of_binding():
    t = replace(_book(binding="hardcover", edition_types=("omnibus",)), series_title="Death Metal")
    for label in ("Omnibus", "Omnibus HC"):
        v = _check(t, f"Death Metal {label} 01 (2013)")
        assert v.is_match and not v.review_reason
    assert _check(t, "Death Metal Omnibus TPB 01 (2013)").review_reason
    assert not _check(t, "Death Metal Compendium HC 01 (2013)").is_match


@pytest.mark.parametrize(
    "kind,issue_title,release",
    [
        (IssueType.VOLUME, "Vol. 2: The Bat-Man of Gotham", "Vol. 2 - The Bat-Man of Gotham (TPB)"),
        (
            IssueType.VOLUME,
            "Vol. 2: The Bat-Man of Gotham",
            "Vol. 2 \u2013 The Bat-Man of Gotham (TPB)",
        ),
        (IssueType.GN, "The Broken Vow", "v02 - The Broken Vow"),
    ],
)
def test_exact_book_subtitle_ordinal_and_year_corroborate_different_labels(
    kind, issue_title, release
):
    t = IssueSearchTarget(
        1, 1, "Example", 2, kind, issue_title=issue_title, release_year=2023, series_issue_count=3
    )
    title = f"Example {release} (2023)"
    match = _check(t, title)
    assert match.is_match and match.confidence is MatchConfidence.HIGH
    assert match.matching_type == kind and match.parsed.issue_type != kind
    assert not should_auto_grab(match.confidence, kind, {kind.value: "never"}, validation=match)
    for other in (
        replace(t, issue_title=None),
        replace(t, issue_title=f"Book 3: {issue_title}"),
        replace(t, issue_title=f"{issue_title} Companion"),
        replace(t, release_year=2024),
        replace(t, multiple_series_runs=True),
        replace(t, publication=PublicationRead(binding="hardcover")),
    ):
        assert _check(other, title).confidence is not MatchConfidence.HIGH


def test_verified_volume_corroborates_book_but_never_infers_edition_from_binding():
    t = IssueSearchTarget(
        1,
        1,
        "Example",
        1,
        IssueType.ISSUE,
        series_year=2023,
        series_issue_count=3,
        publication=PublicationRead(
            publication_type="collected_edition",
            volume_number=2,
            volume_designation="book",
            sources={"volume_number": "metron"},
        ),
    )
    release = "Example Vol. 2 (TPB) (2023)"
    result = _check(t, release)
    assert result.is_match and result.confidence is MatchConfidence.HIGH
    assert t.issue_number == 1 and result.matching_type == IssueType.VOLUME
    assert not _check(t, "Example v03 (TPB) (2023)").is_match
    assert not _check(t, "Example #2 (2023)").is_match
    for facts in (
        {"conflicts": ("volume_number",)},
        {"volume_designation": "part"},
        {"sources": {"volume_number": "legacy"}},
    ):
        other = replace(t, publication=t.publication.model_copy(update=facts))
        assert _check(other, release).confidence is not MatchConfidence.HIGH


def test_book_corroboration_requires_consistent_direct_coverage():
    t = IssueSearchTarget(
        1, 1, "Example", 2, IssueType.VOLUME, series_year=2023, issue_title="Book 2: Uprising"
    )
    title = "Example Vol. 2 - Uprising (TPB) (2023)"
    assert _direct_range(t, title, "2").confidence is MatchConfidence.HIGH
    for volume, issues in (("3", ()), ("2", ("1", "2")), ("2", ("1-3",))):
        assert _direct_range(t, title, volume, issues).confidence is not MatchConfidence.HIGH


def test_verified_book_number_is_required_even_for_a_single_library_record():
    t = replace(_book(binding="hardcover", volume_number=2), series_title="Example")
    assert _check(t, "Example Vol. 2 (HC) (2013)").confidence is MatchConfidence.HIGH
    unnumbered = _check(t, "Example HC (2013)")
    assert unnumbered.is_match and "volume 2" in unnumbered.review_reason.lower()


def test_exact_subtitle_cannot_corroborate_a_different_edition():
    t = IssueSearchTarget(
        1, 1, "Example", 2, IssueType.VOLUME, series_year=2023, issue_title="Book 2: Uprising"
    )
    for tag in ("Library Edition", "Collector's Edition", "Deluxe", "Annual", "GN"):
        title = f"Example Vol. 2 - Uprising ({tag}) (TPB) (2023)"
        assert _check(t, title).confidence is not MatchConfidence.HIGH, tag


@pytest.mark.parametrize("edition", ["omnibus", "compendium", "deluxe", "library"])
def test_matching_binding_alone_does_not_prove_requested_edition(edition):
    t = replace(_book(binding="hardcover", edition_types=(edition,)), series_title="Example")
    result = _check(t, "Example HC 01 (2013)")
    assert result.is_match and edition in result.review_reason.lower()
    assert not should_auto_grab(
        result.confidence, t.issue_type, {"tpb": "low", "hc": "low"}, validation=result
    )


def test_conflicting_publication_and_designation_cannot_hide_behind_a_matching_binding():
    t = replace(_book(binding="hardcover"), series_title="Example")
    for label in ("GN HC", "Annual HC", "Special HC", "Omnibus HC", "HC TPB"):
        result = _check(t, f"Example {label} 01 (2013)")
        assert not result.is_match or result.review_reason
    compound = replace(
        t,
        publication=PublicationRead(
            publication_type="collected_edition",
            binding="hardcover",
            edition_types=("omnibus", "deluxe"),
        ),
    )
    assert _check(compound, "Example Omnibus HC 01 (2013)").review_reason
    complete = _check(compound, "Example Deluxe Omnibus HC 01 (2013)")
    assert complete.is_match and not complete.review_reason


def test_verified_one_shot_needs_a_single_exact_numbered_dated_issue():
    t = IssueSearchTarget(
        1,
        1,
        "Devil's Reign: Omega",
        1,
        IssueType.ONE_SHOT,
        series_year=2022,
        series_issue_count=1,
        publication=PublicationRead(
            publication_type="single_issue",
            publishing_format="one_shot",
            sources={"publication_type": "gcd_local", "publishing_format": "gcd_local"},
        ),
    )
    title = "Devil's Reign - Omega #1 (2022)"
    result = _check(t, title)
    assert result.is_match and result.confidence is MatchConfidence.HIGH
    assert result.parsed.issue_type == IssueType.ISSUE
    for other in (
        replace(t, series_issue_count=None),
        replace(t, series_issue_count=2),
        replace(t, series_year=2023),
        replace(t, publication=PublicationRead()),
        replace(
            t,
            publication=t.publication.model_copy(
                update={"sources": {"publishing_format": "legacy"}}
            ),
        ),
    ):
        assert _check(other, title).confidence is not MatchConfidence.HIGH
    for suffix in ("(2022)", "#1-3 (2022)", "v02 #1 (2022)", "Special #1 (2022)"):
        assert _check(t, f"Devil's Reign - Omega {suffix}").confidence is not MatchConfidence.HIGH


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


@pytest.mark.parametrize(
    "key,code,note",
    [
        ("upc", "03600029145200121", "Different"),
        ("upc", "036000291452", "Partial"),
        ("isbn", "9780306406156", "Unverified"),
        ("isbn", "0-306-40615-2", "Equivalent"),
    ],
)
def test_comparison_explains_identifier_evidence(key, code, note):
    from pullbox.services.intervention_comparison import review_comparison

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
    v = _check(t, f"Daredevil #1 [{key.upper()} {code}]")
    assert review_comparison(t, v)[key] == {
        "expected": getattr(t, key),
        "detected": code,
        "note": note,
    }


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


@pytest.mark.parametrize(
    "facts",
    [
        {"sources": {"edition_types": "library"}},
        {"edition_types": ("deluxe",)},
        {"conflicts": ("edition_types",)},
        {"issue_designation": "annual"},
        {"publication_type": "single_issue"},
    ],
)
def test_catalog_does_not_replace_a_decision_or_disputed_edition(facts):
    from pullbox.services.search_targets import _with_catalog_edition

    target = replace(
        _book(), series_title="House of M Omnibus", publication=PublicationRead(**facts)
    )
    assert _with_catalog_edition(target, target.series_title, target.series_year) is target


def test_verified_omnibus_still_needs_correct_binding_and_companion():
    from pullbox.services.search_targets import _with_catalog_edition

    target = IssueSearchTarget(
        1,
        1,
        "House of M Omnibus",
        1,
        IssueType.HC,
        series_year=2023,
        series_issue_count=1,
        publication=PublicationRead(binding="hardcover", sources={"binding": "legacy"}),
    )
    target = _with_catalog_edition(target, target.series_title, target.series_year)
    correct = _check(target, "House of M Omnibus (2023)")
    assert correct.confidence is MatchConfidence.HIGH and not correct.review_reason
    assert _check(target, "House of M Omnibus TPB (2023)").review_reason
    assert _check(target, "House of M Companion Omnibus (2023)").review_reason


def _direct_range(target, title, volume="1-3", issues=()):
    candidate = DirectCandidate(
        provider_candidate_id="set",
        source_reference="test",
        raw_title=title,
        display_title=title,
        provider_confidence=1,
        parsed=DirectParsedCandidate(
            series_title=target.series_title, volume=volume, issue_numbers=list(issues)
        ),
    )
    return _validate_direct_candidate(
        ReleaseValidator(), release=_release(title), candidate=candidate, target=target
    )


@pytest.mark.parametrize("number", [1, 2, 3])
def test_volume_range_is_review_only_even_for_last_volume(number):
    target = replace(
        _book(binding="trade_paperback"),
        series_title="Essential Judge Dredd: Tour of Duty",
        series_year=2024,
        series_issue_count=3,
        issue_type=IssueType.ISSUE,
        issue_number=number,
    )
    title = "Essential Judge Dredd \u2013 Tour of Duty Vol. 1 \u2013 3 (2023-2025)"
    result = _direct_range(target, title)
    assert result.is_match and "volume" in result.review_reason.lower()
    assert result.release.title == title
    assert result.parsed.issue_number is None and result.parsed.volume == "1-3"
    assert not any("no confirmed year" in note for note in review_notes(target, result, {}))
    assert not should_auto_grab(
        result.confidence, target.issue_type, {"issue": "low", "tpb": "low"}, validation=result
    )
    stale = _direct_range(target, title, "1", ("3",))
    assert not stale.is_match or stale.review_reason


def test_volume_range_needs_exact_collection_and_in_range_volume():
    title = "The Joker Death of the Family Vols. 1-3 (2013)"
    target = _book(binding="trade_paperback")
    assert _direct_range(target, title).is_match
    assert _direct_range(target, title.replace("(2013)", "(TPB) (2013)")).is_match
    assert not _direct_range(replace(target, issue_number=4), title).is_match
    assert not _direct_range(target, title.replace("Joker", "Batman")).is_match
    assert not _direct_range(target, title.replace("2013", "1990")).is_match
    assert not _direct_range(target, title.replace("1-3", "3-1"), "3-1").is_match
    regular = replace(
        target, issue_type=IssueType.ISSUE, publication=PublicationRead(), issue_number=3
    )
    assert not _direct_range(regular, title).is_match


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
