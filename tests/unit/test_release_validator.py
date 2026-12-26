"""Unit tests for the release validation service.

Covers bug regressions, confidence gradation, ignore words, and edge cases.

Run:
    pytest tests/unit/test_release_validator.py -v
    pytest tests/unit/test_release_validator.py -k "regression" -v
"""

from dataclasses import replace

import pytest

from pullbox.models.issue import IssueType
from pullbox.models.library import MatchConfidence
from pullbox.services.release_validator import ReleaseValidator
from pullbox.services.search_runtime import should_auto_grab
from tests.conftest import make_release


class TestBugRegressions:
    """Non-negotiable. These are the bugs we're fixing."""

    def setup_method(self) -> None:
        self.validator = ReleaseValidator()

    @pytest.mark.parametrize("size_mb", [1798, 150, None])
    @pytest.mark.parametrize(
        "title",
        [
            "Monstress - Book One",
            "Monstress.Book.One.2015.Digital",
            "Monstress Book #01 (2015)",
            "Monstress Book 01 (2015)",
            "Monstress - Volume One (2015)",
            "Monstress Vol. One (2015)",
        ],
    )
    def test_book_ordinal_cannot_supply_single_issue_number(self, size_mb, title):
        release = replace(make_release(title), size_bytes=size_mb and size_mb * 1024**2)
        matched, rejected = self.validator.validate_all_results(
            [release], wanted_series="Monstress", wanted_issue=1, wanted_year=2015
        )
        assert not matched
        assert rejected[0].rejection_code == "book_not_issue"

    @pytest.mark.parametrize(
        "title, series, number",
        [
            ("Monstress #1 (2015)", "Monstress", 1),
            ("Monstress v01 002 (2015)", "Monstress", 2),
            ("Monstress v2015 #002 (2015)", "Monstress", 2),
            ("Chronicles Book One #2 (2015)", "Chronicles Book One", 2),
            ("Chronicles Book One 001 (2015)", "Chronicles Book One", 1),
            ("The Black Book #1 (2015)", "The Black Book", 1),
        ],
    )
    def test_real_issue_number_survives_book_and_run_labels(self, title, series, number):
        matched, rejected = self.validator.validate_all_results(
            [make_release(title)], wanted_series=series, wanted_issue=number, wanted_year=2015
        )
        assert matched and not rejected
        assert matched[0].parsed.issue_number == number

    def test_short_dotted_number_cannot_fall_back_to_issue_one(self):
        release = make_release("Monstress.027.2020.Digital-Empire")
        matched, rejected = self.validator.validate_all_results(
            [release],
            wanted_series="Monstress",
            wanted_issue=1,
            wanted_year=2015,
            generic_fallback=True,
        )
        assert not matched and rejected[0].rejection_code == "issue_mismatch"
        matched, _ = self.validator.validate_all_results(
            [release], wanted_series="Monstress", wanted_issue=27, wanted_year=2020
        )
        assert matched[0].parsed.issue_number == 27
        assert matched[0].parsed.original_title == release.title

    def test_dotted_number_in_series_name_is_not_an_issue(self):
        matched, rejected = self.validator.validate_all_results(
            [make_release("Project.027.2020.Digital-Empire")],
            wanted_series="Project 027",
            wanted_issue=27,
            wanted_year=2020,
        )
        assert not matched and rejected[0].parsed.issue_number is None

    def test_word_numbered_collection_still_matches_its_book(self):
        matched, rejected = self.validator.validate_all_results(
            [make_release("Monstress - Book One (2019)")],
            wanted_series="Monstress",
            wanted_issue=1,
            wanted_issue_type=IssueType.HC,
            wanted_issue_title="Book One",
            wanted_year=2019,
        )
        assert matched and not rejected

    def test_one_shot_size_is_checked_as_a_single_not_a_collection(self):
        title = "Civil War - The Confession 001 (2007) (digital) (Cypher-Empire)"
        matched, rejected = self.validator.validate_all_results(
            [make_release(title, size_mb=size) for size in (31, 150, 900)],
            wanted_series="Civil War: The Confession",
            wanted_issue=1,
            wanted_year=2007,
            wanted_issue_type=IssueType.ONE_SHOT,
            wanted_series_issue_count=1,
        )
        assert not rejected
        small, regular, large = sorted(matched, key=lambda v: v.release.size_bytes)
        assert small.confidence == regular.confidence == MatchConfidence.MEDIUM
        assert small.size_warning is regular.size_warning is None
        assert large.size_warning and "single issue" in large.size_warning
        assert large.confidence == MatchConfidence.LOW

    @pytest.mark.parametrize(
        "series, title, year",
        [
            (
                "Absolute Batman: Ark M Special",
                "Absolute Batman \u2013 Ark M Special #1 (2026)",
                2026,
            ),
            (
                "Batman: The Long Halloween Special",
                "Batman - The Long Halloween Special 001 (2021) (Webrip) (The Last Kryptonian-DCP)",
                2021,
            ),
            ("The Event Special Edition", "The Event Special Edition #1 (2024)", 2024),
        ],
    )
    def test_matching_special_suffix_is_not_a_fuzzy_title(self, series, title, year):
        matched, rejected = self.validator.validate_all_results(
            [make_release(title)],
            wanted_series=series,
            wanted_issue=1,
            wanted_year=year,
            wanted_issue_type=IssueType.SPECIAL,
        )
        assert not rejected
        (hit,) = matched
        assert hit.match_type == "exact" and hit.series_similarity == 1
        assert hit.parsed.issue_type == IssueType.SPECIAL
        assert hit.confidence == MatchConfidence.HIGH and not hit.review_reason

    @pytest.mark.parametrize(
        "title",
        [
            "Absolute Batman Ark M Special #2 (2026)",
            "Absolute Batman Ark M Special #1 (2016)",
            "Absolute Batman Ark M #1 (2026)",
            "Absolute Batman Ark M Special #1-4 (2026)",
            "Absolute Batman Special Ark M #1 (2026)",
        ],
    )
    def test_special_normalization_cannot_invent_or_move_a_designation(self, title):
        matched, _ = self.validator.validate_all_results(
            [make_release(title)],
            wanted_series="Absolute Batman: Ark M Special",
            wanted_issue=1,
            wanted_year=2026,
            wanted_issue_type=IssueType.SPECIAL,
        )
        assert not matched or not should_auto_grab(
            matched[0].confidence, IssueType.SPECIAL, {"special": "high"}, validation=matched[0]
        )

    @pytest.mark.parametrize(
        "title",
        [
            "Batman - The Long Halloween - The Last Halloween 000 (2024) (Webrip)",
            "Batman-The.Long.Halloween-The.Last.Halloween.000.2024.Webrip.The.Last.Kryptonian-DCP",
        ],
    )
    def test_missing_special_designation_is_review_only(self, title):
        matched, rejected = self.validator.validate_all_results(
            [make_release(title)],
            wanted_series=(
                "Batman: The Long Halloween - The Last Halloween Batman Day Special Edition"
            ),
            wanted_issue=0,
            wanted_issue_number_text="0",
            wanted_year=2024,
            wanted_issue_type=IssueType.SPECIAL,
        )
        assert not rejected
        (candidate,) = matched
        assert candidate.parsed.issue_type == IssueType.ISSUE
        assert candidate.issue_match and candidate.year_match and not candidate.issue_type_match
        assert "special" in candidate.review_reason.lower()
        assert not should_auto_grab(
            candidate.confidence, IssueType.SPECIAL, {"special": "low"}, validation=candidate
        )

    @pytest.mark.parametrize(
        "title",
        [
            "The Event 001 (2023)",
            "The Event 001",
            "The Event (2024)",
            "The Event 001AU (2024)",
            "The Event 002 (2024)",
            "The Event 001-004 (2024)",
            "The Event Annual 001 (2024)",
            "The Event Returns 001 (2024)",
            "The Event TPB 001 (2024)",
        ],
    )
    def test_missing_special_designation_requires_exact_identity(self, title):
        matched, rejected = self.validator.validate_all_results(
            [make_release(title)],
            wanted_series="The Event Special Edition",
            wanted_issue=1,
            wanted_year=2024,
            wanted_issue_type=IssueType.SPECIAL,
        )
        assert not matched and rejected

    @pytest.mark.parametrize("kind", [IssueType.TPB, IssueType.HC, IssueType.VOLUME])
    def test_collection_search_rejects_numbered_singles_even_without_a_subtitle(self, kind):
        singles = [
            make_release("Monstress 001 (2016)"),
            make_release("Monstress #1 (2016)"),
            make_release("Monstress v2016 001 (2016)"),
            make_release("Monstress v01 #001 (2016)"),
            make_release("Monstress.001.2016.Digital-Empire"),
            make_release("Monstress.030.2020.Digital-Empire"),
        ]
        volume = make_release("Monstress v01 - Awakening (2016) (digital) (dargh-Empire)")
        matched, rejected = self.validator.validate_all_results(
            [*singles, volume],
            wanted_series="Monstress",
            wanted_issue=1,
            wanted_year=2016,
            wanted_issue_type=kind,
        )
        assert [v.release for v in matched] == [volume]
        assert [v.release for v in rejected] == singles
        assert all(v.rejection_code == "numbered_issue_collection_mismatch" for v in rejected)

    def test_dotted_single_is_not_a_numberless_book_when_target_has_a_subtitle(self):
        single = make_release("Monstress.030.2020.Digital-Empire")
        book = make_release("Monstress - Book 01 (2016)")
        matched, rejected = self.validator.validate_all_results(
            [single, book],
            wanted_series="Monstress",
            wanted_issue=1,
            wanted_year=2016,
            wanted_issue_type=IssueType.TPB,
            wanted_issue_title="Vol. 1: Awakening",
        )
        assert [v.release for v in matched] == [book]
        assert [v.release for v in rejected] == [single]

    def test_dotted_numeric_series_title_is_not_an_issue_number(self):
        release = make_release("Planet.51.2016.Digital-Empire")
        matched, _ = self.validator.validate_all_results(
            [release],
            wanted_series="Planet 51",
            wanted_issue=1,
            wanted_year=2016,
            wanted_issue_type=IssueType.TPB,
        )
        assert [v.release for v in matched] == [release]

    @pytest.mark.parametrize("count", [9, None])
    def test_bone_numbered_volumes_do_not_match_a_sibling_by_subtitle(self, count) -> None:
        releases = [
            make_release(f"Cartoon.Books-Bone.Vol.{number}.Out.From.Boneville.2014")
            for number in ("01", "02")
        ]
        matched, rejected = self.validator.validate_all_results(
            releases,
            wanted_series="Bone",
            alternate_names=["Cartoon Books-Bone"],
            wanted_issue=1,
            wanted_issue_type=IssueType.VOLUME,
            wanted_issue_title="Out From Boneville",
            wanted_series_issue_count=count,
        )
        assert [r.release for r in matched] == releases[:1]
        assert [r.release for r in rejected] == releases[1:]
        assert "mismatch" in rejected[0].rejection_reason.lower()

    @pytest.mark.regression
    def test_wrong_issue_rejected(self) -> None:
        """Bug #1: Batman #5 search must NOT return Batman #50."""
        results = [make_release("Batman 050 [2024] [Digital] [Shan-Empire]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) == 0

    @pytest.mark.parametrize(
        ("title", "series", "book_title", "count"),
        [
            ("Bone TPB Vol. 02 - Out From Boneville", "Bone", "Out From Boneville", 9),
            ("Clean Room v03 - Exile (2016)", "Clean Room: Exile", "Volume 2", 1),
            ("Clean Room v01 - Exile (2016)", "Clean Room: Exile", "Volume 2", 1),
        ],
    )
    def test_named_volume_disagreement_blocks_otherwise_eligible_collection(
        self, title, series, book_title, count
    ):
        matched, rejected = self.validator.validate_all_results(
            [make_release(title)],
            wanted_series=series,
            wanted_issue=1,
            wanted_issue_type=IssueType.VOLUME,
            wanted_issue_title=book_title,
            wanted_series_issue_count=count,
        )
        assert not matched
        assert rejected[0].rejection_code == "issue_mismatch"

    @pytest.mark.regression
    def test_tpb_rejected_for_issue_search(self) -> None:
        """Bug #2: Search for issue #5 must NOT return TPB Vol 5."""
        results = [make_release("Batman TPB Vol 5 [2024] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_issue_type=IssueType.ISSUE,
        )
        assert len(validated) == 0

    @pytest.mark.regression
    def test_annual_rejected_for_issue_search(self) -> None:
        """Bug #3: Search for issue #5 must NOT return Annual #5."""
        results = [make_release("Batman Annual 005 [2024] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_issue_type=IssueType.ISSUE,
        )
        assert len(validated) == 0

    @pytest.mark.regression
    def test_annual_series_accepts_base_series_release_title(self) -> None:
        """Annual-only ComicVine series should match releases parsed as base annuals."""
        results = [make_release("X-Men Annual 001 [2026] [Digital] [Kileko-Empire]")]

        validated = self.validator.validate_results(
            results,
            wanted_series="X-Men Annual",
            wanted_issue=1.0,
            wanted_year=2026,
            wanted_issue_type=IssueType.ANNUAL,
        )

        assert len(validated) == 1
        assert validated[0].is_match is True
        assert validated[0].parsed.series_name == "X-Men"
        assert validated[0].parsed.issue_type == IssueType.ANNUAL

    @pytest.mark.regression
    def test_correct_match_accepted(self) -> None:
        """Batman #5 search SHOULD return 'Batman 005 [2024] [Digital]'."""
        results = [make_release("Batman 005 [2024] [Digital] [Shan-Empire]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) == 1
        assert validated[0].is_match is True
        assert validated[0].confidence == MatchConfidence.HIGH

    @pytest.mark.regression
    def test_scene_style_numbered_pdf_is_auto_grabbable_match(self) -> None:
        results = [make_release("bb-Sacrificers.No.7.pdf")]

        validated = self.validator.validate_results(
            results,
            wanted_series="The Sacrificers",
            wanted_issue=7.0,
            wanted_year=2023,
        )

        assert len(validated) == 1
        assert validated[0].parsed.series_name == "Sacrificers"
        assert validated[0].confidence == MatchConfidence.MEDIUM

    @pytest.mark.regression
    @pytest.mark.parametrize(
        ("volume_and_subtitle", "expected"),
        [("06", True), ("05", False), ("06.Other.Stories", False)],
    )
    def test_scene_volume_ignores_release_tags_but_not_identity(
        self, volume_and_subtitle: str, expected: bool
    ) -> None:
        release = make_release(
            f"Image.Comics-Example.Series.Vol.{volume_and_subtitle}.2019.Retail.Comic.eBook-Group"
        )
        validated = self.validator.validate_results(
            [release],
            wanted_series="Example Series",
            wanted_issue=6.0,
            wanted_issue_type=IssueType.VOLUME,
            wanted_issue_title="Volume 6: Nightfall",
            wanted_year=2019,
        )
        assert bool(validated) is expected
        if expected:
            assert validated[0].parsed.series_name == "Example Series"
            assert validated[0].parsed.year == 2019
            assert validated[0].parsed.scan_group == "Group"

    @pytest.mark.regression
    def test_publisher_prefixed_volume_subtitle_release_is_accepted(self) -> None:
        """Publisher-prefixed NZBGeek volumes should not fail series matching."""
        results = [
            make_release(
                "Image.Comics-Drifter.Vol.01.Out.Of.The.Night.2015.Retail.Comic.eBook-BitBook"
            )
        ]

        validated = self.validator.validate_results(
            results,
            wanted_series="Drifter: Out of the Night",
            wanted_issue=1.0,
            wanted_year=2015,
            wanted_issue_type=IssueType.VOLUME,
        )

        assert len(validated) == 1
        assert validated[0].is_match is True

    @pytest.mark.regression
    def test_wrong_series_rejected(self) -> None:
        """Bug #7: Batman #5 search must NOT return Superman #5."""
        results = [make_release("Superman 005 [2024] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) == 0

    @pytest.mark.regression
    def test_cover_only_rejected(self) -> None:
        """Bug #5: Cover-only releases must be rejected."""
        validator = ReleaseValidator(ignore_words=["covers only", "cover only"])
        results = [make_release("Batman 005 [2024] COVERS ONLY [Digital]")]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) == 0


class TestConfidenceGradation:
    """Tests for confidence level assignment."""

    def setup_method(self) -> None:
        self.validator = ReleaseValidator()

    def test_exact_series_exact_issue_year_match_is_high(self) -> None:
        results = [make_release("Batman 005 [2024] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) == 1
        assert validated[0].confidence == MatchConfidence.HIGH

    def test_exact_series_exact_issue_no_year_is_medium(self) -> None:
        results = [make_release("Batman 005 [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) == 1
        assert validated[0].confidence == MatchConfidence.MEDIUM

    def test_fuzzy_series_match_is_low(self) -> None:
        """A name in the 0.70-0.85 fuzzy range should get LOW confidence."""
        results = [make_release("Batmaniac 005 [2024] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        if len(validated) > 0:
            assert validated[0].confidence == MatchConfidence.LOW

    def test_multiple_valid_sorted_by_confidence(self) -> None:
        results = [
            make_release("Batman 005 [Digital]"),
            make_release("Batman 005 [2024] [Digital]"),
        ]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) == 2
        assert validated[0].confidence == MatchConfidence.HIGH

    def test_wrong_year_is_low(self) -> None:
        results = [make_release("Batman 005 [2018] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) == 1
        assert validated[0].confidence == MatchConfidence.LOW

    def test_alternate_name_with_year_is_high(self) -> None:
        results = [make_release("TMNT 005 [2024] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Teenage Mutant Ninja Turtles",
            wanted_issue=5.0,
            wanted_year=2024,
            alternate_names=["TMNT"],
        )
        assert len(validated) == 1
        assert validated[0].confidence == MatchConfidence.HIGH

    def test_collection_volume_number_match_is_accepted(self) -> None:
        results = [make_release("Batman TPB Vol 5 [2024] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
            wanted_issue_type=IssueType.TPB,
        )
        assert len(validated) == 1
        assert validated[0].confidence in (MatchConfidence.HIGH, MatchConfidence.MEDIUM)

    def test_collection_subtitle_match_is_accepted(self) -> None:
        results = [make_release("Immortal Thor All Weather Turns To Storm [2024] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Immortal Thor",
            wanted_issue=1.0,
            wanted_year=2024,
            wanted_issue_type=IssueType.TPB,
        )
        assert len(validated) == 1
        assert validated[0].is_match is True

    @pytest.mark.regression
    def test_explicit_single_issue_tpb_without_number_is_high_confidence(self) -> None:
        validated = self.validator.validate_results(
            [
                make_release(
                    "John Carpenter\u2019s Tales of Science Fiction \u2013 THE ENVOY (TPB) (2023)"
                )
            ],
            wanted_series="John Carpenter's Tales of Science Fiction: The Envoy",
            wanted_issue=1.0,
            wanted_year=2023,
            wanted_issue_type=IssueType.TPB,
            wanted_issue_title="TPB",
            wanted_series_issue_count=1,
        )

        assert len(validated) == 1
        assert validated[0].confidence == MatchConfidence.HIGH

    @pytest.mark.regression
    def test_numbered_standard_issue_is_rejected_for_single_issue_tpb(self) -> None:
        matched, rejected = self.validator.validate_all_results(
            [
                make_release(
                    "John Carpenter's Tales of Science Fiction - The Envoy 01 (of 03) "
                    "(2023) (digital) (Leifman-Empire).cbz"
                )
            ],
            wanted_series="John Carpenter's Tales of Science Fiction: The Envoy",
            wanted_issue=1.0,
            wanted_year=2023,
            wanted_issue_type=IssueType.TPB,
            wanted_issue_title="TPB",
            wanted_series_issue_count=1,
        )

        assert matched == []
        assert len(rejected) == 1
        assert "standard issue" in (rejected[0].rejection_reason or "").lower()

    @pytest.mark.regression
    def test_standard_issue_does_not_satisfy_named_collection_volume(self) -> None:
        matched, rejected = self.validator.validate_all_results(
            [make_release("Immortal Thor 003 (2023) (Digital-HD) (Shan-Empire)")],
            wanted_series="Immortal Thor",
            wanted_issue=3.0,
            wanted_year=2024,
            wanted_issue_type=IssueType.VOLUME,
            wanted_issue_title="Vol. 3: The End of All Songs",
        )

        assert matched == []
        assert len(rejected) == 1
        assert "Ambiguous issue-vs-volume" in (rejected[0].rejection_reason or "")

    @pytest.mark.regression
    def test_named_collection_volume_accepts_matching_subtitle(self) -> None:
        validated = self.validator.validate_results(
            [make_release("Immortal Thor Vol. 3 - The End Of All Songs (TPB) (2025)")],
            wanted_series="Immortal Thor",
            wanted_issue=3.0,
            wanted_year=2024,
            wanted_issue_type=IssueType.VOLUME,
            wanted_issue_title="Vol. 3: The End of All Songs",
        )

        assert len(validated) == 1
        assert validated[0].is_match is True


class TestIgnoreWords:
    """Tests for ignore word filtering."""

    def test_phrase_match_rejected(self) -> None:
        validator = ReleaseValidator(ignore_words=["covers only"])
        results = [make_release("Batman 005 COVERS ONLY [2024]")]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) == 0

    def test_substring_not_rejected(self) -> None:
        """'covers' alone should NOT match 'covers only' rule."""
        validator = ReleaseValidator(ignore_words=["covers only"])
        results = [make_release("Batman 005 [2024] [4 covers] [Digital]")]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) >= 1

    def test_case_insensitive(self) -> None:
        validator = ReleaseValidator(ignore_words=["preview"])
        results = [make_release("Batman 005 PREVIEW [2024]")]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) == 0

    def test_multiple_ignore_words(self) -> None:
        validator = ReleaseValidator(ignore_words=["covers only", "preview", "ashcan"])
        results = [
            make_release("Batman 005 [2024] [Digital]"),
            make_release("Batman 005 PREVIEW [2024]"),
            make_release("Batman 005 ashcan [2024]"),
        ]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) == 1

    def test_default_ignore_words_used(self) -> None:
        """Default ignore words should be active when none specified."""
        validator = ReleaseValidator()
        results = [make_release("Batman 005 [2024] COVERS ONLY [Digital]")]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) == 0


class TestValidatorEdgeCases:
    """Edge case and boundary tests."""

    def setup_method(self) -> None:
        self.validator = ReleaseValidator()

    def test_empty_results_returns_empty(self) -> None:
        validated = self.validator.validate_results(
            [],
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert validated == []

    def test_all_rejected_returns_empty(self) -> None:
        results = [
            make_release("Superman 005 [2024]"),
            make_release("Batman 050 [2024]"),
            make_release("Batman Annual 005 [2024]"),
        ]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_issue_type=IssueType.ISSUE,
        )
        assert validated == []

    def test_year_tolerance_within_one(self) -> None:
        results = [make_release("Batman 005 [2023] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) >= 1

    def test_year_tolerance_outside_range(self) -> None:
        results = [make_release("Batman 005 [2020] [Digital]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        if len(validated) > 0:
            assert validated[0].confidence in (MatchConfidence.LOW, MatchConfidence.MEDIUM)

    def test_unparseable_title_rejected(self) -> None:
        results = [make_release("")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) == 0

    def test_validation_result_fields_populated(self) -> None:
        results = [make_release("Batman 005 [2024] [Digital] [Shan-Empire]")]
        validated = self.validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) == 1
        vr = validated[0]
        assert vr.series_similarity == 1.0
        assert vr.issue_match is True
        assert vr.year_match is True
        assert vr.issue_type_match is True
        assert vr.rejection_reason is None

    def test_rejection_has_reason(self) -> None:
        """Rejected results from _validate_one include a reason string."""
        validator = ReleaseValidator(ignore_words=["preview"])
        results = [make_release("Batman 005 PREVIEW [2024]")]
        # Call _validate_one directly to inspect the rejection
        vr = validator._validate_one(
            results[0],
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
            wanted_issue_type=IssueType.ISSUE,
            alternate_names=None,
        )
        assert vr.is_match is False
        assert vr.rejection_reason is not None
        assert "ignore word" in vr.rejection_reason.lower()

    def test_type_rejection_preserves_title_match_diagnostics(self) -> None:
        result = make_release("Batman-Officer Down v01 [2001] [hybrid] [Marika-Empire]")

        vr = self.validator._validate_one(
            result,
            wanted_series="Batman: Officer Down",
            wanted_issue=1.0,
            wanted_year=2001,
            wanted_issue_type=IssueType.ONE_SHOT,
            alternate_names=None,
        )

        assert vr.is_match is False
        assert vr.series_similarity == 1.0
        assert vr.match_type == "exact"
        assert vr.issue_type_match is False


class TestIgnoreWordsConfig:
    """Tests for configurable ignore words wiring."""

    def test_default_ignore_words_loaded(self) -> None:
        """DEFAULT_IGNORE_WORDS contains the expected phrases."""
        from pullbox.services.release_validator import DEFAULT_IGNORE_WORDS

        assert "covers only" in DEFAULT_IGNORE_WORDS
        assert "preview" in DEFAULT_IGNORE_WORDS
        assert "ashcan" in DEFAULT_IGNORE_WORDS
        assert "blank cover only" in DEFAULT_IGNORE_WORDS
        assert "sampler" in DEFAULT_IGNORE_WORDS

    def test_custom_ignore_words_override(self) -> None:
        """Custom ignore_words replaces defaults — 'preview' not rejected."""
        validator = ReleaseValidator(ignore_words=["custom phrase"])
        # Use bracketed tag so "PREVIEW" doesn't pollute parsed series name
        results = [make_release("Batman 005 [2024] [PREVIEW]")]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        # "preview" NOT in custom list — should NOT be rejected by ignore filter
        assert len(validated) >= 1

    def test_custom_ignore_words_rejects_custom_phrase(self) -> None:
        """Custom phrase is enforced when provided."""
        validator = ReleaseValidator(ignore_words=["digital exclusive"])
        results = [make_release("Batman 005 [2024] [Digital Exclusive]")]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
        )
        assert len(validated) == 0

    def test_empty_ignore_words_disables_filtering(self) -> None:
        """Empty list means no ignore word filtering at all."""
        validator = ReleaseValidator(ignore_words=[])
        # Use bracketed tag so "COVERS ONLY" doesn't pollute parsed series name
        results = [make_release("Batman 005 [2024] [COVERS ONLY]")]
        validated = validator.validate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert len(validated) >= 1

    def test_search_ignore_words_in_system_config(self) -> None:
        """search_ignore_words exists in DEFAULT_SYSTEM_CONFIG."""
        from pullbox.models.config import DEFAULT_SYSTEM_CONFIG

        assert "search_ignore_words" in DEFAULT_SYSTEM_CONFIG
        value, value_type = DEFAULT_SYSTEM_CONFIG["search_ignore_words"]
        assert value_type == "string"
        assert "covers only" in value
        assert "preview" in value

    def test_config_value_parses_to_list(self) -> None:
        """The comma-separated config value parses into the expected list."""
        from pullbox.models.config import DEFAULT_SYSTEM_CONFIG

        value, _ = DEFAULT_SYSTEM_CONFIG["search_ignore_words"]
        words = [w.strip() for w in value.split(",") if w.strip()]
        assert "covers only" in words
        assert "cover only" in words
        assert "preview" in words
        assert "ashcan" in words
        from pullbox.services.release_validator import DEFAULT_IGNORE_WORDS

        assert words == DEFAULT_IGNORE_WORDS
        assert not {"blank cover", "print", "sketch", "virgin", "incentive"}.intersection(words)

    def test_variant_terms_are_not_blanket_exclusions_and_saved_filters_win(self):
        from pullbox.services.search_scoring import build_eval_kwargs

        def accepts(tag, **kwargs):
            return bool(
                ReleaseValidator(**kwargs).validate_results(
                    [make_release(f"Batman 005 [2024] [{tag}]")],
                    wanted_series="Batman",
                    wanted_issue=5.0,
                    wanted_year=2024,
                )
            )

        assert accepts("Virgin Variant")
        assert accepts("Second Print")
        assert not accepts("Virgin Variant Covers Only")
        assert not accepts("Noir Edition")
        assert not accepts("DC Go Edition")
        assert not accepts("Virgin Variant", **build_eval_kwargs({"search_ignore_words": "virgin"}))
        assert accepts("Preview", **build_eval_kwargs({"search_ignore_words": ""}))

    def test_evaluate_results_passes_ignore_words(self) -> None:
        """SearchService.evaluate_results forwards ignore_words to validator."""
        from pullbox.services.search_service import SearchService

        # Use bracketed tag so "PREVIEW" doesn't pollute parsed series name
        results = [make_release("Batman 005 [2024] [PREVIEW]")]

        # With default ignore words — preview should be rejected
        best_default = SearchService.evaluate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
        )
        assert best_default is None

        # With custom ignore words that don't include "preview" — should pass
        best_custom = SearchService.evaluate_results(
            results,
            wanted_series="Batman",
            wanted_issue=5.0,
            wanted_year=2024,
            ignore_words=["custom only"],
        )
        assert best_custom is not None


class TestTypeKeywordConfidenceFix:
    """Tests for the confidence fix when DB series title contains type keywords."""

    def setup_method(self) -> None:
        self.validator = ReleaseValidator()

    def test_series_with_type_keyword_gets_good_confidence(self) -> None:
        """Series 'Black Science Compendium' with release parsed to 'Black Science'.

        The release parser strips 'Compendium' from the parsed title, leaving
        'Black Science' vs wanted 'Black Science Compendium'.  The stripped
        retry should match 'Black Science' vs 'Black Science' (exact) and
        produce MEDIUM+ confidence, not LOW.
        """
        results = [make_release("Black Science Compendium [2024] [Digital]", size_mb=200)]
        validated = self.validator.validate_results(
            results,
            wanted_series="Black Science Compendium",
            wanted_issue=1.0,
            wanted_year=2024,
            wanted_issue_type=IssueType.COMPENDIUM,
        )
        assert len(validated) >= 1
        # Should be MEDIUM or HIGH, not LOW
        assert validated[0].confidence in (MatchConfidence.HIGH, MatchConfidence.MEDIUM)

    def test_providence_compendium_confidence(self) -> None:
        """Providence Compendium — same pattern, verifies not LOW."""
        results = [make_release("Providence Compendium [2024] [Digital]", size_mb=200)]
        validated = self.validator.validate_results(
            results,
            wanted_series="Providence Compendium",
            wanted_issue=1.0,
            wanted_year=2024,
            wanted_issue_type=IssueType.COMPENDIUM,
        )
        assert len(validated) >= 1
        assert validated[0].confidence in (MatchConfidence.HIGH, MatchConfidence.MEDIUM)
